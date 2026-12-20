"""Sharing a meal at the table: one person shows a QR code, the other scans it.

The QR holds a public code and a random secret. Only the secret's hash is
stored, and every lookup needs both, so codes cannot be walked to read other
people's meals. The other person gets a copy of their part of the meal; the
owner's meal shrinks to what is left only once the part is actually taken.
"""

import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import secrets

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult
from app.api.v1.routes.meals import _process_and_save_meal
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.insights.versioning import DomainEvent, InsightVersionService
from app.models.meal import Meal, MealItem
from app.models.meal_share import MealShare
from app.models.user import User
from app.repositories.meal import MealRepository
from app.schemas.meal import MealResponse
from app.schemas.meal_share import (
    MealShareClaim,
    MealShareCreate,
    MealShareCreated,
    MealShareSecret,
    MealShareStatus,
    SharedPortion,
)
from app.services.meal_invariants import InvalidMealIngredients
from app.services.summary import SummaryService

logger = logging.getLogger("app.api.meal_shares")
router = APIRouter()

SHARE_LIFETIME = dt.timedelta(hours=24)
LINK_SCHEME = "cuebite://share"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is not None and value.tzinfo is None:  # SQLite returns naive UTC
        return value.replace(tzinfo=dt.UTC)
    return value


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _item_calories(weight_grams: int, calories_per_100g: float) -> int:
    return max(0, int(math.floor(weight_grams * calories_per_100g / 100 + 0.5)))


def _scaled_item(item: MealItem, share: float) -> dict:
    weight = max(1, round(item.weight_grams * share))
    ratio = weight / item.weight_grams if item.weight_grams else share

    def scale(value: float | None) -> float | None:
        return None if value is None else round(value * ratio, 1)

    return {
        "name": item.name,
        "quantity_estimate": item.quantity_estimate if weight == item.weight_grams else f"{weight} g",
        "weight_grams": weight,
        "calories_per_100g": item.calories_per_100g,
        "protein_g": scale(item.protein_g),
        "carbs_g": scale(item.carbs_g),
        "fat_g": scale(item.fat_g),
        "estimated_calories": _item_calories(weight, item.calories_per_100g),
        "image_url": item.image_url,
    }


def _totals(items: list[dict], meal: Meal) -> dict:
    """Macro totals for a part of ``meal``: from the ingredients when they all
    carry macros, else the meal's totals scaled by calories."""
    calories = sum(item["estimated_calories"] for item in items)
    whole = sum(item.estimated_calories for item in meal.items) or meal.estimated_calories
    ratio = calories / whole if whole else 0
    totals: dict = {"estimated_calories": calories}
    for field in ("protein_g", "carbs_g", "fat_g"):
        values = [item[field] for item in items]
        if all(value is not None for value in values):
            totals[f"total_{field}"] = round(sum(values), 1)
        else:
            meal_total = getattr(meal, f"total_{field}")
            totals[f"total_{field}"] = None if meal_total is None else round(meal_total * ratio, 1)
    return totals


def _shares_by_item(meal: Meal, payload: MealShareCreate) -> dict[int, float]:
    """The other person's part of each ingredient, by item id."""
    if payload.mode == "copy":
        return {item.id: 1.0 for item in meal.items}
    if payload.mode == "even":
        return {item.id: 0.5 for item in meal.items}
    if payload.mode == "custom":
        return {item.id: float(payload.share or 0) for item in meal.items}
    known = {item.id for item in meal.items}
    chosen = {split.item_id: split.share for split in payload.items or []}
    unknown = set(chosen) - known
    if unknown:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "UNKNOWN_INGREDIENT",
            "Some ingredients are not part of this meal.",
        )
    return {item.id: chosen.get(item.id, 0.0) for item in meal.items}


def _owner_items(meal: Meal, split: list[dict]) -> list[dict]:
    """The owner's ingredients once the other part is taken."""
    by_id = {entry["item_id"]: entry["share"] for entry in split}
    by_name = {entry["name"].strip().lower(): entry["share"] for entry in split}
    kept: list[dict] = []
    for item in meal.items:
        given = by_id.get(item.id)
        if given is None:
            # The meal was edited after the code was made: match by name.
            given = by_name.get(item.name.strip().lower(), 0.0)
        if given >= 1:
            continue
        kept.append(_scaled_item(item, 1 - given))
    return kept


async def _load_meal(db: AsyncSession, meal_id: int | None) -> Meal | None:
    if meal_id is None:
        return None
    result = await db.execute(
        select(Meal)
        .where(Meal.id == meal_id)
        .options(selectinload(Meal.items))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _find_share(db: AsyncSession, payload: MealShareSecret, *, lock: bool = False) -> MealShare:
    query = select(MealShare).where(MealShare.code == payload.code)
    if lock:
        query = query.with_for_update()
    share = (await db.execute(query)).scalar_one_or_none()
    # Unknown code, wrong secret and a withdrawn code all look the same.
    if share is None or share.revoked_at is not None or not hmac.compare_digest(
        share.secret_hash, _hash(payload.secret)
    ):
        raise _error(status.HTTP_404_NOT_FOUND, "SHARE_NOT_FOUND", "This shared meal was not found.")
    return share


def _check_claimable(share: MealShare, user: User) -> None:
    if share.owner_user_id == user.id:
        raise _error(status.HTTP_409_CONFLICT, "OWN_SHARE", "This is your own meal.")
    if share.claimed_at is not None and share.claimed_by_user_id != user.id:
        raise _error(status.HTTP_409_CONFLICT, "SHARE_ALREADY_USED", "Someone already added this meal.")
    if share.claimed_at is None and _aware(share.expires_at) <= _now():
        raise _error(status.HTTP_410_GONE, "SHARE_EXPIRED", "This code has expired.")


def _portion(share: MealShare) -> SharedPortion:
    data = json.loads(share.portion_json)
    return SharedPortion(**data, mode=share.mode, expires_at=_aware(share.expires_at))


@router.post("/{id}/share", response_model=MealShareCreated, status_code=status.HTTP_201_CREATED)
async def create_meal_share(
    id: int,
    payload: MealShareCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MealShareCreated:
    """Makes the QR code for someone who ate part of this meal (or the same meal)."""
    meal = await _load_meal(db, id)
    if meal is None or meal.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meal record not found.")
    if meal.confirmed_at is None:
        raise _error(status.HTTP_409_CONFLICT, "MEAL_NOT_SAVED", "Save the meal before sharing it.")
    if not meal.items:
        raise _error(status.HTTP_409_CONFLICT, "MEAL_EMPTY", "This meal has no ingredients to share.")

    shares = _shares_by_item(meal, payload)
    if payload.mode != "copy" and all(share >= 1 for share in shares.values()):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "NOTHING_LEFT",
            "Keep at least part of one ingredient for yourself.",
        )
    portion_items = [_scaled_item(item, shares[item.id]) for item in meal.items if shares[item.id] > 0]
    portion = {
        "meal_name": meal.meal_name or meal.original_input,
        "image_url": meal.image_url,
        "source_type": meal.source_type,
        "items": portion_items,
        **_totals(portion_items, meal),
    }
    split = (
        []
        if payload.mode == "copy"
        else [
            {"item_id": item.id, "name": item.name, "share": shares[item.id]}
            for item in meal.items
            if shares[item.id] > 0
        ]
    )
    owner_calories = (
        meal.estimated_calories
        if payload.mode == "copy"
        else sum(item["estimated_calories"] for item in _owner_items(meal, split))
    )

    # One live code per meal: a new split replaces the previous one.
    await db.execute(
        update(MealShare)
        .where(
            MealShare.meal_id == meal.id,
            MealShare.claimed_at.is_(None),
            MealShare.revoked_at.is_(None),
        )
        .values(revoked_at=_now())
    )

    code = secrets.token_urlsafe(9)
    secret = secrets.token_urlsafe(16)
    expires_at = _now() + SHARE_LIFETIME
    share = MealShare(
        code=code,
        secret_hash=_hash(secret),
        owner_user_id=current_user.id,
        meal_id=meal.id,
        mode=payload.mode,
        portion_json=json.dumps(portion),
        owner_split_json=json.dumps(split),
        expires_at=expires_at,
    )
    db.add(share)
    await db.commit()

    return MealShareCreated(
        code=code,
        secret=secret,
        link=f"{LINK_SCHEME}/{code}?k={secret}",
        expires_at=expires_at,
        portion=_portion(share),
        owner_calories=owner_calories,
    )


@router.get("/shares/{code}", response_model=MealShareStatus)
async def get_meal_share_status(
    code: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MealShareStatus:
    """For the owner while the QR is on screen: has it been taken yet?"""
    share = (
        await db.execute(select(MealShare).where(MealShare.code == code).execution_options(populate_existing=True))
    ).scalar_one_or_none()
    if share is None or share.owner_user_id != current_user.id:
        raise _error(status.HTTP_404_NOT_FOUND, "SHARE_NOT_FOUND", "This shared meal was not found.")
    if share.claimed_at is not None:
        meal = await _load_meal(db, share.meal_id)
        return MealShareStatus(
            code=code,
            status="claimed",
            claimed_at=_aware(share.claimed_at),
            meal=MealResponse.model_validate(meal) if meal is not None else None,
        )
    if share.revoked_at is not None:
        return MealShareStatus(code=code, status="revoked")
    if _aware(share.expires_at) <= _now():
        return MealShareStatus(code=code, status="expired")
    return MealShareStatus(code=code, status="waiting")


@router.delete("/shares/{code}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_meal_share(
    code: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    share = (await db.execute(select(MealShare).where(MealShare.code == code))).scalar_one_or_none()
    if share is None or share.owner_user_id != current_user.id:
        raise _error(status.HTTP_404_NOT_FOUND, "SHARE_NOT_FOUND", "This shared meal was not found.")
    if share.claimed_at is not None:
        raise _error(status.HTTP_409_CONFLICT, "SHARE_ALREADY_USED", "Someone already added this meal.")
    if share.revoked_at is None:
        share.revoked_at = _now()
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/shared/preview", response_model=SharedPortion)
async def preview_shared_meal(
    payload: MealShareSecret,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SharedPortion:
    """What the scanned code would add, before the person accepts it."""
    share = await _find_share(db, payload)
    _check_claimable(share, current_user)
    return _portion(share)


@router.post("/shared/claim", response_model=MealResponse, status_code=status.HTTP_201_CREATED)
async def claim_shared_meal(
    payload: MealShareClaim,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Meal:
    """Adds the scanned portion to today's diary and settles the owner's meal."""
    share = await _find_share(db, payload, lock=True)
    _check_claimable(share, current_user)
    if share.claimed_at is not None:
        # The same person scanning twice gets the meal they already have.
        existing = await _load_meal(db, share.claimed_meal_id)
        if existing is not None:
            return existing
        raise _error(status.HTTP_409_CONFLICT, "SHARE_ALREADY_USED", "This meal was already added.")

    portion = json.loads(share.portion_json)
    source_type = portion.get("source_type") or "text"
    if source_type == "voice":
        source_type = "text"
    if source_type not in {"text", "photo", "barcode", "menu"}:
        source_type = "text"
    calories = int(portion["estimated_calories"])
    estimation = MealEstimateResult(
        meal_name=portion["meal_name"],
        estimated_calories=calories,
        estimated_min_calories=calories,
        estimated_max_calories=calories,
        confidence="high",
        source_type=source_type,
        items=[
            MealEstimateItem(
                name=item["name"],
                quantity_estimate=item.get("quantity_estimate"),
                weight_grams=item["weight_grams"],
                calories_per_100g=item["calories_per_100g"],
                protein_g=item.get("protein_g"),
                carbs_g=item.get("carbs_g"),
                fat_g=item.get("fat_g"),
                estimated_calories=item["estimated_calories"],
                image_url=item.get("image_url"),
            )
            for item in portion["items"]
        ],
        total_protein_g=portion.get("total_protein_g"),
        total_carbs_g=portion.get("total_carbs_g"),
        total_fat_g=portion.get("total_fat_g"),
        model_name="meal_share",
        prompt_version="meal_share_v1",
    )
    meal = await _process_and_save_meal(
        db=db,
        user=current_user,
        source_type=source_type,
        original_input=portion["meal_name"],
        image_url=portion.get("image_url"),
        audio_url=None,
        estimation=estimation,
        client_request_id=payload.client_request_id,
    )
    # Someone else already weighed this meal: it is saved, not a draft.
    meal.confirmed_calories = meal.estimated_calories
    meal.confirmed_at = _now()
    meal.correction_delta = 0
    meal.correction_percent = 0.0

    share.claimed_by_user_id = current_user.id
    share.claimed_meal_id = meal.id
    share.claimed_at = _now()
    await db.flush()

    await _settle_owner_meal(db, share)

    try:
        await SummaryService(db).sync_daily_summary(current_user.id, meal.local_date)
    except Exception:
        logger.exception("Failed to synchronize the daily summary after a shared meal")

    await db.commit()
    return await _load_meal(db, meal.id)


async def _settle_owner_meal(db: AsyncSession, share: MealShare) -> None:
    """Shrinks the owner's meal to their part, without counting it as a
    correction of the AI estimate."""
    split = json.loads(share.owner_split_json or "[]")
    if not split:
        return
    meal = await _load_meal(db, share.meal_id)
    if meal is None or meal.user_id != share.owner_user_id:
        return
    kept = _owner_items(meal, split)
    if not kept:
        return
    totals = _totals(kept, meal)
    previous = (meal.correction_delta, meal.correction_percent, meal.local_date)
    try:
        updated = await MealRepository(db).update(
            meal,
            {
                "items": kept,
                "total_protein_g": totals["total_protein_g"],
                "total_carbs_g": totals["total_carbs_g"],
                "total_fat_g": totals["total_fat_g"],
            },
        )
    except InvalidMealIngredients:
        logger.exception("Could not settle the owner's meal after a share")
        return
    updated.correction_delta, updated.correction_percent = previous[0], previous[1]
    await db.flush()
    try:
        await SummaryService(db).sync_daily_summary(share.owner_user_id, previous[2])
    except Exception:
        logger.exception("Failed to synchronize the owner's daily summary after a share")
    await InsightVersionService(db).record(
        share.owner_user_id,
        DomainEvent.MEAL_UPDATED,
        affected_date=previous[2],
    )
