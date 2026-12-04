"""The meal a user usually has at this moment of the day ("Come ieri").

Read only from confirmed meals and the user's food memory: no AI call, so
logging it never touches the AI quota.
"""

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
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
