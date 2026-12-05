import datetime as dt
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from app.core.client_time import client_today
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.models.meal import Meal, MealItem
from app.models.user import User
from app.repositories.food_memory import FoodMemoryRepository
from app.schemas.food_memory import FoodMemoryResponse, FoodProfileResponse, MealHabitResponse, UsualMealResponse
from app.schemas.meal import MealResponse
from app.services.meal_invariants import normalize_meal_ingredients
from app.services.summary import SummaryService
from app.services.usual_meal import find_usual_meal, food_profile

logger = logging.getLogger("app.api.food_memory")
router = APIRouter()

MealCategory = Literal["breakfast", "lunch", "dinner", "snack"]


@router.get("/recents", response_model=list[FoodMemoryResponse])
async def get_recent_foods(
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None, max_length=100),
    favorites_only: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[FoodMemoryResponse]:
    """Returns the user's most recently confirmed foods for one-tap repeat logging."""
    repo = FoodMemoryRepository(db)
    memories = await repo.get_recents(
        user_id=current_user.id,
        limit=limit,
        offset=offset,
        search=search,
        favorites_only=favorites_only,
    )
    names = {memory.display_name for memory in memories}
    image_by_name: dict[str, str] = {}
    if names:
        photos = await db.execute(
            select(Meal.meal_name, Meal.image_url)
            .where(
                Meal.user_id == current_user.id,
                Meal.meal_name.in_(names),
                Meal.image_url.is_not(None),
            )
            .order_by(Meal.created_at.desc())
        )
        for name, image_url in photos:
            if name and image_url:
                image_by_name.setdefault(name, image_url)
    return [
        FoodMemoryResponse.model_validate(memory).model_copy(
            update={"image_url": image_by_name.get(memory.display_name)}
        )
        for memory in memories
    ]


@router.get("/usual", response_model=UsualMealResponse | None)
async def get_usual_meal(
    category: MealCategory,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UsualMealResponse | None:
    """The meal usually had at this moment, for a one-tap repeat. Null when none."""
    usual = await find_usual_meal(db, current_user.id, category, client_today())
    if usual is None:
        return None
    return UsualMealResponse(
        memory=FoodMemoryResponse.model_validate(usual.memory),
        reason=usual.reason,
        days=usual.days,
    )


@router.get("/profile", response_model=FoodProfileResponse)
async def get_food_profile(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FoodProfileResponse:
    """Habits per moment of the day and how many foods are remembered."""
    profile = await food_profile(db, current_user.id, client_today())
    return FoodProfileResponse(
        remembered_foods=profile.remembered_foods,
        habits=[
            MealHabitResponse(
                category=habit.category,
                memory=FoodMemoryResponse.model_validate(habit.memory),
                days=habit.days,
            )
            for habit in profile.habits
        ],
    )


@router.get("/meal/{meal_id}/favorite", response_model=FoodMemoryResponse)
async def get_meal_favorite(
    meal_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meal = (
        await db.execute(select(Meal).where(Meal.id == meal_id).options(selectinload(Meal.items)))
    ).scalar_one_or_none()
    if meal is None or meal.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meal not found.")
    memory = await FoodMemoryRepository(db).get_for_meal(meal, current_user.id)
    if memory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Food memory entry not found.")
    return memory


@router.patch("/meal/{meal_id}/favorite", response_model=FoodMemoryResponse)
async def toggle_meal_favorite(
    meal_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meal = (
        await db.execute(select(Meal).where(Meal.id == meal_id).options(selectinload(Meal.items)))
    ).scalar_one_or_none()
    if meal is None or meal.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meal not found.")
    memory = await FoodMemoryRepository(db).get_for_meal(meal, current_user.id)
    if memory is None:
        calories = meal.confirmed_calories or meal.estimated_calories
        memory = await FoodMemoryRepository(db).upsert_from_meal(meal, calories)
    memory.is_favorite = not memory.is_favorite
    await db.flush()
    return memory


@router.patch("/{memory_id}/favorite", response_model=FoodMemoryResponse)
async def toggle_memory_favorite(
    memory_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    memory = await FoodMemoryRepository(db).get_by_id(memory_id, current_user.id)
    if memory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Food memory entry not found.")
    memory.is_favorite = not memory.is_favorite
    await db.flush()
    return memory


@router.post("/{memory_id}/log", response_model=MealResponse, status_code=status.HTTP_201_CREATED)
async def log_from_memory(
    memory_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    client_request_id: str | None = Query(default=None, max_length=64),
    meal_category: MealCategory | None = Query(default=None),
) -> Meal:
    """Instantly logs a meal from food memory — no AI call, uses learned calories."""
    # Idempotency (C13): a double-tap must not create two meals or bump use_count twice.
    if client_request_id:
        existing_stmt = (
            select(Meal)
            .where(Meal.user_id == current_user.id, Meal.client_request_id == client_request_id)
            .options(selectinload(Meal.items))
        )
        existing = (await db.execute(existing_stmt)).scalar_one_or_none()
        if existing is not None:
            return existing

    repo = FoodMemoryRepository(db)
    memory = await repo.get_by_id(memory_id, current_user.id)

    if not memory:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Food memory entry not found.",
        )

    now = dt.datetime.now(dt.UTC)

    normalized_items, derived_total = normalize_meal_ingredients(
        memory.items_snapshot or [],
        meal_name=memory.display_name,
        target_calories=memory.learned_calories,
    )

    meal = Meal(
        user_id=current_user.id,
        source_type="text",
        original_input=memory.display_name,
        meal_name=memory.display_name,
        estimated_calories=derived_total,
        confirmed_calories=derived_total,
        total_protein_g=memory.protein_g,
        total_carbs_g=memory.carbs_g,
        total_fat_g=memory.fat_g,
        ai_confidence="high",
        confidence_score=0.9,
        needs_clarification=False,
        confirmed_at=now,
        client_request_id=client_request_id,
        **({"meal_category": meal_category} if meal_category else {}),
    )
    db.add(meal)
    await db.flush()

    for item_data in normalized_items:
        meal_item = MealItem(
            meal_id=meal.id,
            name=item_data["name"],
            quantity_estimate=item_data.get("quantity_estimate"),
            weight_grams=item_data["weight_grams"],
            calories_per_100g=item_data["calories_per_100g"],
            protein_g=item_data.get("protein_g"),
            carbs_g=item_data.get("carbs_g"),
            fat_g=item_data.get("fat_g"),
        )
        db.add(meal_item)

    await db.flush()

    from app.proactive_insights.analytics import InsightAnalytics

    await InsightAnalytics(db).record(
        user_id=current_user.id,
        event_name="meal_save_confirmed",
        source="backend",
        event_id=f"meal:{meal.id}:confirmed",
    )

    # Update memory use_count and last_used_at
    memory.use_count += 1
    memory.last_used_at = now
    await db.flush()

    # Sync daily summary
    try:
        summary_service = SummaryService(db)
        await summary_service.sync_daily_summary(current_user.id, meal.local_date)
    except Exception as e:
        logger.error(f"Failed to sync daily summary on memory log: {e}")

    stmt = select(Meal).where(Meal.id == meal.id).options(selectinload(Meal.items))
    result = await db.execute(stmt)
    return result.scalar_one()
