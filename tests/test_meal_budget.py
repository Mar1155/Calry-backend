import datetime as dt

from app.services.meal_budget import (
    meal_macro_targets,
    plan_meal_budget,
    resolve_target_slot,
    upcoming_slots,
)


def test_breakfast_keeps_room_for_the_whole_day() -> None:
    budget = plan_meal_budget(target="breakfast", remaining_calories=2000, daily_goal=2000, logged_categories=[])
    assert budget.calories == 500
    assert budget.upcoming_meals == ["lunch", "snack", "dinner"]
    assert budget.reserved_calories == 1500


def test_lunch_after_breakfast_reserves_snack_and_dinner() -> None:
    budget = plan_meal_budget(target="lunch", remaining_calories=1500, daily_goal=2000, logged_categories=["breakfast"])
    # 1500 x 0.35 / 0.75
    assert budget.calories == 700
    assert budget.upcoming_meals == ["snack", "dinner"]


def test_skipped_breakfast_rolls_forward_into_lunch() -> None:
    skipped = plan_meal_budget(target="lunch", remaining_calories=2000, daily_goal=2000, logged_categories=[])
    after = plan_meal_budget(target="lunch", remaining_calories=1500, daily_goal=2000, logged_categories=["breakfast"])
    assert skipped.calories > after.calories


def test_afternoon_snack_keeps_most_for_dinner() -> None:
    budget = plan_meal_budget(
        target="snack", remaining_calories=900, daily_goal=2000, logged_categories=["breakfast", "lunch"]
    )
    # 900 x 0.10 / 0.40 = 225, rounded half-up
    assert budget.calories == 230
    assert budget.upcoming_meals == ["dinner"]


def test_dinner_gets_everything_left() -> None:
    budget = plan_meal_budget(
        target="dinner", remaining_calories=780, daily_goal=2000, logged_categories=["breakfast", "lunch", "snack"]
    )
    assert budget.calories == 780
    assert budget.upcoming_meals == []
    assert budget.reserved_calories == 0


def test_snack_after_dinner_is_capped_to_a_snack() -> None:
    budget = plan_meal_budget(
        target="snack", remaining_calories=900, daily_goal=2000, logged_categories=["lunch", "dinner"]
    )
    assert budget.upcoming_meals == []
    assert budget.calories == 400


def test_budget_never_exceeds_remaining_and_has_a_floor() -> None:
    tiny = plan_meal_budget(target="lunch", remaining_calories=220, daily_goal=2000, logged_categories=[])
    assert tiny.calories == 100
    empty = plan_meal_budget(target="lunch", remaining_calories=-50, daily_goal=2000, logged_categories=[])
    assert empty.calories == 0


def test_morning_snack_does_not_cover_the_afternoon_one() -> None:
    assert upcoming_slots("lunch", ["breakfast", "snack"]) == ["snack", "dinner"]


def test_target_slot_follows_clock_and_skips_logged_main_meals() -> None:
    assert resolve_target_slot("dinner", dt.time(8, 0), []) == "dinner"
    assert resolve_target_slot(None, dt.time(8, 0), []) == "breakfast"
    assert resolve_target_slot(None, dt.time(10, 30), ["breakfast"]) == "lunch"
    assert resolve_target_slot(None, dt.time(13, 0), ["lunch"]) == "snack"
    assert resolve_target_slot(None, dt.time(20, 0), ["dinner"]) == "dinner"


def test_meal_macros_are_the_meal_share_of_what_is_open() -> None:
    budget = plan_meal_budget(target="lunch", remaining_calories=1500, daily_goal=2000, logged_categories=["breakfast"])
    protein, carbs, fat = meal_macro_targets(budget, consumed=(30.0, 60.0, 20.0), targets=(130.0, None, 65.0))
    assert protein == round(100 * 700 / 1500, 1)
    assert carbs is None
    assert fat == round(45 * 700 / 1500, 1)
