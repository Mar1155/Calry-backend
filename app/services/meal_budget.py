"""How much of today's remaining energy belongs to the meal being planned.

"What should I eat?" used to hand the AI the whole day's remainder, which is
right only for the last meal. At breakfast or lunch the user still has lunch,
an afternoon snack and dinner ahead, so a suggestion sized to "everything left"
leaves nothing for them.

The budget for the target meal is its share of what is left, weighed against
the meals still to come today:

    budget = remaining × share(target) / (share(target) + Σ share(upcoming))

Meals already logged, and meals whose time has passed without a log, are not
reserved: their energy simply rolls forward to the meals still ahead. Dinner,
the last meal, gets everything left; an evening snack after dinner is capped so
it stays a snack.
"""

import datetime as dt
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

MealSlot = Literal["breakfast", "lunch", "snack", "dinner"]

SLOT_ORDER: tuple[MealSlot, ...] = ("breakfast", "lunch", "snack", "dinner")

# Typical split of a day's energy across its meals.
SLOT_SHARES: dict[str, float] = {
    "breakfast": 0.25,
    "lunch": 0.35,
    "snack": 0.10,
    "dinner": 0.30,
}

# A snack never grows past this share of the daily goal, even when it is the
# last thing left to eat today.
SNACK_MAX_GOAL_SHARE = 0.20
MIN_MEAL_BUDGET = 100
BUDGET_STEP = 10


@dataclass(frozen=True)
class MealBudget:
    meal_type: MealSlot
    calories: int
    remaining_calories: int
    upcoming_meals: list[MealSlot] = field(default_factory=list)

    @property
    def reserved_calories(self) -> int:
        return max(self.remaining_calories - self.calories, 0)

    @property
    def fraction(self) -> float:
        """The part of today's remainder this meal takes (0–1)."""
        if self.remaining_calories <= 0:
            return 0.0
        return min(self.calories / self.remaining_calories, 1.0)


def slot_for_time(now: dt.datetime | dt.time) -> MealSlot:
    """The meal a user most likely means at this local time (matches the app)."""
    hour = now.hour
    if hour < 11:
        return "breakfast"
    if hour < 15:
        return "lunch"
    if hour < 18:
        return "snack"
    return "dinner"


def resolve_target_slot(
    requested: str | None,
    now: dt.datetime | dt.time,
    logged_categories: Iterable[str],
) -> MealSlot:
    """The requested meal, or the next main meal not yet logged at this time."""
    if requested in SLOT_SHARES:
        return requested  # type: ignore[return-value]
    logged = set(logged_categories)
    slot = slot_for_time(now)
    index = SLOT_ORDER.index(slot)
    # A main meal already logged moves the suggestion on to what comes next.
    while slot in logged and slot != "snack" and index < len(SLOT_ORDER) - 1:
        index += 1
        slot = SLOT_ORDER[index]
    return slot


def upcoming_slots(target: MealSlot, logged_categories: Iterable[str]) -> list[MealSlot]:
    """Meals still ahead today after ``target`` that energy should be kept for."""
    logged = set(logged_categories)
    upcoming: list[MealSlot] = []
    for slot in SLOT_ORDER[SLOT_ORDER.index(target) + 1 :]:
        # Snacks repeat through the day: a morning snack does not cover the
        # afternoon one, so it is always kept for before dinner.
        if slot == "snack" or slot not in logged:
            upcoming.append(slot)
    if "dinner" in logged and "snack" in upcoming:
        # Dinner is done: do not hold energy back for an after-dinner snack.
        upcoming.remove("snack")
    return upcoming


def plan_meal_budget(
    *,
    target: MealSlot,
    remaining_calories: int,
    daily_goal: int,
    logged_categories: Iterable[str],
) -> MealBudget:
    remaining = max(remaining_calories, 0)
    logged = list(logged_categories)
    upcoming = upcoming_slots(target, logged)

    weight = SLOT_SHARES[target]
    raw = remaining * weight / (weight + sum(SLOT_SHARES[slot] for slot in upcoming))

    if target == "snack":
        raw = min(raw, max(daily_goal, 0) * SNACK_MAX_GOAL_SHARE)

    # Half-up, like Dart's round() in the app's copy (Python's round() is half-even).
    budget = int(math.floor(raw / BUDGET_STEP + 0.5) * BUDGET_STEP)
    budget = max(budget, MIN_MEAL_BUDGET)
    budget = min(budget, remaining)
    return MealBudget(
        meal_type=target,
        calories=budget,
        remaining_calories=remaining,
        upcoming_meals=upcoming,
    )


def meal_macro_targets(
    budget: MealBudget,
    *,
    consumed: tuple[float, float, float],
    targets: tuple[float | None, float | None, float | None],
) -> tuple[float | None, float | None, float | None]:
    """Protein/carbs/fat grams for this meal: its fraction of what is still open."""
    result: list[float | None] = []
    for eaten, target in zip(consumed, targets, strict=True):
        if target is None:
            result.append(None)
            continue
        result.append(round(max(target - eaten, 0.0) * budget.fraction, 1))
    return result[0], result[1], result[2]
