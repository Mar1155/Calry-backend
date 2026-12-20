"""Details added after the shutter fold into the photo estimate before it is saved."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult
from app.core.config import settings
from app.services.revenuecat_service import RevenueCatAPIError

PHOTO = {"image_url": "https://storage.googleapis.com/calry/photo.jpg"}


@pytest.fixture(autouse=True)
def _revenuecat_unavailable():
    with patch(
        "app.services.premium_service.PremiumService.refresh_from_revenuecat",
        new_callable=AsyncMock,
        side_effect=RevenueCatAPIError("unavailable in tests"),
    ):
        yield


def _estimate(calories: int, grams: float = 200) -> MealEstimateResult:
    return MealEstimateResult(
        meal_name="Pasta al pomodoro",
        estimated_calories=calories,
        estimated_min_calories=calories - 50,
        estimated_max_calories=calories + 50,
        confidence="medium",
        source_type="photo",
        items=[
            MealEstimateItem(
                name="Pasta al pomodoro",
                quantity_estimate=f"{grams:g} g",
                weight_grams=grams,
                estimated_calories=calories,
            )
        ],
        assumptions=[],
        needs_clarification=False,
        model_name="test-model",
        prompt_version="test",
    )


async def _free_user(client: AsyncClient, name: str) -> dict:
    headers = {"Authorization": f"Bearer mock_token_{name}"}
    await client.get("/api/v1/users/me", headers=headers)
    return headers


async def _photo_meal(client: AsyncClient, headers: dict) -> dict:
    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_image",
        new_callable=AsyncMock,
        return_value=_estimate(400),
    ):
        response = await client.post("/api/v1/meals/photo", json=PHOTO, headers=headers)
    assert response.status_code == 201
    return response.json()


def _refine(result: MealEstimateResult):
    return patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.refine_estimate",
        new_callable=AsyncMock,
        return_value=result,
    )


@pytest.mark.asyncio
async def test_free_user_details_revise_the_unsaved_photo_with_the_fast_model(client: AsyncClient) -> None:
    headers = await _free_user(client, "details_free")
    meal = await _photo_meal(client, headers)
    quota_before = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()

    with _refine(_estimate(800, 400)) as refine:
        response = await client.post(
            f"/api/v1/meals/{meal['id']}/photo-details",
            json={"details": "double portion"},
            headers=headers,
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == meal["id"]
    assert body["estimated_calories"] == 800
    kwargs = refine.await_args.kwargs
    assert kwargs["model"] == settings.OPENROUTER_PHOTO_DETAILS_MODEL
    assert "double portion" in kwargs["user_refinement"]
    # Part of the same log: no second AI credit.
    quota_after = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    assert quota_after == quota_before
    # Nothing is written until the meal is saved.
    stored = (await client.get(f"/api/v1/meals/{meal['id']}", headers=headers)).json()
    assert stored["estimated_calories"] == 400


@pytest.mark.asyncio
async def test_details_apply_only_once(client: AsyncClient) -> None:
    headers = await _free_user(client, "details_once")
    meal = await _photo_meal(client, headers)

    with _refine(_estimate(600)):
        first = await client.post(
            f"/api/v1/meals/{meal['id']}/photo-details", json={"details": "no oil"}, headers=headers
        )
        second = await client.post(
            f"/api/v1/meals/{meal['id']}/photo-details", json={"details": "and a coke"}, headers=headers
        )

    assert first.status_code == 200
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_details_are_refused_once_the_meal_is_saved(client: AsyncClient) -> None:
    headers = await _free_user(client, "details_saved")
    meal = await _photo_meal(client, headers)
    saved = await client.patch(f"/api/v1/meals/{meal['id']}", json={"is_confirmed": True}, headers=headers)
    assert saved.status_code == 200

    with _refine(_estimate(600)) as refine:
        response = await client.post(
            f"/api/v1/meals/{meal['id']}/photo-details", json={"details": "no oil"}, headers=headers
        )

    # Saved meals are revised with the Pro refine flow instead.
    assert response.status_code == 409
    refine.assert_not_called()


@pytest.mark.asyncio
async def test_other_people_cannot_add_details(client: AsyncClient) -> None:
    owner = await _free_user(client, "details_owner")
    stranger = await _free_user(client, "details_stranger")
    meal = await _photo_meal(client, owner)

    with _refine(_estimate(600)):
        response = await client.post(
            f"/api/v1/meals/{meal['id']}/photo-details", json={"details": "no oil"}, headers=stranger
        )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_voice_details_are_transcribed_first(client: AsyncClient) -> None:
    headers = await _free_user(client, "details_voice")
    meal = await _photo_meal(client, headers)
    transcription = type("T", (), {"transcript": "senza olio", "inference_log_id": None, "confidence": 0.9})()

    with (
        patch(
            "app.ai.services.speech_service.AISpeechService.transcribe_audio",
            new_callable=AsyncMock,
            return_value=transcription,
        ) as transcribe,
        _refine(_estimate(350)) as refine,
    ):
        response = await client.post(
            f"/api/v1/meals/{meal['id']}/photo-details",
            json={"audio_url": "/static/uploads/note.m4a"},
            headers=headers,
        )

    assert response.status_code == 200, response.text
    transcribe.assert_awaited_once()
    assert "senza olio" in refine.await_args.kwargs["user_refinement"]


@pytest.mark.asyncio
async def test_details_need_exactly_one_source(client: AsyncClient) -> None:
    headers = await _free_user(client, "details_shape")
    meal = await _photo_meal(client, headers)

    both = await client.post(
        f"/api/v1/meals/{meal['id']}/photo-details",
        json={"details": "no oil", "audio_url": "/static/uploads/note.m4a"},
        headers=headers,
    )
    neither = await client.post(f"/api/v1/meals/{meal['id']}/photo-details", json={}, headers=headers)

    assert both.status_code == 422
    assert neither.status_code == 422
