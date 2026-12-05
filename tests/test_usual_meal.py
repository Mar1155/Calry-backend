import datetime as dt
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.meal import Meal
from app.models.user import User
from app.repositories.food_memory import FoodMemoryRepository
from app.services.usual_meal import find_usual_meal

TODAY = dt.date(2026, 12, 10)


async def _user(db) -> User:
    token = uuid4().hex
    user = User(firebase_uid=f"usual-{token}", email=f"usual-{token}@example.com", daily_calorie_goal=2000)
    db.add(user)
    await db.flush()
    return user


async def _meal(db, user: User, name: str, days_ago: int, category: str = "breakfast", calories: int = 320) -> Meal:
    day = TODAY - dt.timedelta(days=days_ago)
    at = dt.datetime.combine(day, dt.time(8), tzinfo=dt.UTC)
    meal = Meal(
        user_id=user.id,
        source_type="text",
        original_input=name,
        meal_name=name,
        meal_category=category,
        estimated_calories=calories,
        confirmed_calories=calories,
        confirmed_at=at,
        created_at=at,
        local_date=day,
        items=[],
    )
    db.add(meal)
    await db.flush()
    await FoodMemoryRepository(db).upsert_from_meal(meal, calories)
    await db.flush()
    return meal


@pytest.mark.asyncio
async def test_a_habit_wins_over_yesterday(db_session):
    user = await _user(db_session)
    for days_ago in (2, 4, 6):
        await _meal(db_session, user, "Yogurt greco e muesli", days_ago)
    await _meal(db_session, user, "Cornetto e cappuccino", 1)

    usual = await find_usual_meal(db_session, user.id, "breakfast", TODAY)
    assert usual is not None
    assert usual.reason == "usual" and usual.days == 3
    assert usual.memory.display_name.lower().startswith("yogurt")


@pytest.mark.asyncio
async def test_yesterday_without_a_habit(db_session):
    user = await _user(db_session)
    await _meal(db_session, user, "Cornetto e cappuccino", 1)
    await _meal(db_session, user, "Pane e marmellata", 5)

    usual = await find_usual_meal(db_session, user.id, "breakfast", TODAY)
    assert usual is not None and usual.reason == "yesterday"
    assert "cornetto" in usual.memory.display_name.lower()


@pytest.mark.asyncio
async def test_nothing_once_the_moment_is_logged_or_without_pattern(db_session):
    user = await _user(db_session)
    await _meal(db_session, user, "Pane e marmellata", 5)
    assert await find_usual_meal(db_session, user.id, "breakfast", TODAY) is None
    assert await find_usual_meal(db_session, user.id, "dinner", TODAY) is None

    await _meal(db_session, user, "Cornetto e cappuccino", 1)
    await _meal(db_session, user, "Caffè", 0)
    assert await find_usual_meal(db_session, user.id, "breakfast", TODAY) is None


@pytest.mark.asyncio
async def test_old_meals_do_not_count(db_session):
    user = await _user(db_session)
    for days_ago in (25, 26, 27):
        await _meal(db_session, user, "Porridge", days_ago)
    assert await find_usual_meal(db_session, user.id, "breakfast", TODAY) is None


@pytest.mark.asyncio
async def test_usual_endpoint_and_logging_it_keeps_the_category(client, db_session):
    headers = {"Authorization": "Bearer mock_token_usual_meal"}
    user_id = (await client.get("/api/v1/users/me", headers=headers)).json()["id"]
    user = await db_session.get(User, user_id)
    today = dt.datetime.now(dt.UTC).date()
    for days_ago in (1, 2, 3):
        day = today - dt.timedelta(days=days_ago)
        at = dt.datetime.combine(day, dt.time(8), tzinfo=dt.UTC)
        meal = Meal(
            user_id=user.id,
            source_type="text",
            original_input="Toast avocado",
            meal_name="Toast avocado",
            meal_category="breakfast",
            estimated_calories=410,
            confirmed_calories=410,
            confirmed_at=at,
            created_at=at,
            local_date=day,
            items=[],
        )
        db_session.add(meal)
        await db_session.flush()
        await FoodMemoryRepository(db_session).upsert_from_meal(meal, 410)
    await db_session.commit()

    response = await client.get(
        "/api/v1/food-memory/usual?category=breakfast", headers={**headers, "X-Timezone": "UTC"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["reason"] == "usual" and body["memory"]["learned_calories"] > 0

    assert (await client.get("/api/v1/food-memory/usual?category=dinner", headers=headers)).json() is None
    assert (await client.get("/api/v1/food-memory/usual?category=brunch", headers=headers)).status_code == 422

    logged = await client.post(
        f"/api/v1/food-memory/{body['memory']['id']}/log?meal_category=breakfast", headers=headers
    )
    assert logged.status_code == 201
    saved = await db_session.scalar(select(Meal).where(Meal.id == logged.json()["id"]))
    assert saved.meal_category == "breakfast"


@pytest.mark.asyncio
async def test_food_profile_lists_one_habit_per_moment(db_session):
    from app.services.usual_meal import food_profile

    user = await _user(db_session)
    for days_ago in (1, 3, 5, 7):
        await _meal(db_session, user, "Yogurt greco e muesli", days_ago)
    for days_ago in (2, 4, 6):
        await _meal(db_session, user, "Pasta al pomodoro", days_ago, category="lunch", calories=550)
    # Twice is not yet a habit.
    for days_ago in (2, 4):
        await _meal(db_session, user, "Salmone e verdure", days_ago, category="dinner", calories=600)

    profile = await food_profile(db_session, user.id, TODAY)
    assert profile.remembered_foods == 3
    assert [(h.category, h.days) for h in profile.habits] == [("breakfast", 4), ("lunch", 3)]
    assert profile.habits[1].memory.learned_calories == 550


@pytest.mark.asyncio
async def test_food_profile_is_empty_for_a_new_account(db_session):
    from app.services.usual_meal import food_profile

    user = await _user(db_session)
    profile = await food_profile(db_session, user.id, TODAY)
    assert profile.remembered_foods == 0 and profile.habits == []
