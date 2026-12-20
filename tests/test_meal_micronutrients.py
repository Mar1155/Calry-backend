"""Micronutrients of a meal: Pro only, looked up once per ingredient, and
recomputed from stored per-100 g values when weights change."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult
from app.ai.schemas.micronutrients import NUTRIENT_KEYS, MicronutrientEstimate
from app.models.inference import AIInferenceLog
from app.models.meal_micronutrients import MealMicronutrients
from app.models.user import User
from app.services.revenuecat_service import RevenueCatAPIError

PASTA = {
    "fiber_g": 3.2,
    "sugars_g": 2.7,
    "water_g": 10.0,
    "sodium_mg": 6,
    "calcium_mg": 21,
    "iron_mg": 1.3,
    "potassium_mg": 223,
    "vitamin_a_ug": 0,
    "vitamin_c_mg": 0,
    "vitamin_d_ug": 0,
    "vitamin_b12_ug": 0,
}
SAUCE = {**dict.fromkeys(NUTRIENT_KEYS, 0.0), "fiber_g": 1.5, "sodium_mg": 400, "vitamin_c_mg": 10, "sugars_g": 999}


@pytest.fixture(autouse=True)
def _revenuecat_unavailable():
    with patch(
        "app.services.premium_service.PremiumService.refresh_from_revenuecat",
        new_callable=AsyncMock,
        side_effect=RevenueCatAPIError("unavailable in tests"),
    ):
        yield


def _estimate() -> MealEstimateResult:
    return MealEstimateResult(
        meal_name="Pasta al pomodoro",
        estimated_calories=440,
        estimated_min_calories=400,
        estimated_max_calories=500,
        confidence="medium",
        source_type="text",
        items=[
            MealEstimateItem(
                name="Pasta",
                weight_grams=100,
                calories_per_100g=360,
                protein_g=12,
                carbs_g=72,
                fat_g=1.5,
                estimated_calories=360,
            ),
            MealEstimateItem(
                name="Salsa di pomodoro",
                weight_grams=100,
                calories_per_100g=80,
                protein_g=2,
                carbs_g=8,
                fat_g=4,
                estimated_calories=80,
            ),
        ],
        total_protein_g=14,
        total_carbs_g=80,
        total_fat_g=5.5,
        assumptions=[],
        needs_clarification=False,
        model_name="test-model",
        prompt_version="test",
    )


async def _user(client: AsyncClient, db: AsyncSession, name: str, *, pro: bool) -> dict:
    headers = {"Authorization": f"Bearer mock_token_{name}"}
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    if pro:
        user = await db.get(User, me["id"])
        user.is_premium = True
        await db.commit()
    return headers


async def _meal(client: AsyncClient, headers: dict) -> dict:
    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_text",
        new_callable=AsyncMock,
        return_value=_estimate(),
    ):
        response = await client.post("/api/v1/meals/text", json={"text": "pasta al pomodoro"}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _lookup(*per_food: dict) -> AsyncMock:
    async def answer(foods, **_):
        return MicronutrientEstimate(
            foods={food.id: per_food[food.id] for food in foods},
            model_name="test-micro",
            prompt_version="micronutrients_v1",
            raw_output="{}",
        )

    return AsyncMock(side_effect=answer)


def _amounts(body: dict) -> dict:
    return {row["key"]: row for row in body["nutrients"]}


@pytest.mark.asyncio
async def test_free_accounts_get_the_pro_lock(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _user(client, db_session, "micro_free", pro=False)
    meal = await _meal(client, headers)
    with patch("app.ai.providers.openrouter.OpenRouterProvider.estimate_micronutrients", _lookup()) as lookup:
        response = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "FEATURE_LOCKED_PRO"
    assert response.json()["detail"]["feature"] == "micronutrients"
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_totals_follow_weights_and_only_new_ingredients_are_looked_up(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _user(client, db_session, "micro_pro", pro=True)
    meal = await _meal(client, headers)

    with patch("app.ai.providers.openrouter.OpenRouterProvider.estimate_micronutrients", _lookup(PASTA, SAUCE)) as lookup:
        first = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=headers)
    assert first.status_code == 200, first.text
    lookup.assert_awaited_once()
    asked = lookup.await_args.args[0]
    assert [food.name for food in asked] == ["Pasta", "Salsa di pomodoro"]
    assert asked[0].carbs_per_100g == 72
    amounts = _amounts(first.json())
    assert amounts["fiber_g"]["amount"] == 4.7
    assert amounts["sodium_mg"]["amount"] == 406
    assert amounts["sodium_mg"]["percent_of_reference"] == 17
    assert amounts["vitamin_c_mg"]["amount"] == 10
    # 999 g of sugars per 100 g is not a food: dropped, the pasta's 2.7 g stays.
    assert amounts["sugars_g"]["amount"] == 2.7
    assert amounts["water_g"]["reference_intake"] is None
    assert amounts["water_g"]["percent_of_reference"] is None

    # Stored: a second request does not call the AI again.
    with patch("app.ai.providers.openrouter.OpenRouterProvider.estimate_micronutrients", _lookup()) as lookup:
        again = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=headers)
    lookup.assert_not_called()
    assert again.json() == first.json()

    # Double the pasta and add an ingredient: totals follow the weight, and
    # only the new ingredient is looked up.
    items = [
        {
            "name": "Pasta",
            "weight_grams": 200,
            "calories_per_100g": 360,
            "protein_g": 24,
            "carbs_g": 144,
            "fat_g": 3,
        },
        {
            "name": "Salsa di pomodoro",
            "weight_grams": 100,
            "calories_per_100g": 80,
            "protein_g": 2,
            "carbs_g": 8,
            "fat_g": 4,
        },
        {
            "name": "Parmigiano",
            "weight_grams": 10,
            "calories_per_100g": 390,
            "protein_g": 3.3,
            "carbs_g": 0,
            "fat_g": 2.8,
        },
    ]
    edited = await client.patch(f"/api/v1/meals/{meal['id']}", json={"items": items}, headers=headers)
    assert edited.status_code == 200, edited.text
    cheese = {**dict.fromkeys(NUTRIENT_KEYS, 0.0), "calcium_mg": 1180, "sodium_mg": 600}
    with patch("app.ai.providers.openrouter.OpenRouterProvider.estimate_micronutrients", _lookup(cheese)) as lookup:
        after = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=headers)
    assert after.status_code == 200, after.text
    assert [food.name for food in lookup.await_args.args[0]] == ["Parmigiano"]
    amounts = _amounts(after.json())
    assert amounts["fiber_g"]["amount"] == 7.9
    assert amounts["calcium_mg"]["amount"] == 160  # 42 pasta + 118 cheese

    row = await db_session.get(MealMicronutrients, meal["id"])
    assert len(json.loads(row.foods_json)) == 3
    logs = (
        await db_session.execute(select(AIInferenceLog).where(AIInferenceLog.input_type == "micronutrients"))
    ).scalars().all()
    assert len(logs) == 2


@pytest.mark.asyncio
async def test_a_failed_lookup_is_try_again_and_stores_nothing(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _user(client, db_session, "micro_fail", pro=True)
    meal = await _meal(client, headers)
    with patch(
        "app.ai.providers.openrouter.OpenRouterProvider.estimate_micronutrients",
        AsyncMock(side_effect=TimeoutError("slow")),
    ):
        response = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=headers)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "MICRONUTRIENTS_UNAVAILABLE"
    assert await db_session.get(MealMicronutrients, meal["id"]) is None


@pytest.mark.asyncio
async def test_other_peoples_meals_are_not_found(client: AsyncClient, db_session: AsyncSession) -> None:
    owner = await _user(client, db_session, "micro_owner", pro=True)
    other = await _user(client, db_session, "micro_other", pro=True)
    meal = await _meal(client, owner)
    response = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=other)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_hidden_nutrients_are_not_returned(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _user(client, db_session, "micro_hidden", pro=True)
    meal = await _meal(client, headers)
    with (
        patch("app.ai.providers.openrouter.OpenRouterProvider.estimate_micronutrients", _lookup(PASTA, SAUCE)),
        patch("app.services.micronutrients.settings.MICRONUTRIENTS_SHOWN", "fiber_g,potassium_mg"),
    ):
        response = await client.get(f"/api/v1/meals/{meal['id']}/micronutrients", headers=headers)
    assert [row["key"] for row in response.json()["nutrients"]] == ["fiber_g", "potassium_mg"]


@pytest.mark.asyncio
async def test_a_cut_off_lookup_is_an_error_not_partial_values() -> None:
    from app.ai.errors import AIInvalidResponseError
    from app.ai.providers.openrouter import OpenRouterProvider
    from app.ai.schemas.micronutrients import MicronutrientFood

    partial = '{"foods":[{"id":0,"per_100g":{"fiber_g":3,"sugars_g":9'
    with patch.object(
        OpenRouterProvider, "_post_openrouter", AsyncMock(return_value=(partial, 900, None, "length"))
    ):
        with pytest.raises(AIInvalidResponseError):
            await OpenRouterProvider().estimate_micronutrients(
                [MicronutrientFood(id=0, name="Kiwi", calories_per_100g=61)]
            )
