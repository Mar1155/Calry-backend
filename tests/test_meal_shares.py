"""Sharing a meal through a QR code: the other person copies their part."""

import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult
from app.models.meal import Meal
from app.models.meal_share import MealShare
from app.services.revenuecat_service import RevenueCatAPIError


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
        meal_name="Pizza and salad",
        estimated_calories=1000,
        estimated_min_calories=900,
        estimated_max_calories=1100,
        confidence="medium",
        source_type="photo",
        items=[
            MealEstimateItem(
                name="Pizza margherita",
                quantity_estimate="1 pizza",
                weight_grams=320,
                calories_per_100g=250,
                protein_g=36,
                carbs_g=100,
                fat_g=28,
                estimated_calories=800,
            ),
            MealEstimateItem(
                name="Green salad",
                quantity_estimate="1 bowl",
                weight_grams=200,
                calories_per_100g=100,
                protein_g=4,
                carbs_g=10,
                fat_g=14,
                estimated_calories=200,
            ),
        ],
        total_protein_g=40,
        total_carbs_g=110,
        total_fat_g=42,
        assumptions=[],
        needs_clarification=False,
        model_name="test-model",
        prompt_version="test",
    )


async def _user(client: AsyncClient, name: str) -> dict:
    headers = {"Authorization": f"Bearer mock_token_{name}"}
    await client.get("/api/v1/users/me", headers=headers)
    return headers


async def _saved_meal(client: AsyncClient, headers: dict) -> dict:
    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_image",
        new_callable=AsyncMock,
        return_value=_estimate(),
    ):
        response = await client.post(
            "/api/v1/meals/photo",
            json={"image_url": "https://storage.googleapis.com/calry/pizza.jpg"},
            headers=headers,
        )
    assert response.status_code == 201, response.text
    meal = response.json()
    saved = await client.patch(f"/api/v1/meals/{meal['id']}", json={"is_confirmed": True}, headers=headers)
    assert saved.status_code == 200, saved.text
    return saved.json()


async def _share(client: AsyncClient, headers: dict, meal_id: int, body: dict) -> dict:
    response = await client.post(f"/api/v1/meals/{meal_id}/share", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _secret(share: dict) -> dict:
    return {"code": share["code"], "secret": share["secret"]}


@pytest.mark.asyncio
async def test_half_each_copies_half_and_shrinks_the_owner_meal_once_taken(client: AsyncClient) -> None:
    owner = await _user(client, "share_owner_even")
    friend = await _user(client, "share_friend_even")
    meal = await _saved_meal(client, owner)

    share = await _share(client, owner, meal["id"], {"mode": "even"})
    assert share["link"] == f"cuebite://share/{share['code']}?k={share['secret']}"
    assert share["portion"]["estimated_calories"] == 500
    assert share["owner_calories"] == 500

    # Nothing changes for the owner until someone takes the portion.
    waiting = await client.get(f"/api/v1/meals/shares/{share['code']}", headers=owner)
    assert waiting.json()["status"] == "waiting"
    untouched = (await client.get(f"/api/v1/meals/{meal['id']}", headers=owner)).json()
    assert untouched["estimated_calories"] == 1000

    preview = await client.post("/api/v1/meals/shared/preview", json=_secret(share), headers=friend)
    assert preview.status_code == 200, preview.text
    assert preview.json()["meal_name"] == "Pizza and salad"
    assert [item["weight_grams"] for item in preview.json()["items"]] == [160, 100]

    claimed = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=friend)
    assert claimed.status_code == 201, claimed.text
    copy = claimed.json()
    assert copy["id"] != meal["id"]
    assert copy["estimated_calories"] == 500
    assert copy["confirmed_at"] is not None
    assert copy["image_url"] == meal["image_url"]
    assert copy["total_protein_g"] == 20

    status = (await client.get(f"/api/v1/meals/shares/{share['code']}", headers=owner)).json()
    assert status["status"] == "claimed"
    assert status["meal"]["estimated_calories"] == 500
    owner_meal = (await client.get(f"/api/v1/meals/{meal['id']}", headers=owner)).json()
    assert owner_meal["estimated_calories"] == 500
    assert owner_meal["confirmed_calories"] == 500
    assert sorted(item["weight_grams"] for item in owner_meal["items"]) == [100, 160]


@pytest.mark.asyncio
async def test_custom_share_and_per_ingredient_split(client: AsyncClient, db_session) -> None:
    owner = await _user(client, "share_owner_items")
    friend = await _user(client, "share_friend_items")
    meal = await _saved_meal(client, owner)
    pizza, salad = sorted(meal["items"], key=lambda item: -item["estimated_calories"])

    custom = await _share(client, owner, meal["id"], {"mode": "custom", "share": 0.25})
    assert custom["portion"]["estimated_calories"] == 250
    assert custom["owner_calories"] == 750

    # A new split replaces the previous code.
    by_item = await _share(
        client,
        owner,
        meal["id"],
        {"mode": "items", "items": [{"item_id": pizza["id"], "share": 0.5}, {"item_id": salad["id"], "share": 1}]},
    )
    old = await client.post("/api/v1/meals/shared/preview", json=_secret(custom), headers=friend)
    assert old.status_code == 404
    assert by_item["portion"]["estimated_calories"] == 600

    claimed = await client.post("/api/v1/meals/shared/claim", json=_secret(by_item), headers=friend)
    assert claimed.status_code == 201
    owner_meal = (await client.get(f"/api/v1/meals/{meal['id']}", headers=owner)).json()
    assert [item["name"] for item in owner_meal["items"]] == ["Pizza margherita"]
    assert owner_meal["estimated_calories"] == 400
    # A split is not a correction of the AI estimate.
    stored = await db_session.get(Meal, meal["id"])
    await db_session.refresh(stored)
    assert stored.correction_delta == 0


@pytest.mark.asyncio
async def test_same_meal_for_both_keeps_the_owner_meal(client: AsyncClient) -> None:
    owner = await _user(client, "share_owner_copy")
    friend = await _user(client, "share_friend_copy")
    meal = await _saved_meal(client, owner)

    share = await _share(client, owner, meal["id"], {"mode": "copy"})
    claimed = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=friend)
    assert claimed.json()["estimated_calories"] == 1000
    owner_meal = (await client.get(f"/api/v1/meals/{meal['id']}", headers=owner)).json()
    assert owner_meal["estimated_calories"] == 1000


@pytest.mark.asyncio
async def test_the_code_alone_is_not_enough(client: AsyncClient) -> None:
    owner = await _user(client, "share_owner_secret")
    stranger = await _user(client, "share_stranger_secret")
    meal = await _saved_meal(client, owner)
    share = await _share(client, owner, meal["id"], {"mode": "even"})

    wrong = {"code": share["code"], "secret": "x" * 22}
    assert (await client.post("/api/v1/meals/shared/preview", json=wrong, headers=stranger)).status_code == 404
    assert (await client.post("/api/v1/meals/shared/claim", json=wrong, headers=stranger)).status_code == 404
    # Only the owner may follow the code's status.
    assert (await client.get(f"/api/v1/meals/shares/{share['code']}", headers=stranger)).status_code == 404


@pytest.mark.asyncio
async def test_a_code_is_used_once_and_twice_by_the_same_person_is_harmless(client: AsyncClient) -> None:
    owner = await _user(client, "share_owner_once")
    friend = await _user(client, "share_friend_once")
    other = await _user(client, "share_other_once")
    meal = await _saved_meal(client, owner)
    share = await _share(client, owner, meal["id"], {"mode": "even"})

    first = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=friend)
    again = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=friend)
    assert again.json()["id"] == first.json()["id"]
    late = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=other)
    assert late.status_code == 409
    assert late.json()["detail"]["code"] == "SHARE_ALREADY_USED"
    # The owner meal was halved only once.
    owner_meal = (await client.get(f"/api/v1/meals/{meal['id']}", headers=owner)).json()
    assert owner_meal["estimated_calories"] == 500


@pytest.mark.asyncio
async def test_own_expired_and_withdrawn_codes(client: AsyncClient, db_session) -> None:
    owner = await _user(client, "share_owner_edge")
    friend = await _user(client, "share_friend_edge")
    meal = await _saved_meal(client, owner)
    share = await _share(client, owner, meal["id"], {"mode": "even"})

    own = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=owner)
    assert own.status_code == 409
    assert own.json()["detail"]["code"] == "OWN_SHARE"

    row = (await db_session.execute(select(MealShare).where(MealShare.code == share["code"]))).scalar_one()
    row.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    await db_session.commit()
    expired = await client.post("/api/v1/meals/shared/claim", json=_secret(share), headers=friend)
    assert expired.status_code == 410

    fresh = await _share(client, owner, meal["id"], {"mode": "even"})
    assert (await client.delete(f"/api/v1/meals/shares/{fresh['code']}", headers=owner)).status_code == 204
    withdrawn = await client.post("/api/v1/meals/shared/claim", json=_secret(fresh), headers=friend)
    assert withdrawn.status_code == 404


@pytest.mark.asyncio
async def test_only_saved_meals_can_be_shared_and_splits_are_checked(client: AsyncClient) -> None:
    owner = await _user(client, "share_owner_rules")
    stranger = await _user(client, "share_stranger_rules")
    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_image",
        new_callable=AsyncMock,
        return_value=_estimate(),
    ):
        draft = (
            await client.post(
                "/api/v1/meals/photo",
                json={"image_url": "https://storage.googleapis.com/calry/pizza.jpg"},
                headers=owner,
            )
        ).json()
    unsaved = await client.post(f"/api/v1/meals/{draft['id']}/share", json={"mode": "even"}, headers=owner)
    assert unsaved.status_code == 409

    meal = await _saved_meal(client, owner)
    url = f"/api/v1/meals/{meal['id']}/share"
    assert (await client.post(url, json={"mode": "even"}, headers=stranger)).status_code == 404
    assert (await client.post(url, json={"mode": "custom"}, headers=owner)).status_code == 422
    assert (await client.post(url, json={"mode": "custom", "share": 1}, headers=owner)).status_code == 422
    everything = {"mode": "items", "items": [{"item_id": item["id"], "share": 1} for item in meal["items"]]}
    assert (await client.post(url, json=everything, headers=owner)).status_code == 422
    unknown = {"mode": "items", "items": [{"item_id": 999999, "share": 0.5}]}
    assert (await client.post(url, json=unknown, headers=owner)).status_code == 422
