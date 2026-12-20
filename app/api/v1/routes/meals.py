import asyncio
import datetime as dt
import json
import logging
import time
from collections.abc import AsyncIterator, Callable

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.schemas.food_detection import regions_from_items
from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult, UserContext
from app.ai.services.calorie_estimation_service import AICalorieEstimationService
from app.ai.services.inference_logger import AIInferenceLogger
from app.ai.streaming import protocol
from app.core.client_time import client_now, client_today, current_timezone, moved_to_day
from app.core.config import settings
from app.db.session import SessionLocal
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.dependencies.premium import (
    TASTE_MENU_SCAN_SOURCE,
    check_and_consume_ai_credit,
    ensure_history_date_access,
    ensure_pro_feature,
    free_history_cutoff,
    has_premium_access,
    has_recent_free_taste,
    new_ai_request_key,
    refund_ai_credit,
)
from app.insights.versioning import DomainEvent, InsightVersionService
from app.models.meal import Meal, MealItem, MealRevision
from app.models.meal_analysis import MealAnalysisJob
from app.models.user import User
from app.repositories.food_memory import FoodMemoryRepository
from app.repositories.meal import MealRepository
from app.schemas.meal import (
    BarcodeProductResponse,
    MealCreateBarcode,
    MealCreateMenuOrder,
    MealCreatePhoto,
    MealCreateText,
    MealCreateVoice,
    MealPhotoAnalysisCreate,
    MealPhotoAnalysisStartResponse,
    MealPhotoAnalysisStatusResponse,
    MealPhotoDetailsRequest,
    MealRefineRequest,
    MealResponse,
    MealUpdate,
)
from app.services import stream_bus
from app.services.barcode_lookup_service import (
    BarcodeLookupService,
    BarcodeProductNotFoundError,
    InvalidBarcodeFormatError,
    to_barcode_response,
)
from app.services.consent_service import require_ai_consent
from app.services.meal_invariants import (
    InvalidMealIngredients,
    enforce_estimate_ingredient_invariants,
)
from app.services.storage import save_upload
from app.services.summary import SummaryService

logger = logging.getLogger("app.api.meals")
router = APIRouter()


def _time_based_meal_category(now: dt.datetime | None = None) -> str:
    """Category from the hour on the user's clock (not the server's)."""
    hour = (now or client_now()).hour
    if 5 <= hour < 11:
        return "breakfast"
    if 11 <= hour < 16:
        return "lunch"
    if 16 <= hour < 19:
        return "snack"
    if hour >= 19:
        return "dinner"
    return "snack"


MAIN_MEALS = frozenset({"breakfast", "lunch", "dinner"})
# A meal logged this soon after the previous one is usually the rest of the
# same meal (the pasta, then the mozzarella, then the vegetables), even when
# each entry alone looks like a snack.
SAME_MEAL_WINDOW = dt.timedelta(minutes=60)


def _resolve_meal_category(
    explicit_category: str | None,
    estimation: MealEstimateResult,
    logged_at_local: dt.datetime | None = None,
    previous_category: str | None = None,
) -> str:
    """Pick the diary category for a new meal.

    Order: the person's own choice; the category of a meal they confirmed
    within ``SAME_MEAL_WINDOW``; an AI label read from explicit wording (high
    confidence); a medium-confidence AI label, unless it calls a main-meal-time
    entry a snack (the model sees the food, never the clock); the clock.
    """
    if explicit_category:
        return explicit_category
    if previous_category:
        return previous_category
    clock = _time_based_meal_category(logged_at_local)
    suggestion = estimation.meal_category_suggestion
    confidence = estimation.meal_category_confidence
    if suggestion is not None and confidence == "high":
        return suggestion
    if suggestion is not None and confidence == "medium":
        if not (suggestion == "snack" and clock in MAIN_MEALS):
            return suggestion
    return clock


async def _recent_meal_category(
    db: AsyncSession,
    user_id: int,
    logged_at: dt.datetime,
    local_date: dt.date,
) -> str | None:
    """Category of the person's latest confirmed meal on the same diary day
    within ``SAME_MEAL_WINDOW`` before ``logged_at``, if any."""
    row = await db.scalar(
        select(Meal.meal_category)
        .where(
            Meal.user_id == user_id,
            Meal.local_date == local_date,
            Meal.confirmed_at.is_not(None),
            Meal.created_at >= logged_at - SAME_MEAL_WINDOW,
            Meal.created_at <= logged_at,
        )
        .order_by(Meal.created_at.desc())
        .limit(1)
    )
    return row


async def _process_and_save_meal(
    db: AsyncSession,
    user: User,
    source_type: str,
    original_input: str,
    image_url: str | None,
    audio_url: str | None,
    estimation: MealEstimateResult,
    client_request_id: str | None = None,
    meal_category: str | None = None,
    detected_regions: list[dict] | None = None,
    logged_at: dt.datetime | None = None,
) -> Meal:
    """Helper method to construct a Meal record with children and trigger summary sync.

    ``logged_at`` is when the user logged the meal, if earlier than now (a
    queued photo analysis may finish after midnight); its day and hour on the
    user's clock decide the meal's diary day and default category.
    """
    logged_at = logged_at or dt.datetime.now(dt.UTC)
    if logged_at.tzinfo is None:  # SQLite returns naive UTC
        logged_at = logged_at.replace(tzinfo=dt.UTC)
    logged_at_local = logged_at.astimezone(current_timezone())
    meal_repo = MealRepository(db)
    estimation = enforce_estimate_ingredient_invariants(estimation)
    if detected_regions is None:
        detected_regions = [r.model_dump() for r in regions_from_items(estimation.items)]
    previous_category = (
        None
        if meal_category
        else await _recent_meal_category(db, user.id, logged_at, logged_at_local.date())
    )

    # 1. Instantiate Core Meal entity with new AI pipeline fields
    meal = Meal(
        user_id=user.id,
        source_type=source_type,
        original_input=original_input,
        image_url=image_url,
        audio_url=audio_url,
        meal_name=estimation.meal_name,
        meal_category=_resolve_meal_category(
            meal_category,
            estimation,
            logged_at_local,
            previous_category=previous_category,
        ),
        local_date=logged_at_local.date(),
        meal_category_suggestion=estimation.meal_category_suggestion,
        meal_category_confidence=estimation.meal_category_confidence,
        estimated_calories=estimation.estimated_calories,
        estimated_min_calories=estimation.estimated_min_calories,
        estimated_max_calories=estimation.estimated_max_calories,
        total_protein_g=estimation.total_protein_g,
        total_carbs_g=estimation.total_carbs_g,
        total_fat_g=estimation.total_fat_g,
        estimation_reasoning=estimation.estimation_reasoning,
        confirmed_calories=None,  # Not yet validated by user
        ai_confidence=estimation.confidence,
        confidence_score=estimation.confidence_score,
        needs_clarification=estimation.needs_clarification,
        clarifying_question=estimation.clarifying_question,
        client_request_id=client_request_id,
        detected_regions=detected_regions or None,
    )
    await meal_repo.create(meal)
    await db.flush()  # Assures meal.id is populated

    # 2. Instantiate Child Food Item details and add directly to session
    for item in estimation.items:
        meal_item = MealItem(
            meal_id=meal.id,
            name=item.name,
            quantity_estimate=item.quantity_estimate,
            weight_grams=item.weight_grams,
            calories_per_100g=item.calories_per_100g,
            protein_g=item.protein_g,
            carbs_g=item.carbs_g,
            fat_g=item.fat_g,
            image_url=item.image_url,
        )
        db.add(meal_item)

    await db.flush()

    # Scan audit (C27): point the inference rows behind this estimate at the meal.
    await AIInferenceLogger(db).link_to_meal(estimation.linked_inference_log_ids, meal.id)

    # 3. Synchronize User's Daily Summary for this meal's creation date
    try:
        # Summary is secondary to returning the analysis. Isolate it in a
        # savepoint so a summary write failure cannot poison meal persistence.
        async with db.begin_nested():
            summary_service = SummaryService(db)
            meal_date = meal.local_date
            await summary_service.sync_daily_summary(user.id, meal_date)
    except Exception:
        logger.exception("Failed to synchronize daily summary on meal log")

    await InsightVersionService(db).record(
        user.id,
        DomainEvent.MEAL_CREATED,
        affected_date=meal.local_date,
    )
    from app.tasks.memory import enqueue_memory_distillation

    enqueue_memory_distillation(user.id)

    if source_type != "barcode":
        from app.tasks.ingredient_images import enqueue_ingredient_images

        enqueue_ingredient_images(meal.id, user_id=user.id)

    # 4. Asynchronously retrieve the completed Meal with preloaded items to prevent lazyloading issues
    from sqlalchemy.future import select
    from sqlalchemy.orm import selectinload

    stmt = select(Meal).where(Meal.id == meal.id).options(selectinload(Meal.items))
    result = await db.execute(stmt)
    return result.scalar_one()


def _primary_locale(accept_language: str | None) -> str:
    if not accept_language:
        return "en"
    primary = accept_language.split(",")[0].split("-")[0].split("_")[0].strip().lower()
    return primary if primary in {"en", "it", "es", "zh", "ja", "ar", "de", "fr"} else "en"


async def _build_user_context(
    db: AsyncSession,
    user: User,
    locale: str | None = None,
) -> UserContext:
    """Builds UserContext from a SINGLE correction-history query (C5): the prose
    summary for the prompt and the deterministic per-source bias for C11."""
    from app.ai.services.correction_context_service import AICorrectionContextService
    from app.memory.service import MemoryQueryService

    correction_service = AICorrectionContextService(db)
    context = await correction_service.get_correction_context(user.id)

    # Learned-memory priors (deterministic, LLM-free). Failures never block estimation.
    memory_summary = None
    try:
        memory_summary = (await MemoryQueryService(db).get_estimation_hints(user.id)).summary
    except Exception as exc:
        logger.warning("memory_hints_unavailable user_id=%s error=%s", user.id, exc)

    return UserContext(
        daily_calorie_goal=user.daily_calorie_goal,
        locale=locale,
        timezone=None,
        previous_corrections_summary=context.summary,
        sex=user.sex,
        age=user.age,
        height_cm=user.height_cm,
        weight_kg=user.weight_kg,
        goal_type=user.goal_type,
        correction_bias_by_source=context.bias_by_source or None,
        memory_summary=memory_summary,
    )


async def _find_existing_by_request_id(db: AsyncSession, user_id: int, client_request_id: str | None) -> Meal | None:
    """Idempotency lookup (C13): a repeat with the same client_request_id returns
    the already-created meal instead of re-running the LLM."""
    if not client_request_id:
        return None
    from sqlalchemy.future import select
    from sqlalchemy.orm import selectinload

    stmt = (
        select(Meal)
        .where(Meal.user_id == user_id, Meal.client_request_id == client_request_id)
        .options(selectinload(Meal.items))
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _find_existing_analysis_by_request_id(
    db: AsyncSession, user_id: int, client_request_id: str | None
) -> MealAnalysisJob | None:
    if not client_request_id:
        return None
    stmt = select(MealAnalysisJob).where(
        MealAnalysisJob.user_id == user_id,
        MealAnalysisJob.client_request_id == client_request_id,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _analysis_status_response(db: AsyncSession, job: MealAnalysisJob) -> MealPhotoAnalysisStatusResponse:
    meal = None
    if job.meal_id is not None:
        result = await db.execute(select(Meal).where(Meal.id == job.meal_id).options(selectinload(Meal.items)))
        meal = result.scalar_one_or_none()
    return MealPhotoAnalysisStatusResponse(
        id=job.id,
        status=job.status,
        meal_id=job.meal_id,
        meal=meal,
        error_code="analysis_failed" if job.status == "failed" else None,
        error_message=(
            "We couldn't analyze this photo. Try again or add a short description." if job.status == "failed" else None
        ),
        attempts=job.attempts,
        created_at=job.created_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
    )


def _meal_items_payload(meal: Meal) -> list[dict]:
    return [
        {
            "name": item.name,
            "quantity_estimate": item.quantity_estimate,
            "weight_grams": item.weight_grams,
            "calories_per_100g": item.calories_per_100g,
            "protein_g": item.protein_g,
            "carbs_g": item.carbs_g,
            "fat_g": item.fat_g,
            "estimated_calories": item.estimated_calories,
        }
        for item in meal.items
    ]


def _meal_snapshot(meal: Meal) -> dict:
    return {
        "meal_name": meal.meal_name,
        "estimated_calories": meal.estimated_calories,
        "estimated_min_calories": meal.estimated_min_calories,
        "estimated_max_calories": meal.estimated_max_calories,
        "total_protein_g": meal.total_protein_g,
        "total_carbs_g": meal.total_carbs_g,
        "total_fat_g": meal.total_fat_g,
        "confidence": meal.ai_confidence,
        "meal_category": meal.meal_category,
        "source_type": meal.source_type,
        "original_input": meal.original_input,
        "items": _meal_items_payload(meal),
        "estimation_reasoning": meal.estimation_reasoning,
    }


def _meal_response_dict(meal: Meal, estimation: MealEstimateResult) -> dict:
    return {
        "id": meal.id,
        "user_id": meal.user_id,
        "source_type": meal.source_type,
        "original_input": meal.original_input,
        "image_url": meal.image_url,
        "audio_url": meal.audio_url,
        "meal_name": estimation.meal_name,
        "meal_category": (
            estimation.meal_category_suggestion
            if estimation.meal_category_confidence in {"medium", "high"}
            else meal.meal_category
        ),
        "meal_category_suggestion": estimation.meal_category_suggestion,
        "meal_category_confidence": estimation.meal_category_confidence,
        "estimated_calories": estimation.estimated_calories,
        "estimated_min_calories": estimation.estimated_min_calories,
        "estimated_max_calories": estimation.estimated_max_calories,
        "total_protein_g": estimation.total_protein_g,
        "total_carbs_g": estimation.total_carbs_g,
        "total_fat_g": estimation.total_fat_g,
        "estimation_reasoning": estimation.estimation_reasoning,
        "confirmed_calories": meal.confirmed_calories,
        "ai_confidence": estimation.confidence,
        "confidence_score": estimation.confidence_score,
        "needs_clarification": estimation.needs_clarification,
        "clarifying_question": estimation.clarifying_question,
        "created_at": meal.created_at,
        "confirmed_at": meal.confirmed_at,
        "items": [
            {
                "id": idx + 1,
                "meal_id": meal.id,
                "name": item.name,
                "estimated_calories": item.estimated_calories,
                "quantity_estimate": item.quantity_estimate,
                "weight_grams": item.weight_grams,
                "calories_per_100g": item.calories_per_100g,
                "protein_g": item.protein_g,
                "carbs_g": item.carbs_g,
                "fat_g": item.fat_g,
                "created_at": meal.created_at,
            }
            for idx, item in enumerate(estimation.items)
        ],
        "ai_summary": estimation.ai_summary,
        "refinement_changes": estimation.changes_made,
    }


# NDJSON streaming responses must not be buffered by the ASGI server or any
# reverse proxy, or the client sees the whole payload at once instead of a live
# stream. X-Accel-Buffering disables nginx buffering; no-cache is belt-and-braces.
_STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def photo_job_request_key(job: MealAnalysisJob) -> str:
    """The quota key a photo job was charged under (see check_and_consume_ai_credit)."""
    return job.client_request_id or job.id


def _serialize_meal(meal: Meal) -> dict:
    """Full MealResponse contract as a JSON-ready dict (for the `done` event)."""
    return MealResponse.model_validate(meal).model_dump(mode="json")


@router.post("/text", response_model=MealResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_ai_consent)])
async def log_meal_via_text(
    payload: MealCreateText,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> Meal:
    """Logs a meal by parsing free-form written text."""
    # 0. Idempotency: return the existing meal on a repeat request id.
    existing = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
    if existing is not None:
        return existing

    request_key = payload.client_request_id or new_ai_request_key()
    await check_and_consume_ai_credit(current_user, db, source_type="text", request_key=request_key)

    ai_service = AICalorieEstimationService(db)

    # 1. Build user context
    user_context = await _build_user_context(
        db,
        current_user,
        _primary_locale(accept_language),
    )

    # 2. Fetch calorie estimation from AI Orchestrator
    try:
        estimation = await ai_service.estimate_from_text(
            text=payload.text,
            user_context=user_context,
            user_id=current_user.id,
            additional_context=payload.additional_context,
        )
    except Exception:
        user_id = current_user.id
        await db.rollback()
        await refund_ai_credit(db, user_id, request_key)
        raise

    # 3. Build and commit the entities
    meal = await _process_and_save_meal(
        db=db,
        user=current_user,
        source_type="text",
        original_input=payload.text,
        image_url=None,
        audio_url=None,
        estimation=estimation,
        client_request_id=payload.client_request_id,
        meal_category=payload.meal_category,
    )
    return meal


@router.get("/barcode/{code}", response_model=BarcodeProductResponse)
async def lookup_barcode_product(
    code: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> BarcodeProductResponse:
    """Looks up packaged food nutrition by EAN/UPC barcode (PostgreSQL cache + Open Food Facts v2)."""
    _ = current_user
    locale = _primary_locale(accept_language)
    service = BarcodeLookupService(db)
    try:
        product = await service.lookup_product(code, locale=locale)
    except InvalidBarcodeFormatError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_BARCODE_FORMAT", "message": str(exc)},
        ) from exc
    except BarcodeProductNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "BARCODE_NOT_FOUND", "message": str(exc)},
        ) from exc
    return to_barcode_response(product, locale=locale)


@router.post("/barcode", response_model=MealResponse, status_code=status.HTTP_201_CREATED)
async def log_meal_via_barcode(
    payload: MealCreateBarcode,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> Meal:
    """Logs a pending meal from a packaged-food barcode without consuming AI credits."""
    existing = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
    if existing is not None:
        return existing

    locale = _primary_locale(accept_language)
    service = BarcodeLookupService(db)
    try:
        product = await service.lookup_product(payload.code, locale=locale)
    except InvalidBarcodeFormatError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_BARCODE_FORMAT", "message": str(exc)},
        ) from exc
    except BarcodeProductNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "BARCODE_NOT_FOUND", "message": str(exc)},
        ) from exc

    estimation = service.build_meal_estimate(
        product,
        weight_grams=payload.weight_grams,
        locale=locale,
    )
    meal = await _process_and_save_meal(
        db=db,
        user=current_user,
        source_type="barcode",
        original_input=f"barcode:{product.code}",
        image_url=product.image_url,
        audio_url=None,
        estimation=estimation,
        client_request_id=payload.client_request_id,
        meal_category=payload.meal_category,
    )
    return meal


@router.post("/menu-order", response_model=MealResponse, status_code=status.HTTP_201_CREATED)
async def log_meal_from_menu_order(
    payload: MealCreateMenuOrder,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Meal:
    """Logs an ordered menu dish as an unconfirmed pending meal (CueBite Pro or 1 free taste)."""
    if not await has_premium_access(current_user, db) and not await has_recent_free_taste(
        db, current_user.id, TASTE_MENU_SCAN_SOURCE
    ):
        await ensure_pro_feature(current_user, db, "menu_scan")
    existing = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
    if existing is not None:
        return existing

    items = [
        MealEstimateItem(
            name=item.name,
            quantity_estimate=item.quantity_estimate,
            weight_grams=item.weight_grams,
            calories_per_100g=item.calories_per_100g,
            protein_g=item.protein_g,
            carbs_g=item.carbs_g,
            fat_g=item.fat_g,
            estimated_calories=round(item.weight_grams * item.calories_per_100g / 100),
            image_url=item.image_url,
        )
        for item in payload.items
    ]
    total_protein = (
        round(sum(i.protein_g or 0.0 for i in items), 1)
        if any(i.protein_g is not None for i in items)
        else None
    )
    total_carbs = (
        round(sum(i.carbs_g or 0.0 for i in items), 1)
        if any(i.carbs_g is not None for i in items)
        else None
    )
    total_fat = (
        round(sum(i.fat_g or 0.0 for i in items), 1)
        if any(i.fat_g is not None for i in items)
        else None
    )
    total_calories = sum(i.estimated_calories for i in items)

    estimation = enforce_estimate_ingredient_invariants(
        MealEstimateResult(
            meal_name=payload.meal_name.strip(),
            estimated_calories=total_calories,
            estimated_min_calories=round(total_calories * 0.9),
            estimated_max_calories=round(total_calories * 1.1),
            confidence="medium",
            confidence_score=0.75,
            meal_category_suggestion=payload.meal_category,
            meal_category_confidence="high" if payload.meal_category else None,
            source_type="menu",
            items=items,
            total_protein_g=total_protein,
            total_carbs_g=total_carbs,
            total_fat_g=total_fat,
            estimation_reasoning=payload.estimation_reasoning,
            model_name="menu_order",
            prompt_version="menu_order_v1",
        )
    )

    return await _process_and_save_meal(
        db=db,
        user=current_user,
        source_type="menu",
        original_input=payload.meal_name.strip(),
        image_url=payload.image_url,
        audio_url=None,
        estimation=estimation,
        client_request_id=payload.client_request_id,
        meal_category=payload.meal_category,
    )



@router.post("/photo", response_model=MealResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_ai_consent)])
async def log_meal_via_photo(
    payload: MealCreatePhoto,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> Meal:
    """Logs a meal by analyzing an image URL with optional text description."""
    # 0. Idempotency: return the existing meal on a repeat request id.
    existing = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
    if existing is not None:
        return existing

    request_key = payload.client_request_id or new_ai_request_key()
    await check_and_consume_ai_credit(current_user, db, source_type="photo", request_key=request_key)

    ai_service = AICalorieEstimationService(db)

    # 1. Build user context
    user_context = await _build_user_context(
        db,
        current_user,
        _primary_locale(accept_language),
    )

    # 2. Fetch calorie estimation using Multimodal Vision AI
    try:
        estimation = await ai_service.estimate_from_image(
            image_url=payload.image_url,
            optional_hint=payload.text,
            user_context=user_context,
            user_id=current_user.id,
            additional_context=payload.additional_context,
        )
    except Exception:
        # Read before rollback: it expires the loaded user.
        user_id = current_user.id
        await db.rollback()
        await refund_ai_credit(db, user_id, request_key)
        raise

    # 3. Build and commit entities
    raw_desc = estimation.meal_name.strip() or (payload.text or "Meal photo")
    meal = await _process_and_save_meal(
        db=db,
        user=current_user,
        source_type="photo",
        original_input=raw_desc,
        image_url=payload.image_url,
        audio_url=None,
        estimation=estimation,
        client_request_id=payload.client_request_id,
        meal_category=payload.meal_category,
    )
    return meal


@router.post("/photo/analysis", response_model=MealPhotoAnalysisStartResponse, status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_ai_consent)])
async def start_photo_analysis(
    payload: MealPhotoAnalysisCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> MealPhotoAnalysisStartResponse:
    existing_job = await _find_existing_analysis_by_request_id(db, current_user.id, payload.client_request_id)
    if existing_job is not None:
        return MealPhotoAnalysisStartResponse(
            id=existing_job.id,
            status=existing_job.status,
            meal_id=existing_job.meal_id,
        )

    existing_meal = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
    job_id = new_ai_request_key()
    if existing_meal is None:
        await check_and_consume_ai_credit(
            current_user,
            db,
            source_type="photo",
            request_key=payload.client_request_id or job_id,
        )
    job = MealAnalysisJob(
        id=job_id,
        user_id=current_user.id,
        status="completed" if existing_meal is not None else "queued",
        source_type="photo",
        image_url=payload.image_url,
        text=payload.text,
        additional_context=payload.additional_context,
        meal_category=payload.meal_category,
        locale=_primary_locale(accept_language),
        client_request_id=payload.client_request_id,
        meal_id=existing_meal.id if existing_meal is not None else None,
        completed_at=dt.datetime.now(dt.UTC) if existing_meal is not None else None,
    )
    db.add(job)
    await db.flush()
    await db.commit()

    if existing_meal is None:
        try:
            from app.tasks.meal_analysis import analyze_photo_meal

            logger.info(
                "event=meal_analysis_enqueue_started transport=poll job_id=%s user_id=%s client_request_id=%s",
                job.id,
                current_user.id,
                payload.client_request_id,
            )
            task = analyze_photo_meal.delay(job.id)
            job.celery_task_id = task.id
            await db.commit()
            logger.info(
                "event=meal_analysis_enqueue_succeeded transport=poll job_id=%s user_id=%s celery_task_id=%s",
                job.id,
                current_user.id,
                task.id,
            )
        except Exception as exc:
            logger.exception(
                "event=meal_analysis_queue_unavailable transport=poll job_id=%s user_id=%s "
                "client_request_id=%s job_status=%s error_type=%s error=%s",
                job.id,
                current_user.id,
                payload.client_request_id,
                job.status,
                type(exc).__name__,
                str(exc),
            )
            job.status = "failed"
            job.error_message = str(exc)
            await db.commit()
            await refund_ai_credit(db, current_user.id, photo_job_request_key(job))
            logger.error(
                "event=meal_analysis_queue_failure_persisted transport=poll job_id=%s user_id=%s job_status=%s",
                job.id,
                current_user.id,
                job.status,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Meal analysis queue is unavailable. Try again shortly.",
            )

    return MealPhotoAnalysisStartResponse(id=job.id, status=job.status, meal_id=job.meal_id)


@router.get("/photo/analysis/{analysis_id}", response_model=MealPhotoAnalysisStatusResponse)
async def get_photo_analysis(
    analysis_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MealPhotoAnalysisStatusResponse:
    result = await db.execute(
        select(MealAnalysisJob).where(
            MealAnalysisJob.id == analysis_id,
            MealAnalysisJob.user_id == current_user.id,
        )
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal analysis not found.",
        )
    return await _analysis_status_response(db, job)


@router.delete("/photo/analysis/request/{client_request_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_photo_analysis(
    client_request_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Cancel the durable photo job started by this client request.

    The DB state is changed first so a task racing toward persistence can see
    the cancellation. Celery termination then interrupts an already-running
    task; revoking alone would only prevent queued tasks from starting.
    """
    job = await _find_existing_analysis_by_request_id(db, current_user.id, client_request_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meal analysis not found.")
    if job.status in {"failed", "cancelled"}:
        return

    # The UI can still show "processing" for a few milliseconds after the
    # worker commits. Honor the user's X in that race by removing the resulting
    # unconfirmed meal as part of the same cancellation operation.
    if job.status == "completed" and job.meal_id is not None:
        meal = await db.get(Meal, job.meal_id)
        if meal is not None and meal.confirmed_calories is None:
            meal_date = meal.local_date
            await db.delete(meal)
            await db.flush()
            await SummaryService(db).sync_daily_summary(current_user.id, meal_date)
            await InsightVersionService(db).record(
                current_user.id,
                DomainEvent.MEAL_DELETED,
                affected_date=meal_date,
            )
        job.status = "cancelled"
        job.meal_id = None
        job.completed_at = dt.datetime.now(dt.UTC)
        await db.commit()
        await refund_ai_credit(db, current_user.id, photo_job_request_key(job))
        return

    job.status = "cancelled"
    job.error_message = None
    job.completed_at = dt.datetime.now(dt.UTC)
    task_id = job.celery_task_id
    request_key = photo_job_request_key(job)
    await db.commit()
    await refund_ai_credit(db, current_user.id, request_key)

    if task_id:
        from app.worker.celery_app import celery_app

        celery_app.control.revoke(task_id, terminate=True, signal="SIGTERM")
    logger.info(
        "event=meal_analysis_cancelled job_id=%s user_id=%s celery_task_id=%s",
        job.id,
        current_user.id,
        task_id,
    )


@router.post("/voice", response_model=MealResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_ai_consent)])
async def log_meal_via_voice(
    payload: MealCreateVoice,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> Meal:
    """Logs a meal by transcribing a recorded audio file URL and parsing the text."""
    # 0. Idempotency: return the existing meal on a repeat request id.
    existing = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
    if existing is not None:
        return existing

    request_key = payload.client_request_id or new_ai_request_key()
    await check_and_consume_ai_credit(current_user, db, source_type="voice", request_key=request_key)

    ai_service = AICalorieEstimationService(db)

    # 1. Build user context
    user_context = await _build_user_context(
        db,
        current_user,
        _primary_locale(accept_language),
    )

    # 2. Transcribe voice note and estimate caloric components
    try:
        transcript, estimation = await ai_service.estimate_from_voice(
            audio_url=payload.audio_url,
            user_context=user_context,
            user_id=current_user.id,
            additional_context=payload.additional_context,
        )
    except Exception:
        # Read before rollback: it expires the loaded user.
        user_id = current_user.id
        await db.rollback()
        await refund_ai_credit(db, user_id, request_key)
        raise

    # 3. Build and commit entities
    meal = await _process_and_save_meal(
        db=db,
        user=current_user,
        source_type="voice",
        original_input=transcript,
        image_url=None,
        audio_url=payload.audio_url,
        estimation=estimation,
        client_request_id=payload.client_request_id,
        meal_category=payload.meal_category,
    )
    return meal


# Text/voice analyses run in the API process, detached from the request that
# started them (see _durable_inline_stream): a dropped connection never
# cancels the analysis, and a reconnect with the same client_request_id
# re-attaches to it. The owner TTL only guards against a process dying
# mid-run; a normal run releases it as soon as it ends.
_INLINE_OWNER_TTL_SECONDS = 300
_INLINE_RELAY_DEADLINE_SECONDS = 180
_inline_runs: set[asyncio.Task] = set()

InlineWork = Callable[[AsyncSession], AsyncIterator[dict]]


async def _text_analysis_events(
    db: AsyncSession, user: User, payload: MealCreateText, locale: str, request_key: str | None = None
) -> AsyncIterator[dict]:
    """status -> meal_name -> item* -> done (or a single error event)."""
    try:
        existing = await _find_existing_by_request_id(db, user.id, payload.client_request_id)
        if existing is not None:
            yield protocol.done(_serialize_meal(existing))
            return

        ai_service = AICalorieEstimationService(db)
        user_context = await _build_user_context(db, user, locale)
        yield protocol.status("processing")

        estimation: MealEstimateResult | None = None
        async for ev in ai_service.stream_estimate_from_text(
            payload.text,
            user_context=user_context,
            user_id=user.id,
            additional_context=payload.additional_context,
        ):
            if ev.get("type") == "__complete__":
                estimation = ev["result"]
            else:
                yield ev

        if estimation is None:
            raise RuntimeError("stream produced no result")

        meal = await _process_and_save_meal(
            db=db,
            user=user,
            source_type="text",
            original_input=payload.text,
            image_url=None,
            audio_url=None,
            estimation=estimation,
            client_request_id=payload.client_request_id,
            meal_category=payload.meal_category,
        )
        await db.commit()
        yield protocol.done(_serialize_meal(meal))
    except Exception:  # noqa: BLE001 — surface as a protocol error, never a 500 mid-stream
        logger.exception("Text meal stream failed")
        user_id = user.id
        await db.rollback()
        try:
            await refund_ai_credit(db, user_id, request_key)
        except Exception:  # noqa: BLE001 — a failed refund must not hide the error event
            logger.exception("event=ai_credit_refund_failed user_id=%s", user_id)
        yield protocol.error("stream_failed", "AI inference failed. Please try again.")


async def _voice_analysis_events(
    db: AsyncSession, user: User, payload: MealCreateVoice, locale: str, request_key: str | None = None
) -> AsyncIterator[dict]:
    """status(transcribing) -> status(processing) -> meal_name -> item* -> done."""
    try:
        existing = await _find_existing_by_request_id(db, user.id, payload.client_request_id)
        if existing is not None:
            yield protocol.done(_serialize_meal(existing))
            return

        ai_service = AICalorieEstimationService(db)
        user_context = await _build_user_context(db, user, locale)

        yield protocol.status("transcribing")
        transcription = await ai_service.speech_service.transcribe_audio(
            audio_url=payload.audio_url,
            user_id=user.id,
        )
        transcript = transcription.transcript

        yield protocol.status("processing")
        estimation: MealEstimateResult | None = None
        async for ev in ai_service.stream_estimate_from_text(
            transcript,
            user_context=user_context,
            user_id=user.id,
            is_voice=True,
            channel="voice",
            transcription_confidence=transcription.confidence,
            additional_context=payload.additional_context,
        ):
            if ev.get("type") == "__complete__":
                estimation = ev["result"]
            else:
                yield ev

        if estimation is None:
            raise RuntimeError("stream produced no result")
        if transcription.inference_log_id is not None:
            estimation.linked_inference_log_ids.append(transcription.inference_log_id)

        meal = await _process_and_save_meal(
            db=db,
            user=user,
            source_type="voice",
            original_input=transcript,
            image_url=None,
            audio_url=payload.audio_url,
            estimation=estimation,
            client_request_id=payload.client_request_id,
            meal_category=payload.meal_category,
        )
        await db.commit()
        yield protocol.done(_serialize_meal(meal))
    except Exception:  # noqa: BLE001
        logger.exception("Voice meal stream failed")
        user_id = user.id
        await db.rollback()
        try:
            await refund_ai_credit(db, user_id, request_key)
        except Exception:  # noqa: BLE001 — a failed refund must not hide the error event
            logger.exception("event=ai_credit_refund_failed user_id=%s", user_id)
        yield protocol.error("stream_failed", "AI inference failed. Please try again.")


async def _run_inline_analysis(job_id: str, work: InlineWork) -> None:
    """The detached run: publishes every event to the bus, then releases
    ownership so a retry after a failure can start a fresh run."""
    try:
        async with SessionLocal() as db:
            async for ev in work(db):
                await stream_bus.publish(job_id, ev)
    except Exception:  # noqa: BLE001 — the relay must always get a terminal event
        logger.exception("event=inline_meal_analysis_failed job_id=%s", job_id)
        await stream_bus.publish(job_id, protocol.error("stream_failed", "AI inference failed. Please try again."))
    finally:
        try:
            await stream_bus.release(job_id)
        except Exception:  # noqa: BLE001 — the TTL frees it anyway
            logger.warning("event=inline_meal_analysis_release_failed job_id=%s", job_id)


async def _relay_inline(job_id: str, pubsub, user_id: int, client_request_id: str) -> AsyncIterator[str]:
    """Replays the run's snapshot, then tails it live until a terminal event.
    Heartbeats keep slow connections open; the saved meal is the fallback
    once the snapshot has expired."""
    max_index = -1
    emitted_name = False
    snapshot = await stream_bus.read_state(job_id)
    if snapshot:
        if snapshot.get("meal_name"):
            emitted_name = True
            yield protocol.line(snapshot["meal_name"])
        for it in snapshot.get("items", []):
            if it.get("index", -1) > max_index:
                max_index = it["index"]
                yield protocol.line(it)
        if snapshot.get("terminal"):
            yield protocol.line(snapshot["terminal"])
            return

    deadline = time.monotonic() + _INLINE_RELAY_DEADLINE_SECONDS
    while True:
        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
        if msg is None:
            async with SessionLocal() as db:
                saved = await _find_existing_by_request_id(db, user_id, client_request_id)
            if saved is not None:
                yield protocol.line(protocol.done(_serialize_meal(saved)))
                return
            if time.monotonic() > deadline:
                yield protocol.line(
                    protocol.error("timeout", "Analysis is taking longer than expected. Check back shortly.")
                )
                return
            yield protocol.line(protocol.status("processing"))
            continue
        try:
            ev = json.loads(msg["data"])
        except (json.JSONDecodeError, TypeError):
            continue
        etype = ev.get("type")
        if etype == "meal_name":
            if not emitted_name:
                emitted_name = True
                yield protocol.line(ev)
        elif etype == "item":
            if ev.get("index", -1) > max_index:
                max_index = ev["index"]
                yield protocol.line(ev)
        elif etype in ("done", "error"):
            yield protocol.line(ev)
            return
        else:
            yield protocol.line(ev)


async def _durable_inline_stream(user: User, client_request_id: str | None, work: InlineWork) -> AsyncIterator[str]:
    """Streams ``work`` so that the analysis outlives the connection.

    Without a request id, or when Redis is unavailable, it runs inside the
    request as before (a disconnect then cancels it)."""
    if client_request_id:
        job_id = f"inline:{user.id}:{client_request_id}"
        try:
            # Subscribe before anything can publish, so no event is missed.
            pubsub = await stream_bus.subscribe(job_id)
        except Exception:  # noqa: BLE001
            logger.warning("event=inline_meal_stream_bus_unavailable job_id=%s", job_id)
            pubsub = None
        if pubsub is not None:
            try:
                if await stream_bus.claim(job_id, _INLINE_OWNER_TTL_SECONDS):
                    await stream_bus.reset_state(job_id)
                    task = asyncio.create_task(_run_inline_analysis(job_id, work))
                    _inline_runs.add(task)
                    task.add_done_callback(_inline_runs.discard)
                else:
                    logger.info("event=inline_meal_stream_reattached job_id=%s", job_id)
                async for line in _relay_inline(job_id, pubsub, user.id, client_request_id):
                    yield line
            finally:
                try:
                    await pubsub.unsubscribe()
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001
                    pass
            return

    async with SessionLocal() as db:
        async for ev in work(db):
            yield protocol.line(ev)


@router.post("/text/stream", dependencies=[Depends(require_ai_consent)])
async def stream_log_meal_via_text(
    payload: MealCreateText,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> StreamingResponse:
    """Streams a text meal analysis as NDJSON: status -> meal_name -> item* -> done.

    The final `done` event carries the persisted MealResponse; the meal is only
    written to the DB once the full estimate is validated. The analysis keeps
    running if the client disconnects; reconnecting with the same
    client_request_id resumes the stream.

    The free-tier quota is checked before streaming starts, so an exhausted
    quota is a plain HTTP 403 rather than an in-stream error.
    """
    locale = _primary_locale(accept_language)
    request_key = payload.client_request_id or new_ai_request_key()
    if await _find_existing_by_request_id(db, current_user.id, payload.client_request_id) is None:
        await check_and_consume_ai_credit(current_user, db, source_type="text", request_key=request_key)
    return StreamingResponse(
        _durable_inline_stream(
            current_user,
            payload.client_request_id,
            lambda db: _text_analysis_events(db, current_user, payload, locale, request_key),
        ),
        media_type=protocol.NDJSON_MEDIA_TYPE,
        headers=_STREAM_HEADERS,
    )


@router.post("/voice/stream", dependencies=[Depends(require_ai_consent)])
async def stream_log_meal_via_voice(
    payload: MealCreateVoice,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> StreamingResponse:
    """Streams a voice meal analysis: status(transcribing) -> status(processing)
    -> meal_name -> item* -> done. Transcription runs first, then the transcript
    flows through the same streaming text pipeline. Like text, it survives a
    dropped connection.

    The free-tier quota is checked before streaming starts, so an exhausted
    quota is a plain HTTP 403 rather than an in-stream error."""
    locale = _primary_locale(accept_language)
    request_key = payload.client_request_id or new_ai_request_key()
    if await _find_existing_by_request_id(db, current_user.id, payload.client_request_id) is None:
        await check_and_consume_ai_credit(current_user, db, source_type="voice", request_key=request_key)
    return StreamingResponse(
        _durable_inline_stream(
            current_user,
            payload.client_request_id,
            lambda db: _voice_analysis_events(db, current_user, payload, locale, request_key),
        ),
        media_type=protocol.NDJSON_MEDIA_TYPE,
        headers=_STREAM_HEADERS,
    )


_PHOTO_STREAM_DEADLINE_SECONDS = 180


async def _load_meal_dict(db: AsyncSession, user_id: int, meal_id: int) -> dict | None:
    result = await db.execute(
        select(Meal).where(Meal.id == meal_id, Meal.user_id == user_id).options(selectinload(Meal.items))
    )
    meal = result.scalar_one_or_none()
    return _serialize_meal(meal) if meal is not None else None


async def _photo_job_probe(job_id: str, user_id: int) -> tuple[dict | None, dict | None]:
    """Return safe worker diagnostics plus an optional terminal stream event.

    This durable probe makes a dead/misconfigured worker distinguishable from
    a slow AI provider without logging image URLs, prompts, or credentials.
    """
    async with SessionLocal() as db:
        result = await db.execute(
            select(MealAnalysisJob).where(MealAnalysisJob.id == job_id, MealAnalysisJob.user_id == user_id)
        )
        job = result.scalar_one_or_none()
        if job is None:
            return None, None
        diagnostics = {
            "status": job.status,
            "attempts": job.attempts,
            "has_celery_task_id": bool(job.celery_task_id),
        }
        if job.status == "completed" and job.meal_id is not None:
            meal_dict = await _load_meal_dict(db, user_id, job.meal_id)
            if meal_dict is not None:
                return diagnostics, protocol.done(meal_dict)
        if job.status == "failed":
            return (
                diagnostics,
                protocol.error(
                    "analysis_failed",
                    "We couldn't analyze this photo. Try again or add a short description.",
                ),
            )
        if job.status == "cancelled":
            return diagnostics, protocol.error("analysis_cancelled", "Photo analysis was cancelled.")
        return diagnostics, None


@router.post("/photo/stream", dependencies=[Depends(require_ai_consent)])
async def stream_log_meal_via_photo(
    payload: MealCreatePhoto,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> StreamingResponse:
    """Streams a photo meal analysis as NDJSON while the durable Celery worker
    runs the analysis. The worker publishes partial items to the Redis stream
    bus; this endpoint replays any missed snapshot then tails live events.

    Reconnect/fallback: the existing `POST /photo/analysis` + `GET .../{id}`
    poll pair remains the durable path — a client can always fall back to it,
    and this relay itself consults the DB job row as a safety net.

    The free-tier quota is checked before streaming starts (HTTP 403
    AI_QUOTA_EXCEEDED); a resumed request is not charged again.
    """
    new_job_id = new_ai_request_key()
    # A request that already has a job (running, done or failed) or a meal is
    # replayed below without a new analysis, so it is never charged again.
    is_replay = (
        await _find_existing_analysis_by_request_id(db, current_user.id, payload.client_request_id) is not None
        or await _find_existing_by_request_id(db, current_user.id, payload.client_request_id) is not None
    )
    if not is_replay:
        await check_and_consume_ai_credit(
            current_user,
            db,
            source_type="photo",
            request_key=payload.client_request_id or new_job_id,
        )

    async def gen():
        stream_started_at = time.monotonic()
        logger.info(
            "event=meal_analysis_stream_received user_id=%s client_request_id=%s has_hint=%s has_additional_context=%s",
            current_user.id,
            payload.client_request_id,
            bool(payload.text),
            bool(payload.additional_context),
        )
        # Phase 1 — durable job setup (short-lived session).
        async with SessionLocal() as db:
            existing_meal = await _find_existing_by_request_id(db, current_user.id, payload.client_request_id)
            if existing_meal is not None:
                logger.info(
                    "event=meal_analysis_stream_idempotent_result user_id=%s client_request_id=%s meal_id=%s",
                    current_user.id,
                    payload.client_request_id,
                    existing_meal.id,
                )
                yield protocol.line(protocol.done(_serialize_meal(existing_meal)))
                return

            job = await _find_existing_analysis_by_request_id(db, current_user.id, payload.client_request_id)
            reused_job = job is not None
            if job is None:
                job = MealAnalysisJob(
                    id=new_job_id,
                    user_id=current_user.id,
                    status="queued",
                    source_type="photo",
                    image_url=payload.image_url,
                    text=payload.text,
                    additional_context=payload.additional_context,
                    meal_category=payload.meal_category,
                    locale=_primary_locale(accept_language),
                    client_request_id=payload.client_request_id,
                )
                db.add(job)
                await db.flush()
                try:
                    from app.tasks.meal_analysis import analyze_photo_meal

                    logger.info(
                        "event=meal_analysis_enqueue_started transport=stream job_id=%s user_id=%s "
                        "client_request_id=%s",
                        job.id,
                        current_user.id,
                        payload.client_request_id,
                    )
                    task = analyze_photo_meal.delay(job.id)
                    job.celery_task_id = task.id
                    await db.commit()
                    logger.info(
                        "event=meal_analysis_enqueue_succeeded transport=stream job_id=%s user_id=%s celery_task_id=%s",
                        job.id,
                        current_user.id,
                        task.id,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception(
                        "event=meal_analysis_queue_unavailable transport=stream job_id=%s user_id=%s "
                        "client_request_id=%s job_status=%s error_type=%s error=%s",
                        job.id,
                        current_user.id,
                        payload.client_request_id,
                        job.status,
                        type(exc).__name__,
                        str(exc),
                    )
                    job.status = "failed"
                    job.error_message = str(exc)
                    await db.commit()
                    await refund_ai_credit(db, current_user.id, photo_job_request_key(job))
                    logger.error(
                        "event=meal_analysis_queue_failure_persisted transport=stream job_id=%s user_id=%s "
                        "job_status=%s",
                        job.id,
                        current_user.id,
                        job.status,
                    )
                    yield protocol.line(
                        protocol.error("queue_unavailable", "Meal analysis queue is unavailable. Try again shortly.")
                    )
                    return
            job_id = job.id
            job_status = job.status
            job_meal_id = job.meal_id
            job_attempts = job.attempts
            has_celery_task_id = bool(job.celery_task_id)

        logger.info(
            "event=meal_analysis_stream_job_ready job_id=%s user_id=%s client_request_id=%s "
            "status=%s attempts=%s has_celery_task_id=%s reused=%s",
            job_id,
            current_user.id,
            payload.client_request_id,
            job_status,
            job_attempts,
            has_celery_task_id,
            reused_job,
        )

        # Fast path — job already completed (idempotent replay).
        if job_status == "completed" and job_meal_id is not None:
            async with SessionLocal() as db:
                meal_dict = await _load_meal_dict(db, current_user.id, job_meal_id)
            if meal_dict is not None:
                logger.info(
                    "event=meal_analysis_stream_completed_replay job_id=%s meal_id=%s",
                    job_id,
                    job_meal_id,
                )
                yield protocol.line(protocol.done(meal_dict))
                return

        # Phase 2 — relay from the stream bus. Subscribe BEFORE reading the
        # snapshot so nothing published in between is lost; dedupe by item index.
        pubsub = await stream_bus.subscribe(job_id)
        emitted_name = False
        max_index = -1
        heartbeat_count = 0
        outcome = "client_disconnected"
        try:
            snapshot = await stream_bus.read_state(job_id)
            if snapshot:
                if snapshot.get("regions"):
                    yield protocol.line(snapshot["regions"])
                if snapshot.get("meal_name"):
                    yield protocol.line(snapshot["meal_name"])
                    emitted_name = True
                for it in snapshot.get("items", []):
                    idx = it.get("index", -1)
                    if idx > max_index:
                        max_index = idx
                        yield protocol.line(it)
                if snapshot.get("terminal"):
                    outcome = f"snapshot_{snapshot['terminal'].get('type', 'terminal')}"
                    yield protocol.line(snapshot["terminal"])
                    return

            deadline = time.monotonic() + _PHOTO_STREAM_DEADLINE_SECONDS
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
                if msg is None:
                    # No live event — check the durable job row, then heartbeat.
                    heartbeat_count += 1
                    diagnostics, term = await _photo_job_probe(job_id, current_user.id)
                    if heartbeat_count == 1 or heartbeat_count % 3 == 0:
                        log = (
                            logger.warning
                            if diagnostics and diagnostics["status"] == "queued" and diagnostics["attempts"] == 0
                            else logger.info
                        )
                        log(
                            "event=meal_analysis_stream_waiting job_id=%s status=%s attempts=%s "
                            "has_celery_task_id=%s heartbeat=%s elapsed_ms=%s",
                            job_id,
                            diagnostics.get("status") if diagnostics else "missing",
                            diagnostics.get("attempts") if diagnostics else None,
                            diagnostics.get("has_celery_task_id") if diagnostics else None,
                            heartbeat_count,
                            int((time.monotonic() - stream_started_at) * 1000),
                        )
                    if term is not None:
                        outcome = f"database_{term.get('type', 'terminal')}"
                        yield protocol.line(term)
                        return
                    if time.monotonic() > deadline:
                        outcome = "relay_timeout"
                        logger.error(
                            "event=meal_analysis_stream_timeout job_id=%s status=%s attempts=%s elapsed_ms=%s",
                            job_id,
                            diagnostics.get("status") if diagnostics else "missing",
                            diagnostics.get("attempts") if diagnostics else None,
                            int((time.monotonic() - stream_started_at) * 1000),
                        )
                        yield protocol.line(
                            protocol.error("timeout", "Analysis is taking longer than expected. Check back shortly.")
                        )
                        return
                    yield protocol.line(protocol.status("processing"))
                    continue

                try:
                    ev = json.loads(msg["data"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning("event=meal_analysis_stream_invalid_bus_event job_id=%s", job_id)
                    continue
                etype = ev.get("type")
                logger.info(
                    "event=meal_analysis_stream_event_received job_id=%s event_type=%s item_index=%s",
                    job_id,
                    etype,
                    ev.get("index"),
                )
                if etype == "meal_name":
                    if not emitted_name:
                        emitted_name = True
                        yield protocol.line(ev)
                elif etype == "item":
                    idx = ev.get("index", -1)
                    if idx > max_index:
                        max_index = idx
                        yield protocol.line(ev)
                elif etype in ("done", "error"):
                    outcome = f"live_{etype}"
                    yield protocol.line(ev)
                    return
                else:
                    yield protocol.line(ev)
        finally:
            try:
                await pubsub.unsubscribe()
                await pubsub.aclose()
            except Exception:  # noqa: BLE001
                pass
            logger.info(
                "event=meal_analysis_stream_closed job_id=%s outcome=%s elapsed_ms=%s",
                job_id,
                outcome,
                int((time.monotonic() - stream_started_at) * 1000),
            )

    return StreamingResponse(gen(), media_type=protocol.NDJSON_MEDIA_TYPE, headers=_STREAM_HEADERS)


@router.get("", response_model=list[MealResponse])
async def list_user_meals(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[Meal]:
    """Retrieves a paginated timeline of meals logged by the user."""
    meal_repo = MealRepository(db)

    cutoff = None
    if not await has_premium_access(current_user, db):
        cutoff = free_history_cutoff()

    return await meal_repo.get_by_user(
        user_id=current_user.id,
        skip=skip,
        limit=limit,
        cutoff_date=cutoff,
    )


@router.get("/date/{date_val}", response_model=list[MealResponse])
async def list_meals_on_date(
    date_val: dt.date,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[Meal]:
    """Retrieves all meals logged on a specific calendar date (YYYY-MM-DD)."""
    await ensure_history_date_access(date_val, current_user, db)
    meal_repo = MealRepository(db)
    return await meal_repo.get_user_meals_on_date(user_id=current_user.id, date_val=date_val)


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_media(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Uploads a media file and returns a URL usable by AI providers and clients."""
    allowed_types = {
        "application/octet-stream",
        "audio/3gpp",
        "audio/aac",
        "audio/m4a",
        "audio/mp4",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/x-m4a",
        "audio/x-wav",
        "audio/webm",
        "image/gif",
        "image/heic",
        "image/heif",
        "image/jpeg",
        "image/png",
        "image/webp",
    }
    if file.content_type and file.content_type.lower() not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Choose a supported photo or audio file.",
        )
    if file.size is not None and file.size <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The selected file is empty.",
        )
    if file.size is not None and file.size > settings.MEAL_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="The selected file is too large.",
        )
    return await save_upload(file, current_user.id)


@router.post("/{id}/refine", response_model=MealResponse, dependencies=[Depends(require_ai_consent)])
async def refine_meal_estimate(
    id: int,
    payload: MealRefineRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> dict:
    """Conversationally revises an existing AI meal estimate without saving it to the meal.

    CueBite Pro only: free accounts adjust grams and ingredients manually."""
    await ensure_pro_feature(current_user, db, "ai_refine")
    meal_repo = MealRepository(db)
    meal = await meal_repo.get(id)

    if not meal or meal.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal record not found or access forbidden.",
        )

    await ensure_history_date_access(meal.local_date, current_user, db)

    ai_service = AICalorieEstimationService(db)
    user_context = await _build_user_context(
        db,
        current_user,
        _primary_locale(accept_language),
    )
    previous_items = _meal_items_payload(meal)
    user_refinement = payload.user_refinement
    transcription_log_id: int | None = None

    if payload.refinement_type == "voice":
        try:
            transcription = await ai_service.speech_service.transcribe_audio(
                audio_url=payload.user_refinement,
                user_id=current_user.id,
            )
            user_refinement = transcription.transcript
            transcription_log_id = transcription.inference_log_id
        except Exception as exc:
            logger.exception("event=meal_refine_transcription_failed meal_id=%s", id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="I couldn't confidently update this estimate. Try adding a little more detail.",
            ) from exc

    try:
        estimation = await ai_service.refine_estimate(
            meal_snapshot=_meal_snapshot(meal),
            user_refinement=user_refinement,
            source_type=meal.source_type,
            user_context=user_context,
            user_id=current_user.id,
        )
    except Exception as exc:
        logger.exception("event=meal_refine_failed meal_id=%s", id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="I couldn't confidently update this estimate. Try adding a little more detail.",
        ) from exc

    estimation = enforce_estimate_ingredient_invariants(estimation)
    if transcription_log_id is not None:
        estimation.linked_inference_log_ids.append(transcription_log_id)

    revised_items = [item.model_dump() for item in estimation.items]
    revision = MealRevision(
        meal_id=meal.id,
        user_id=current_user.id,
        refinement_type=payload.refinement_type,
        user_input=user_refinement,
        previous_calories=meal.estimated_calories,
        revised_calories=estimation.estimated_calories,
        calorie_delta=estimation.estimated_calories - meal.estimated_calories,
        previous_items_json=json.dumps(previous_items, ensure_ascii=False),
        revised_items_json=json.dumps(revised_items, ensure_ascii=False),
        ai_summary=estimation.ai_summary,
        model_name=estimation.model_name,
        prompt_version=estimation.prompt_version,
    )
    db.add(revision)
    await db.flush()
    await AIInferenceLogger(db).link_to_meal(estimation.linked_inference_log_ids, meal.id)

    return _meal_response_dict(meal, estimation)


PHOTO_DETAILS_REVISION = "photo_details"


@router.post("/{id}/photo-details", response_model=MealResponse, dependencies=[Depends(require_ai_consent)])
async def apply_photo_details(
    id: int,
    payload: MealPhotoDetailsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default="en"),
) -> dict:
    """Folds the details added after the shutter into a finished photo estimate.

    Part of logging the photo, so it is free and not charged again: it only
    runs once, on a photo meal that has not been saved yet. Like ``/refine``
    it returns the revised estimate without writing it; saving the meal
    (``PATCH``) stores it."""
    meal = await MealRepository(db).get(id)
    if not meal or meal.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal record not found or access forbidden.",
        )
    if meal.source_type != "photo" or meal.confirmed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Details can only be added to a photo that is still being logged.",
        )
    already_applied = await db.scalar(
        select(MealRevision.id)
        .where(MealRevision.meal_id == meal.id, MealRevision.refinement_type == PHOTO_DETAILS_REVISION)
        .limit(1)
    )
    if already_applied is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Details were already added to this photo.",
        )

    ai_service = AICalorieEstimationService(db)
    details = payload.details.strip() if payload.details else ""
    transcription_log_id: int | None = None
    if payload.audio_url is not None:
        try:
            transcription = await ai_service.speech_service.transcribe_audio(
                audio_url=payload.audio_url,
                user_id=current_user.id,
            )
        except Exception as exc:
            logger.exception("event=photo_details_transcription_failed meal_id=%s", id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="I couldn't hear that note. Try again or type the details instead.",
            ) from exc
        details = transcription.transcript.strip()
        transcription_log_id = transcription.inference_log_id
    if len(details) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="I couldn't hear that note. Try again or type the details instead.",
        )

    user_context = await _build_user_context(db, current_user, _primary_locale(accept_language))
    previous_items = _meal_items_payload(meal)
    try:
        estimation = await ai_service.refine_estimate(
            meal_snapshot=_meal_snapshot(meal),
            user_refinement=f"Details the person added right after taking the photo: {details}",
            source_type=meal.source_type,
            user_context=user_context,
            user_id=current_user.id,
            model=settings.OPENROUTER_PHOTO_DETAILS_MODEL,
            input_type="photo_details",
        )
    except Exception as exc:
        logger.exception("event=photo_details_failed meal_id=%s", id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="I couldn't add those details. The estimate from the photo is unchanged.",
        ) from exc

    estimation = enforce_estimate_ingredient_invariants(estimation)
    if transcription_log_id is not None:
        estimation.linked_inference_log_ids.append(transcription_log_id)
    db.add(
        MealRevision(
            meal_id=meal.id,
            user_id=current_user.id,
            refinement_type=PHOTO_DETAILS_REVISION,
            user_input=details,
            previous_calories=meal.estimated_calories,
            revised_calories=estimation.estimated_calories,
            calorie_delta=estimation.estimated_calories - meal.estimated_calories,
            previous_items_json=json.dumps(previous_items, ensure_ascii=False),
            revised_items_json=json.dumps([item.model_dump() for item in estimation.items], ensure_ascii=False),
            ai_summary=estimation.ai_summary,
            model_name=estimation.model_name,
            prompt_version=estimation.prompt_version,
        )
    )
    await db.flush()
    await AIInferenceLogger(db).link_to_meal(estimation.linked_inference_log_ids, meal.id)
    logger.info(
        "event=photo_details_applied meal_id=%s voice=%s calorie_delta=%s",
        meal.id,
        payload.audio_url is not None,
        estimation.estimated_calories - meal.estimated_calories,
    )
    return _meal_response_dict(meal, estimation)


@router.get("/{id}", response_model=MealResponse)
async def get_meal_by_id(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Meal:
    """Fetches a specific logged meal by its ID."""
    meal_repo = MealRepository(db)
    meal = await meal_repo.get(id)

    if not meal or meal.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal record not found or access forbidden.",
        )
    await ensure_history_date_access(meal.local_date, current_user, db)
    return meal


@router.patch("/{id}", response_model=MealResponse)
async def update_meal(
    id: int,
    payload: MealUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Meal:
    """Updates meal attributes, such as manual calibration/confirmation of calories.

    Triggers a dynamic DailySummary update for the historical date the meal was logged.
    """
    meal_repo = MealRepository(db)
    meal = await meal_repo.get(id)

    if not meal or meal.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal record not found or access forbidden.",
        )

    await ensure_history_date_access(meal.local_date, current_user, db)

    previous_category = meal.meal_category
    previous_date = meal.local_date
    target_date = payload.logged_date
    if target_date is not None and target_date != previous_date:
        if target_date > client_today():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="A meal cannot be moved to a future date.",
            )
        await ensure_history_date_access(target_date, current_user, db)
        meal.created_at = moved_to_day(meal.created_at, target_date)
        meal.local_date = target_date

    # Perform repository updates. Ingredient quantity/density determine totals.
    try:
        updated_meal = await meal_repo.update(
            meal, payload.model_dump(exclude_unset=True, exclude={"logged_date"})
        )
    except InvalidMealIngredients as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    if payload.is_confirmed is True:
        from app.proactive_insights.analytics import InsightAnalytics
        await InsightAnalytics(db).record(
            user_id=current_user.id, event_name="meal_save_confirmed", source="backend",
            event_id=f"meal:{meal.id}:confirmed",
        )

    # When confirmed, learn the ingredient-derived total for future repeat logs.
    if payload.is_confirmed is True:
        try:
            food_memory_repo = FoodMemoryRepository(db)
            await food_memory_repo.upsert_from_meal(
                updated_meal,
                updated_meal.estimated_calories,
            )
        except Exception as e:
            logger.error(f"Failed to update food memory on meal confirmation: {e}")

    # Recalculate summary balance for this meal's day (and the day it left).
    try:
        summary_service = SummaryService(db)
        await summary_service.sync_daily_summary(current_user.id, updated_meal.local_date)
        if updated_meal.local_date != previous_date:
            await summary_service.sync_daily_summary(current_user.id, previous_date)
    except Exception as e:
        logger.error(f"Failed to synchronize daily summary during meal adjustment: {e}")

    events: list[DomainEvent] = []
    if payload.meal_category is not None and payload.meal_category != previous_category:
        events.append(DomainEvent.MEAL_CATEGORY_CHANGED)
    correction_fields = {
        "is_confirmed",
        "meal_name",
        "estimated_min_calories",
        "estimated_max_calories",
        "total_protein_g",
        "total_carbs_g",
        "total_fat_g",
        "items",
    }
    if correction_fields.intersection(payload.model_fields_set):
        events.append(DomainEvent.MEAL_CORRECTED)
    if not events:
        events.append(DomainEvent.MEAL_UPDATED)
    await InsightVersionService(db).record(
        current_user.id,
        *events,
        affected_date=updated_meal.local_date,
    )
    if updated_meal.local_date != previous_date:
        await InsightVersionService(db).record(
            current_user.id,
            DomainEvent.MEAL_UPDATED,
            affected_date=previous_date,
        )
    from app.tasks.memory import enqueue_memory_distillation

    enqueue_memory_distillation(current_user.id)

    # A manual edit replaces every item row (see MealRepository.update), so
    # new items always start without an image even if the old ones had one.
    if "items" in payload.model_fields_set and updated_meal.source_type != "barcode":
        from app.tasks.ingredient_images import enqueue_ingredient_images

        enqueue_ingredient_images(updated_meal.id, user_id=current_user.id)

    return updated_meal


@router.delete("/{id}", status_code=status.HTTP_200_OK)
async def delete_meal(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Deletes a logged meal.

    Immediately updates the caloric DailySummary for the day this meal was deleted from.
    """
    meal_repo = MealRepository(db)
    meal = await meal_repo.get(id)

    if not meal or meal.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal record not found or access forbidden.",
        )

    meal_date = meal.local_date

    # Perform the deletion
    await meal_repo.remove(id)

    # Synchronize caloric balance for the day
    try:
        summary_service = SummaryService(db)
        await summary_service.sync_daily_summary(current_user.id, meal_date)
    except Exception as e:
        logger.error(f"Failed to re-sync daily summary after meal deletion: {e}")

    await InsightVersionService(db).record(
        current_user.id,
        DomainEvent.MEAL_DELETED,
        affected_date=meal_date,
    )

    # Commit here so a successful HTTP response means the deletion is durable.
    # Request dependency teardown may otherwise discover a commit failure only
    # after the client has already received a success response.
    try:
        await db.commit()
    except Exception:
        logger.exception("Failed to commit meal deletion: meal_id=%s user_id=%s", id, current_user.id)
        raise

    logger.info("Meal deletion committed: meal_id=%s user_id=%s", id, current_user.id)
    return {"message": "Meal entry successfully removed."}
