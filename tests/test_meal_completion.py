import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.schemas.meal_completion import MealCompletionResult, MealSuggestionItem
from app.api.v1.routes.meal_completion import _macro_targets
from app.models.meal import Meal, MealItem
from app.models.user import User


def test_macro_targets_fall_back_to_dashboard_defaults() -> None:
    user = User(
        firebase_uid="macro-target-test",
        email="macro-target-test@example.com",
        daily_calorie_goal=2000,
        goal_type="maintain",
    )

    assert _macro_targets(user) == (100, 250, 67)


@pytest.fixture
def mock_completion_result():
    return MealCompletionResult(
        suggestions=[
            MealSuggestionItem(
                meal_name="Insalata di Salmone e Avocado",
                description="Un'insalata fresca e nutriente ricca di grassi buoni e proteine.",
                estimated_calories=450,
                protein_g=30.0,
                carbs_g=10.0,
                fat_g=32.0,
                ingredients=["150g salmone grigliato", "1/2 avocado", "Lattuga e pomodorini"],
                preparation_hint="Griglia il salmone e uniscilo all'avocado tagliato a cubetti su un letto di insalata.",
                reasoning="Ottima per completare l'apporto proteico e di grassi sani senza eccedere nei carboidrati.",
                meal_type="dinner",
                difficulty="easy",
                prep_time_minutes=15,
            ),
            MealSuggestionItem(
                meal_name="Yogurt Greco con Noci e Miele",
                description="Uno snack cremoso e bilanciato.",
                estimated_calories=250,
                protein_g=15.0,
                carbs_g=20.0,
                fat_g=12.0,
                ingredients=["150g yogurt greco 0%", "20g noci", "1 cucchiaino di miele"],
                preparation_hint="Unisci tutti gli ingredienti in una ciotola e mescola.",
                reasoning="Fornisce proteine a lento rilascio e una moderata quantità di carboidrati e grassi sani.",
                meal_type="snack",
                difficulty="easy",
                prep_time_minutes=5,
            ),
        ],
        daily_context_summary="Hai consumato 1200/2000 kcal, ti mancano 800 kcal.",
        macro_balance_note="Sei un po' basso in proteine oggi, questi suggerimenti compensano.",
        model_name="gemini-2.5-flash",
        prompt_version="meal_completion_v1",
        latency_ms=150,
    )


@pytest.mark.asyncio
async def test_meal_completion_success(client: AsyncClient, db_session: AsyncSession, mock_completion_result) -> None:
    """Tests POST /api/v1/meals/complete-day when remaining calories are > 200."""
    headers = {"Authorization": "Bearer mock_token_completion_test"}

    # 1. Register user
    profile_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile_res.json()["id"]
    user = await db_session.get(User, user_id)
    assert user is not None
    user.daily_protein_goal = 130
    user.daily_carbs_goal = 220
    user.daily_fat_goal = 65
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_test_uid",
        },
    )

    # 2. Add today's meal consuming 1200 calories
    today = dt.datetime.now(dt.UTC).date()
    meal = Meal(
        user_id=user_id,
        source_type="text",
        original_input="Big Lunch",
        meal_name="Lunch",
        estimated_calories=1200,
        total_protein_g=40.0,
        total_carbs_g=150.0,
        total_fat_g=45.0,
        created_at=dt.datetime.combine(today, dt.time(12, 0)).replace(tzinfo=dt.UTC),
    )
    db_session.add(meal)
    await db_session.commit()

    # 3. Patch the AI call; it is evening, so with no meal type the request is for dinner.
    mock_completion_result.suggestions[1].meal_type = "dinner"
    with (
        patch(
            "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
            new_callable=AsyncMock,
        ) as mock_complete,
        patch(
            "app.api.v1.routes.meal_completion.client_now",
            return_value=dt.datetime.combine(today, dt.time(19, 30), tzinfo=dt.UTC),
        ),
    ):
        mock_complete.return_value = mock_completion_result

        # 4. Trigger the route
        response = await client.post("/api/v1/meals/complete-day", headers=headers)
        assert response.status_code == 200

        data = response.json()
        assert len(data["suggestions"]) == 2
        assert data["suggestions"][0]["meal_name"] == "Insalata di Salmone e Avocado"
        assert data["suggestions"][0]["estimated_calories"] == 450
        assert data["remaining_calories"] == 800  # 2000 - 1200 = 800
        assert data["consumed_calories"] == 1200
        assert data["daily_goal"] == 2000
        completion_req = mock_complete.await_args.kwargs["completion_req"]
        assert completion_req.target_protein_g == 130
        assert completion_req.target_carbs_g == 220
        assert completion_req.target_fat_g == 65
        # Dinner is the last meal: its budget is everything left today.
        assert completion_req.requested_meal_type == "dinner"
        assert completion_req.meal_calorie_budget == 800
        assert completion_req.upcoming_meals == []
        assert data["meal_type"] == "dinner"
        assert data["meal_calorie_budget"] == 800
        assert data["reserved_for_later_calories"] == 0


@pytest.mark.asyncio
async def test_meal_completion_passes_and_enforces_user_constraints(
    client: AsyncClient, db_session: AsyncSession, mock_completion_result
) -> None:
    headers = {"Authorization": "Bearer mock_token_completion_constraints"}
    await client.get("/api/v1/users/me", headers=headers)
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_constraints",
        },
    )
    mock_completion_result.suggestions[0].dietary_tags = ["vegetarian"]
    mock_completion_result.suggestions[0].meal_type = "dinner"
    mock_completion_result.suggestions[0].prep_time_minutes = 15
    mock_completion_result.suggestions[1].dietary_tags = []
    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=mock_completion_result,
    ) as complete:
        response = await client.post(
            "/api/v1/meals/complete-day",
            headers=headers,
            json={
                "meal_type": "dinner",
                "max_prep_minutes": 20,
                "dietary_preference": "vegetarian",
                "available_ingredients": ["tomatoes", "beans"],
            },
        )
    assert response.status_code == 200
    assert [item["meal_type"] for item in response.json()["suggestions"]] == ["dinner"]
    request = complete.await_args.kwargs["completion_req"]
    assert request.requested_meal_type == "dinner"
    assert request.max_prep_minutes == 20
    assert request.dietary_preference == "vegetarian"
    assert request.available_ingredients == ["tomatoes", "beans"]


@pytest.mark.asyncio
async def test_meal_review_uses_only_owned_confirmed_category_entries(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = {
        "Authorization": "Bearer mock_token_meal_review",
        "Accept-Language": "it",
    }
    profile = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile.json()["id"]
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "meal_review",
        },
    )
    meal = Meal(
        user_id=user_id,
        source_type="text",
        original_input="pasta e pollo",
        meal_name="Pasta e pollo",
        meal_category="lunch",
        estimated_calories=620,
        confirmed_calories=620,
        total_protein_g=42,
        total_carbs_g=70,
        total_fat_g=18,
        created_at=dt.datetime.now(dt.UTC),
    )
    meal.items = [
        MealItem(name="Pasta", weight_grams=250, calories_per_100g=160),
        MealItem(name="Pollo", weight_grams=150, calories_per_100g=147),
    ]
    db_session.add(meal)
    await db_session.commit()

    response = await client.get("/api/v1/meals/review/lunch", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["category"] == "lunch"
    assert body["meal_ids"] == [meal.id]
    assert body["total_calories"] == 620
    assert "pranzo" in body["headline"]
    assert body["fingerprint"]
    assert len(body["evidence"]) >= 4

    empty = await client.get("/api/v1/meals/review/dinner", headers=headers)
    assert empty.status_code == 404


@pytest.mark.asyncio
async def test_day_review_aggregates_todays_confirmed_meals(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = {
        "Authorization": "Bearer mock_token_day_review",
        "Accept-Language": "it",
    }
    profile = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile.json()["id"]
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "day_review",
        },
    )

    missing = await client.get("/api/v1/meals/review/day", headers=headers)
    assert missing.status_code == 404

    meal = Meal(
        user_id=user_id,
        source_type="text",
        original_input="pasta e pollo",
        meal_name="Pasta e pollo",
        meal_category="lunch",
        estimated_calories=620,
        confirmed_calories=620,
        total_protein_g=42,
        total_carbs_g=70,
        total_fat_g=18,
        created_at=dt.datetime.now(dt.UTC),
    )
    db_session.add(meal)
    await db_session.commit()

    response = await client.get("/api/v1/meals/review/day", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["meal_count"] == 1
    assert body["consumed_calories"] == 620
    assert body["headline"]
    assert body["standout"]
    assert body["balance_note"]
    assert body["fingerprint"]
    assert body["is_locked"] is False
    assert body["meals"][0]["name"] == "Pasta e pollo"


@pytest.mark.asyncio
async def test_meal_completion_guardrail(client: AsyncClient, db_session: AsyncSession) -> None:
    """Tests POST /api/v1/meals/complete-day when remaining calories are < 200 (guardrail)."""
    headers = {
        "Authorization": "Bearer mock_token_completion_guardrail_test",
        "Accept-Language": "it",
    }

    # 1. Register user
    profile_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile_res.json()["id"]
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_guardrail_test_uid",
        },
    )

    # 2. Add today's meal consuming 1850 calories
    today = dt.datetime.now(dt.UTC).date()
    meal = Meal(
        user_id=user_id,
        source_type="text",
        original_input="Huge Feast",
        meal_name="Feast",
        estimated_calories=1850,
        total_protein_g=80.0,
        total_carbs_g=220.0,
        total_fat_g=70.0,
        created_at=dt.datetime.combine(today, dt.time(12, 0)).replace(tzinfo=dt.UTC),
    )
    db_session.add(meal)
    await db_session.commit()

    # 3. Patch the AI service to verify it is NOT called
    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion", new_callable=AsyncMock
    ) as mock_complete:
        # 4. Trigger the route
        response = await client.post("/api/v1/meals/complete-day", headers=headers)
        assert response.status_code == 200

        # AI should not have been called
        mock_complete.assert_not_called()

        data = response.json()
        assert len(data["suggestions"]) == 0
        assert "Hai registrato" in data["daily_context_summary"]
        assert data["remaining_calories"] == 150  # 2000 - 1850 = 150


@pytest.mark.asyncio
async def test_meal_completion_clamps_negative_remaining_calories(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = {
        "Authorization": "Bearer mock_token_completion_over_reference_test",
        "Accept-Language": "it",
    }
    profile_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile_res.json()["id"]
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_over_reference_uid",
        },
    )
    db_session.add(
        Meal(
            user_id=user_id,
            source_type="text",
            original_input="Dinner",
            meal_name="Dinner",
            estimated_calories=2150,
            created_at=dt.datetime.combine(dt.datetime.now(dt.UTC).date(), dt.time(20, 0)).replace(tzinfo=dt.UTC),
        )
    )
    await db_session.commit()

    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
    ) as mock_complete:
        response = await client.post("/api/v1/meals/complete-day", headers=headers)

    assert response.status_code == 200
    assert response.json()["remaining_calories"] == 0
    assert "0 kcal" in response.json()["daily_context_summary"]
    mock_complete.assert_not_called()


@pytest.mark.asyncio
async def test_meal_completion_rejects_unusable_ai_output(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = {"Authorization": "Bearer mock_token_completion_invalid_ai_test"}
    await client.get("/api/v1/users/me", headers=headers)
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_invalid_ai_uid",
        },
    )
    invalid_result = MealCompletionResult(
        suggestions=[],
        daily_context_summary="",
        macro_balance_note="",
        model_name="test-model",
        prompt_version="meal_completion_v2",
    )

    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=invalid_result,
    ):
        response = await client.post("/api/v1/meals/complete-day", headers=headers)

    assert response.status_code == 502


@pytest.mark.asyncio
async def test_meal_completion_accepts_breakfast(
    client: AsyncClient, db_session: AsyncSession, mock_completion_result
) -> None:
    headers = {"Authorization": "Bearer mock_token_completion_breakfast"}
    await client.get("/api/v1/users/me", headers=headers)
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_breakfast",
        },
    )
    for suggestion in mock_completion_result.suggestions:
        suggestion.meal_type = "breakfast"
    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=mock_completion_result,
    ) as complete:
        response = await client.post(
            "/api/v1/meals/complete-day",
            headers=headers,
            json={"meal_type": "breakfast"},
        )
    assert response.status_code == 200
    assert {item["meal_type"] for item in response.json()["suggestions"]} == {"breakfast"}
    assert complete.await_args.kwargs["completion_req"].requested_meal_type == "breakfast"


@pytest.mark.asyncio
async def test_complete_day_gives_free_user_one_taste_and_guardrail_does_not_burn_it(
    client: AsyncClient, db_session: AsyncSession, mock_completion_result
) -> None:
    headers = {"Authorization": "Bearer mock_token_completion_free_taste", "Accept-Language": "it"}
    profile_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile_res.json()["id"]

    # Guardrail (< 200 remaining kcal) must NOT burn the free taste.
    today = dt.datetime.now(dt.UTC).date()
    feast = Meal(
        user_id=user_id,
        source_type="text",
        original_input="Huge Feast",
        meal_name="Feast",
        estimated_calories=1850,
        created_at=dt.datetime.combine(today, dt.time(12, 0)).replace(tzinfo=dt.UTC),
    )
    db_session.add(feast)
    await db_session.commit()

    guardrail_res = await client.post("/api/v1/meals/complete-day", headers=headers)
    assert guardrail_res.status_code == 200
    assert guardrail_res.json()["suggestions"] == []

    quota_after_guardrail = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    assert quota_after_guardrail["free_complete_day_available"] is True

    # Reset consumed calories so AI completion actually runs once for free.
    await db_session.delete(feast)
    await db_session.commit()

    mock_completion_result.suggestions[1].meal_type = "dinner"
    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=mock_completion_result,
    ):
        first_res = await client.post("/api/v1/meals/complete-day", headers=headers, json={"meal_type": "dinner"})
    assert first_res.status_code == 200
    assert len(first_res.json()["suggestions"]) == 2

    second_res = await client.post("/api/v1/meals/complete-day", headers=headers)
    assert second_res.status_code == 403
    assert second_res.json()["detail"]["code"] == "FEATURE_LOCKED_PRO"
    assert second_res.json()["detail"]["feature"] == "complete_day"


@pytest.mark.asyncio
async def test_day_review_returns_locked_teaser_for_free_user_without_calling_ai(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = {"Authorization": "Bearer mock_token_day_review_free", "Accept-Language": "it"}
    profile = await client.get("/api/v1/users/me", headers=headers)
    user_id = profile.json()["id"]

    meal = Meal(
        user_id=user_id,
        source_type="text",
        original_input="pasta e pollo",
        meal_name="Pasta e pollo",
        meal_category="lunch",
        estimated_calories=620,
        confirmed_calories=620,
        total_protein_g=42,
        total_carbs_g=70,
        total_fat_g=18,
        created_at=dt.datetime.now(dt.UTC),
    )
    db_session.add(meal)
    await db_session.commit()

    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.review_day",
        new_callable=AsyncMock,
    ) as mock_review:
        response = await client.get("/api/v1/meals/review/day", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["is_locked"] is True
    assert body["meal_count"] == 1
    assert body["consumed_calories"] == 620
    assert body["headline"]
    assert body["standout"]
    mock_review.assert_not_called()


@pytest.mark.asyncio
async def test_meal_completion_lunch_keeps_room_for_snack_and_dinner(
    client: AsyncClient, db_session: AsyncSession, mock_completion_result
) -> None:
    """At lunch the suggestion is sized to lunch, not to the whole day's remainder."""
    headers = {"Authorization": "Bearer mock_token_completion_lunch_budget"}
    await client.get("/api/v1/users/me", headers=headers)
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_lunch_budget",
        },
    )
    # 2000 kcal left (nothing logged). Lunch with snack + dinner ahead:
    # 2000 x 0.35 / (0.35 + 0.10 + 0.30) = 933 -> 930 kcal.
    lunch_fit = mock_completion_result.suggestions[0]
    lunch_fit.meal_type = "lunch"
    lunch_fit.estimated_calories = 850
    whole_day = mock_completion_result.suggestions[1]
    whole_day.meal_type = "lunch"
    whole_day.estimated_calories = 1800
    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=mock_completion_result,
    ) as complete:
        response = await client.post("/api/v1/meals/complete-day", headers=headers, json={"meal_type": "lunch"})

    assert response.status_code == 200
    data = response.json()
    assert [item["estimated_calories"] for item in data["suggestions"]] == [850]
    assert data["remaining_calories"] == 2000
    assert data["meal_calorie_budget"] == 930
    assert data["reserved_for_later_calories"] == 1070
    assert data["upcoming_meals"] == ["snack", "dinner"]
    request = complete.await_args.kwargs["completion_req"]
    assert request.meal_calorie_budget == 930
    assert request.upcoming_meals == ["snack", "dinner"]


@pytest.mark.asyncio
async def test_meal_completion_falls_back_to_closest_when_all_over_budget(
    client: AsyncClient, db_session: AsyncSession, mock_completion_result
) -> None:
    """If every idea overshoots the meal budget, return the smallest ones instead of a 502."""
    headers = {"Authorization": "Bearer mock_token_completion_budget_fallback"}
    await client.get("/api/v1/users/me", headers=headers)
    await client.post(
        "/api/v1/premium/sync",
        headers=headers,
        json={
            "is_premium": True,
            "entitlement": "pro_subscription",
            "expires_at": "2030-01-01T00:00:00Z",
            "revenuecat_app_user_id": "completion_budget_fallback",
        },
    )
    # Breakfast budget with 2000 left is 500; both ideas overshoot it.
    for suggestion, calories in zip(mock_completion_result.suggestions, (1400, 900), strict=True):
        suggestion.meal_type = "breakfast"
        suggestion.estimated_calories = calories
    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=mock_completion_result,
    ):
        response = await client.post("/api/v1/meals/complete-day", headers=headers, json={"meal_type": "breakfast"})

    assert response.status_code == 200
    data = response.json()
    assert [item["estimated_calories"] for item in data["suggestions"]] == [900, 1400]
    assert data["meal_calorie_budget"] == 500
