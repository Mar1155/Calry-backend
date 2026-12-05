"""The meal a user usually has at this moment of the day ("Come ieri").

Read only from confirmed meals and the user's food memory: no AI call, so
logging it never touches the AI quota.
"""

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text_normalization import canonicalize_food_name
from app.models.food_memory import UserFoodMemory
from app.models.meal import Meal
from app.repositories.food_memory import FoodMemoryRepository

LOOKBACK_DAYS = 21
# Seen on at least this many separate days in the lookback: a habit.
USUAL_MIN_DAYS = 3

Reason = Literal["usual", "yesterday"]


@dataclass(frozen=True)
class UsualMeal:
    memory: UserFoodMemory
    reason: Reason
    days: int


def _key(meal: Meal) -> str:
    text = meal.meal_name or meal.original_input or ""
    return canonicalize_food_name(text) or text.lower().strip()


async def find_usual_meal(db: AsyncSession, user_id: int, category: str, today: dt.date) -> UsualMeal | None:
    """The habit for `category`, else what was had yesterday, else None.

    Nothing is suggested once a meal of that category is already logged today.
    """
    start = today - dt.timedelta(days=LOOKBACK_DAYS)
    meals = (
        await db.scalars(
            select(Meal)
            .where(
                Meal.user_id == user_id,
                Meal.meal_category == category,
                Meal.confirmed_at.is_not(None),
                Meal.local_date >= start,
                Meal.local_date <= today,
            )
            .order_by(Meal.local_date.desc(), Meal.created_at.desc())
        )
    ).all()
    if any(meal.local_date == today for meal in meals):
        return None

    days_by_key: dict[str, set[dt.date]] = defaultdict(set)
    latest_by_key: dict[str, Meal] = {}
    for meal in meals:
        key = _key(meal)
        if not key:
            continue
        days_by_key[key].add(meal.local_date)
        latest_by_key.setdefault(key, meal)

    yesterday = today - dt.timedelta(days=1)
    # Most days first; ties go to the most recent.
    ranked = sorted(
        days_by_key,
        key=lambda k: (len(days_by_key[k]), latest_by_key[k].local_date, latest_by_key[k].created_at),
        reverse=True,
    )
    repo = FoodMemoryRepository(db)
    for key in ranked:
        days = len(days_by_key[key])
        if days >= USUAL_MIN_DAYS:
            reason: Reason = "usual"
        elif yesterday in days_by_key[key]:
            reason = "yesterday"
        else:
            continue
        memory = await repo.get_for_meal(latest_by_key[key], user_id)
        if memory is not None and memory.learned_calories > 0:
            return UsualMeal(memory=memory, reason=reason, days=days)
    return None


CATEGORY_ORDER = ("breakfast", "lunch", "dinner", "snack")


@dataclass(frozen=True)
class MealHabit:
    category: str
    memory: UserFoodMemory
    days: int


@dataclass(frozen=True)
class FoodProfile:
    remembered_foods: int
    habits: list[MealHabit]


async def food_profile(db: AsyncSession, user_id: int, today: dt.date) -> FoodProfile:
    """What CueBite has learned from logging alone ("CueBite ti conosce").

    One habit per moment of the day (seen on at least USUAL_MIN_DAYS days in
    the lookback) and how many foods it can log again without AI.
    """
    remembered = (
        await db.scalar(
            select(func.count())
            .select_from(UserFoodMemory)
            .where(UserFoodMemory.user_id == user_id, UserFoodMemory.learned_calories > 0)
        )
    ) or 0
    start = today - dt.timedelta(days=LOOKBACK_DAYS)
    meals = (
        await db.scalars(
            select(Meal)
            .where(
                Meal.user_id == user_id,
                Meal.confirmed_at.is_not(None),
                Meal.local_date >= start,
                Meal.local_date <= today,
            )
            .order_by(Meal.local_date.desc(), Meal.created_at.desc())
        )
    ).all()

    days_by_key: dict[tuple[str, str], set[dt.date]] = defaultdict(set)
    latest_by_key: dict[tuple[str, str], Meal] = {}
    for meal in meals:
        name_key = _key(meal)
        if not name_key or meal.meal_category not in CATEGORY_ORDER:
            continue
        key = (meal.meal_category, name_key)
        days_by_key[key].add(meal.local_date)
        latest_by_key.setdefault(key, meal)

    repo = FoodMemoryRepository(db)
    habits: list[MealHabit] = []
    for category in CATEGORY_ORDER:
        candidates = sorted(
            (k for k in days_by_key if k[0] == category and len(days_by_key[k]) >= USUAL_MIN_DAYS),
            key=lambda k: (len(days_by_key[k]), latest_by_key[k].local_date),
            reverse=True,
        )
        for key in candidates:
            memory = await repo.get_for_meal(latest_by_key[key], user_id)
            if memory is not None and memory.learned_calories > 0:
                habits.append(MealHabit(category=category, memory=memory, days=len(days_by_key[key])))
                break
    return FoodProfile(remembered_foods=int(remembered), habits=habits)
