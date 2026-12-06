"""Free-tier rolling 7-day AI quota, free tastes, Pro-only refinement and the memory teaser."""

import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult
from app.dependencies import premium as premium_deps
from app.services.revenuecat_service import RevenueCatAPIError

PHOTO = {"image_url": "https://storage.googleapis.com/calry/photo.jpg"}

# What production gives free accounts; the tests below pin a smaller
# allowance so the arithmetic stays readable whatever the shipped number.
SHIPPED_WEEKLY_AI_CREDITS = premium_deps.FREE_WEEKLY_AI_CREDITS
TEST_WEEKLY_AI_CREDITS = 5


@pytest.fixture(autouse=True)
def _pinned_weekly_allowance(monkeypatch):
    monkeypatch.setattr(premium_deps, "FREE_WEEKLY_AI_CREDITS", TEST_WEEKLY_AI_CREDITS)


def test_free_accounts_get_ten_ai_analyses_a_week() -> None:
    assert SHIPPED_WEEKLY_AI_CREDITS == 10


@pytest.fixture(autouse=True)
def _revenuecat_unavailable():
    """Free accounts stay free: the pre-denial RevenueCat re-check finds nothing."""
    with patch(
        "app.services.premium_service.PremiumService.refresh_from_revenuecat",
        new_callable=AsyncMock,
        side_effect=RevenueCatAPIError("unavailable in tests"),
    ):
        yield


def _estimate() -> MealEstimateResult:
    return MealEstimateResult(
        meal_name="Pizza",
        estimated_calories=800,
        estimated_min_calories=700,
        estimated_max_calories=900,
        confidence="medium",
        source_type="photo",
        items=[MealEstimateItem(name="Pizza", quantity_estimate="1", estimated_calories=800)],
        assumptions=[],
        needs_clarification=False,
        model_name="test-model",
        prompt_version="test",
    )


async def _user(client: AsyncClient, name: str, *, pro: bool = False) -> dict:
    headers = {"Authorization": f"Bearer mock_token_{name}"}
    await client.get("/api/v1/users/me", headers=headers)
    if pro:
        await client.post(
            "/api/v1/premium/sync",
            json={"is_premium": True, "revenuecat_app_user_id": f"{name}_uid"},
            headers=headers,
        )
    return headers


async def _photo(client: AsyncClient, headers: dict, **extra):
    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_image",
        new_callable=AsyncMock,
        return_value=_estimate(),
    ):
        return await client.post("/api/v1/meals/photo", json={**PHOTO, **extra}, headers=headers)


def _at(when: dt.datetime):
    """Freezes the quota clock (charging and counting) at ``when``."""
    return patch.object(premium_deps, "_ai_usage_now", return_value=when)


async def _quota(client: AsyncClient, headers: dict) -> dict:
    return (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()


async def _text(client: AsyncClient, headers: dict, **extra):
    estimate = _estimate()
    estimate.source_type = "text"
    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_text",
        new_callable=AsyncMock,
        return_value=estimate,
    ):
        return await client.post("/api/v1/meals/text", json={"text": "pizza", **extra}, headers=headers)


@pytest.mark.asyncio
async def test_free_user_gets_five_weekly_analyses_then_quota_error(client: AsyncClient) -> None:
    headers = await _user(client, "quota_free_photo")
    first_use = dt.datetime(2026, 12, 2, 10, 0, tzinfo=dt.UTC)

    with _at(first_use):
        assert (await _photo(client, headers)).status_code == 201
    with _at(first_use + dt.timedelta(hours=1)):
        for _ in range(4):
            assert (await _photo(client, headers)).status_code == 201
        response = await _photo(client, headers)

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["error"] == "AI_QUOTA_EXCEEDED"
    assert detail["code"] == "AI_QUOTA_EXCEEDED"
    assert detail["period"] == "week"
    assert detail["limit"] == 5
    assert detail["remaining"] == 0
    # The next analysis comes back 7 days after the oldest counted one.
    assert dt.datetime.fromisoformat(detail["reset_at"]) == first_use + dt.timedelta(days=7)


@pytest.mark.asyncio
async def test_quota_status_counts_down(client: AsyncClient) -> None:
    headers = await _user(client, "quota_status")

    before = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    await _photo(client, headers)
    after = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()

    assert before["unlimited"] is False
    assert before["period"] == "week"
    assert before["limit"] == 5
    assert before["remaining"] == 5
    assert before["free_complete_day_available"] is True
    assert before["free_menu_scan_available"] is True
    assert after["used"] == 1
    assert after["remaining"] == 4


@pytest.mark.asyncio
async def test_retry_with_same_request_id_is_not_charged_twice(client: AsyncClient) -> None:
    headers = await _user(client, "quota_idempotent")

    first = await _photo(client, headers, client_request_id="same-request")
    retry = await _photo(client, headers, client_request_id="same-request")
    quota = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()

    assert first.status_code == 201
    assert retry.json()["id"] == first.json()["id"]
    assert quota["used"] == 1


@pytest.mark.asyncio
async def test_failed_analysis_refunds_the_credit(client: AsyncClient) -> None:
    headers = await _user(client, "quota_refund")

    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_image",
        new_callable=AsyncMock,
        side_effect=RuntimeError("provider down"),
    ):
        with pytest.raises(RuntimeError):
            await client.post("/api/v1/meals/photo", json=PHOTO, headers=headers)
    quota = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()

    assert quota["used"] == 0
    assert quota["remaining"] == 5


@pytest.mark.asyncio
async def test_cancelled_photo_job_refunds_the_credit(client: AsyncClient) -> None:
    headers = await _user(client, "quota_cancel")

    class DummyTask:
        id = "celery-task-quota"

    with patch("app.tasks.meal_analysis.analyze_photo_meal.delay", return_value=DummyTask()):
        started = await client.post(
            "/api/v1/meals/photo/analysis",
            json={**PHOTO, "client_request_id": "cancel-me"},
            headers=headers,
        )
    charged = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    with patch("app.worker.celery_app.celery_app.control.revoke"):
        cancelled = await client.delete("/api/v1/meals/photo/analysis/request/cancel-me", headers=headers)
    refunded = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()

    assert started.status_code == 202
    assert charged["used"] == 1
    assert cancelled.status_code == 204
    assert refunded["used"] == 0


@pytest.mark.asyncio
async def test_photo_analysis_job_is_blocked_after_quota(client: AsyncClient) -> None:
    headers = await _user(client, "quota_job")
    for _ in range(5):
        await _photo(client, headers)

    with patch("app.tasks.meal_analysis.analyze_photo_meal.delay") as mock_delay:
        response = await client.post("/api/v1/meals/photo/analysis", json=PHOTO, headers=headers)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "AI_QUOTA_EXCEEDED"
    mock_delay.assert_not_called()


@pytest.mark.asyncio
async def test_text_photo_and_voice_share_weekly_quota_and_text_refunds_on_failure(client: AsyncClient) -> None:
    headers = await _user(client, "quota_text_shared")

    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_text",
        new_callable=AsyncMock,
        side_effect=RuntimeError("provider down"),
    ):
        with pytest.raises(RuntimeError):
            await client.post("/api/v1/meals/text", json={"text": "pizza"}, headers=headers)
    after_failed_text = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    assert after_failed_text["used"] == 0

    for _ in range(3):
        assert (await _text(client, headers)).status_code == 201
    for _ in range(2):
        assert (await _photo(client, headers)).status_code == 201

    quota = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    assert quota["used"] == 5
    assert quota["remaining"] == 0

    blocked_text = await _text(client, headers)
    assert blocked_text.status_code == 403
    assert blocked_text.json()["detail"]["code"] == "AI_QUOTA_EXCEEDED"

    blocked_text_stream = await client.post("/api/v1/meals/text/stream", json={"text": "pasta"}, headers=headers)
    assert blocked_text_stream.status_code == 403
    assert blocked_text_stream.json()["detail"]["code"] == "AI_QUOTA_EXCEEDED"


@pytest.mark.asyncio
async def test_rolling_window_blocks_until_seven_days_after_use(client: AsyncClient) -> None:
    headers = await _user(client, "quota_rolling_block")
    used_at = dt.datetime(2026, 12, 2, 10, 0, tzinfo=dt.UTC)  # Wednesday

    with _at(used_at):
        for _ in range(5):
            assert (await _text(client, headers)).status_code == 201

    # The following Monday no longer brings a fresh allowance.
    with _at(dt.datetime(2026, 12, 7, 0, 30, tzinfo=dt.UTC)):
        assert (await _photo(client, headers)).status_code == 403
    with _at(used_at + dt.timedelta(days=7) - dt.timedelta(seconds=1)):
        assert (await _photo(client, headers)).status_code == 403
    with _at(used_at + dt.timedelta(days=7)):
        quota = await _quota(client, headers)
        assert quota["used"] == 0
        assert quota["remaining"] == 5
        assert (await _photo(client, headers)).status_code == 201


@pytest.mark.asyncio
async def test_each_analysis_comes_back_seven_days_after_use(client: AsyncClient) -> None:
    headers = await _user(client, "quota_rolling_staggered")
    day0 = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)

    # Two on day 0, one on each of days 1, 2 and 3.
    for offset in (0, 0, 1, 2, 3):
        with _at(day0 + dt.timedelta(days=offset)):
            assert (await _text(client, headers)).status_code == 201

    with _at(day0 + dt.timedelta(days=4)):
        quota = await _quota(client, headers)
        assert quota["used"] == 5
        assert quota["remaining"] == 0
        assert dt.datetime.fromisoformat(quota["reset_at"]) == day0 + dt.timedelta(days=7)
        assert (await _photo(client, headers)).status_code == 403

    # Day 7: both day-0 analyses come back; the next one returns on day 8.
    with _at(day0 + dt.timedelta(days=7)):
        quota = await _quota(client, headers)
        assert quota["used"] == 3
        assert quota["remaining"] == 2
        assert dt.datetime.fromisoformat(quota["reset_at"]) == day0 + dt.timedelta(days=8)
        for _ in range(2):
            assert (await _photo(client, headers)).status_code == 201
        assert (await _photo(client, headers)).status_code == 403

    with _at(day0 + dt.timedelta(days=8)):
        quota = await _quota(client, headers)
        assert quota["used"] == 4
        assert quota["remaining"] == 1
        assert dt.datetime.fromisoformat(quota["reset_at"]) == day0 + dt.timedelta(days=9)


@pytest.mark.asyncio
async def test_sunday_install_does_not_double_the_allowance_on_monday(client: AsyncClient) -> None:
    headers = await _user(client, "quota_rolling_sunday")
    sunday_night = dt.datetime(2026, 12, 6, 22, 0, tzinfo=dt.UTC)

    with _at(sunday_night):
        for _ in range(5):
            assert (await _text(client, headers)).status_code == 201

    with _at(dt.datetime(2026, 12, 7, 0, 5, tzinfo=dt.UTC)):  # Monday
        quota = await _quota(client, headers)
        assert quota["used"] == 5
        assert quota["remaining"] == 0
        assert dt.datetime.fromisoformat(quota["reset_at"]) == sunday_night + dt.timedelta(days=7)
        response = await _text(client, headers)
        assert response.status_code == 403
        assert dt.datetime.fromisoformat(response.json()["detail"]["reset_at"]) == sunday_night + dt.timedelta(days=7)


@pytest.mark.asyncio
async def test_reset_at_without_usage_is_seven_days_from_now(client: AsyncClient) -> None:
    headers = await _user(client, "quota_rolling_empty")
    now = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.UTC)

    with _at(now):
        quota = await _quota(client, headers)

    assert quota["used"] == 0
    assert quota["remaining"] == 5
    assert dt.datetime.fromisoformat(quota["reset_at"]) == now + dt.timedelta(days=7)


@pytest.mark.asyncio
async def test_refund_inside_rolling_window_restores_credit_and_reset(client: AsyncClient) -> None:
    headers = await _user(client, "quota_rolling_refund")
    day0 = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)

    with _at(day0):
        with patch(
            "app.api.v1.routes.meals.AICalorieEstimationService.estimate_from_text",
            new_callable=AsyncMock,
            side_effect=RuntimeError("provider down"),
        ):
            with pytest.raises(RuntimeError):
                await client.post("/api/v1/meals/text", json={"text": "pizza"}, headers=headers)
    with _at(day0 + dt.timedelta(days=2)):
        assert (await _text(client, headers)).status_code == 201
        quota = await _quota(client, headers)

    # The failed day-0 analysis was refunded, so it neither counts nor sets reset_at.
    assert quota["used"] == 1
    assert quota["remaining"] == 4
    assert dt.datetime.fromisoformat(quota["reset_at"]) == day0 + dt.timedelta(days=9)


@pytest.mark.asyncio
async def test_pro_user_has_no_quota(client: AsyncClient) -> None:
    headers = await _user(client, "quota_pro", pro=True)

    statuses = [(await _photo(client, headers)).status_code for _ in range(5)]
    quota = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()

    assert statuses == [201] * 5
    assert quota["unlimited"] is True
    assert quota["remaining"] is None


@pytest.mark.asyncio
async def test_free_user_cannot_refine_with_ai(client: AsyncClient) -> None:
    headers = await _user(client, "refine_free")
    meal = (await _photo(client, headers)).json()

    with patch(
        "app.api.v1.routes.meals.AICalorieEstimationService.refine_estimate",
        new_callable=AsyncMock,
    ) as mock_refine:
        response = await client.post(
            f"/api/v1/meals/{meal['id']}/refine",
            json={"user_refinement": "no sauce", "refinement_type": "text"},
            headers=headers,
        )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "FEATURE_LOCKED_PRO"
    assert response.json()["detail"]["feature"] == "ai_refine"
    mock_refine.assert_not_called()


@pytest.mark.asyncio
async def test_memory_summary_is_locked_teaser_for_free(client: AsyncClient) -> None:
    headers = await _user(client, "memory_summary_free")

    response = await client.get(
        "/api/v1/memory/summary",
        headers={**headers, "Accept-Language": "it-IT"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["is_locked"] is True
    assert data["total_beliefs_count"] == 0
    assert data["sample_teaser"] == "Preferenze alimentari e abitudini rilevate"
    assert data["beliefs"] == []


@pytest.mark.asyncio
async def test_memory_summary_is_unlocked_for_pro(client: AsyncClient) -> None:
    headers = await _user(client, "memory_summary_pro", pro=True)

    response = await client.get("/api/v1/memory/summary", headers=headers)

    assert response.status_code == 200
    assert response.json()["is_locked"] is False


@pytest.mark.asyncio
async def test_stream_endpoints_return_plain_403_when_quota_is_used(client: AsyncClient) -> None:
    headers = await _user(client, "quota_streams")
    for _ in range(5):
        await _photo(client, headers)

    text_stream = await client.post("/api/v1/meals/text/stream", json={"text": "pizza"}, headers=headers)
    voice = await client.post(
        "/api/v1/meals/voice/stream",
        json={"audio_url": "https://storage.googleapis.com/calry/voice.m4a"},
        headers=headers,
    )
    photo = await client.post("/api/v1/meals/photo/stream", json=PHOTO, headers=headers)

    assert text_stream.status_code == 403
    assert text_stream.json()["detail"]["code"] == "AI_QUOTA_EXCEEDED"
    assert voice.status_code == 403
    assert voice.json()["detail"]["code"] == "AI_QUOTA_EXCEEDED"
    assert photo.status_code == 403
    assert photo.json()["detail"]["code"] == "AI_QUOTA_EXCEEDED"


@pytest.mark.asyncio
async def test_free_tastes_flip_availability_without_using_weekly_meal_credits(client: AsyncClient) -> None:
    from app.ai.schemas.meal_completion import MealCompletionResult, MealSuggestionItem
    from app.ai.schemas.menu_scan import MenuDishSuggestionItem, MenuScanAIResult

    headers = await _user(client, "quota_tastes")
    completion_result = MealCompletionResult(
        suggestions=[
            MealSuggestionItem(
                meal_name="Yogurt e frutta",
                description="Spuntino proteico.",
                estimated_calories=250,
                protein_g=20.0,
                carbs_g=25.0,
                fat_g=6.0,
                ingredients=["150g yogurt greco", "100g frutti di bosco"],
                preparation_hint="Mescola in una ciotola.",
                reasoning="Completa le proteine.",
                meal_type="snack",
                difficulty="easy",
                prep_time_minutes=5,
            )
        ],
        daily_context_summary="Hai 2000 kcal disponibili.",
        macro_balance_note="Ottimo bilancio.",
        model_name="test-model",
        prompt_version="test",
        latency_ms=50,
    )
    menu_result = MenuScanAIResult(
        is_menu=True,
        suggestions=[
            MenuDishSuggestionItem(
                angle="best_fit",
                dish_name="Orata ai ferri",
                original_menu_name="Orata ai ferri",
                description="Pesce alla griglia.",
                estimated_calories=350,
                protein_g=35.0,
                carbs_g=5.0,
                fat_g=18.0,
                why_for_you_today="Leggero e proteico.",
                practical_tip="Chiedi olio a parte.",
                meal_category="dinner",
                items=[
                    MealEstimateItem(
                        name="Orata",
                        quantity_estimate="200 g",
                        weight_grams=200,
                        calories_per_100g=175.0,
                        protein_g=35.0,
                        carbs_g=5.0,
                        fat_g=18.0,
                        estimated_calories=350,
                    )
                ],
            )
        ],
        daily_context_summary="Restano 2000 kcal.",
        model_name="test-model",
        prompt_version="test",
        latency_ms=50,
    )

    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.suggest_meal_completion",
        new_callable=AsyncMock,
        return_value=completion_result,
    ):
        assert (
            await client.post("/api/v1/meals/complete-day", headers=headers, json={"meal_type": "snack"})
        ).status_code == 200

    with patch(
        "app.api.v1.routes.meal_completion.AICalorieEstimationService.scan_menu",
        new_callable=AsyncMock,
        return_value=menu_result,
    ):
        assert (
            await client.post(
                "/api/v1/meals/menu-scan",
                headers=headers,
                json={"image_urls": ["/static/uploads/menu.jpg"]},
            )
        ).status_code == 200

    quota = (await client.get("/api/v1/premium/ai-quota", headers=headers)).json()
    assert quota["used"] == 0
    assert quota["remaining"] == 5
    assert quota["free_complete_day_available"] is False
    assert quota["free_menu_scan_available"] is False


@pytest.mark.asyncio
async def test_legacy_builds_keep_daily_photo_voice_quota_and_unlimited_text(client: AsyncClient) -> None:
    headers = await _user(client, "quota_legacy_build")
    legacy_headers = {**headers, "X-App-Version": "3.0.16", "X-App-Platform": "ios"}

    initial = (await client.get("/api/v1/premium/ai-quota", headers=legacy_headers)).json()
    assert initial["period"] == "day"
    assert initial["limit"] == 3
    assert initial["remaining"] == 3
    assert initial["free_complete_day_available"] is False
    assert initial["free_menu_scan_available"] is False

    # Text AI remains unlimited and uncounted on legacy builds.
    for _ in range(4):
        assert (await _text(client, legacy_headers)).status_code == 201
    after_text = (await client.get("/api/v1/premium/ai-quota", headers=legacy_headers)).json()
    assert after_text["used"] == 0
    assert after_text["remaining"] == 3

    # Photo/voice are capped at 3/day on legacy builds.
    for _ in range(3):
        assert (await _photo(client, legacy_headers)).status_code == 201
    fourth_photo = await _photo(client, legacy_headers)
    assert fourth_photo.status_code == 403
    assert fourth_photo.json()["detail"]["period"] == "day"
    assert fourth_photo.json()["detail"]["limit"] == 3


@pytest.mark.asyncio
async def test_weekly_quota_header_opts_into_weekly_unified_policy(client: AsyncClient) -> None:
    headers = await _user(client, "quota_opt_in_header")
    new_build_headers = {
        **headers,
        "X-App-Version": "3.0.16",
        "X-App-Platform": "ios",
        "X-Quota-Policy": "weekly_unified",
    }

    initial = (await client.get("/api/v1/premium/ai-quota", headers=new_build_headers)).json()
    assert initial["period"] == "week"
    assert initial["limit"] == 5
    assert initial["remaining"] == 5
    assert initial["free_complete_day_available"] is True
    assert initial["free_menu_scan_available"] is True

    assert (await _text(client, new_build_headers)).status_code == 201
    after_text = (await client.get("/api/v1/premium/ai-quota", headers=new_build_headers)).json()
    assert after_text["used"] == 1
    assert after_text["remaining"] == 4
