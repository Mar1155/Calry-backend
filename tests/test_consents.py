"""Consent evidence, and what stops once AI data sharing is withdrawn."""

import datetime as dt

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.openrouter import OpenRouterProvider
from app.core.config import settings
from app.insights.snapshot_service import InsightSnapshotService
from app.models.user import User
from app.models.user_consent import UserConsent
from app.proactive_insights.candidates import ProactiveTrigger
from app.proactive_insights.service import ProactiveInsightService
from app.services.admin_deletion import _delete_database_records
from app.services.consent_service import require_ai_consent

ONBOARDING = {
    "goal_type": "lose",
    "formula_profile": "male",
    "age": 30,
    "height_cm": 180,
    "weight_kg": 80,
    "activity_level": "moderate",
    "target_pace": "gradual",
    "selected_target": 2350,
    "unsafe_target_confirmed": True,
}


async def _account(client: AsyncClient, token: str) -> tuple[dict, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    return headers, (await client.get("/api/v1/users/me", headers=headers)).json()


async def _set_ai(client: AsyncClient, headers: dict, granted: bool) -> None:
    response = await client.post(
        "/api/v1/users/me/consents",
        json={"kind": "ai_processing", "granted": granted, "version": "2026-12-17", "locale": "it"},
        headers=headers,
    )
    assert response.status_code == 204, response.text


async def test_decisions_are_kept_as_history(client: AsyncClient, db_session: AsyncSession):
    headers, me = await _account(client, "mock_token_consent_history")
    assert me["ai_data_consent"] is None
    assert me["health_data_consent"] is None
    await _set_ai(client, headers, True)
    await _set_ai(client, headers, False)
    _, me = await _account(client, "mock_token_consent_history")
    assert me["ai_data_consent"] is False
    rows = (
        await db_session.scalars(
            select(UserConsent).where(UserConsent.user_id == me["id"]).order_by(UserConsent.id)
        )
    ).all()
    assert [(r.kind, r.granted, r.version) for r in rows] == [
        ("ai_processing", True, "2026-12-17"),
        ("ai_processing", False, "2026-12-17"),
    ]


async def test_unknown_consent_kind_is_rejected(client: AsyncClient):
    headers, _ = await _account(client, "mock_token_consent_invalid")
    response = await client.post(
        "/api/v1/users/me/consents", json={"kind": "marketing", "granted": True, "version": "1"}, headers=headers
    )
    assert response.status_code == 422


@pytest.mark.parametrize("version", ["2026-12-17", None])
async def test_onboarding_records_health_consent(client: AsyncClient, version: str | None):
    token = f"mock_token_consent_onboarding_{version}"
    headers, _ = await _account(client, token)
    response = await client.post(
        "/api/v1/onboarding/complete", json={**ONBOARDING, "health_consent_version": version}, headers=headers
    )
    assert response.status_code == 200, response.text
    _, me = await _account(client, token)
    assert me["health_data_consent"] is (True if version else None)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/api/v1/meals/text", {"text": "una mela"}),
        ("POST", "/api/v1/meals/text/stream", {"text": "una mela"}),
        ("POST", "/api/v1/meals/complete-day", {}),
        ("GET", "/api/v1/meals/review/day", None),
        ("POST", "/api/v1/meals/1/photo-details", {"text": "con olio"}),
        ("GET", "/api/v1/meals/1/micronutrients", None),
    ],
)
async def test_withdrawal_blocks_ai_routes(client: AsyncClient, method: str, path: str, body: dict | None):
    headers, _ = await _account(client, "mock_token_consent_gate")
    await _set_ai(client, headers, False)
    response = await client.request(method, path, json=body, headers=headers)
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "AI_CONSENT_REQUIRED"


@pytest.mark.parametrize("granted", [None, True])
async def test_gate_lets_unanswered_and_granted_accounts_through(granted: bool | None):
    await require_ai_consent(User(ai_data_consent=granted))


async def test_background_insights_stop_after_withdrawal(db_session: AsyncSession):
    """Neither the proactive worker nor stored stories may call the AI."""
    user = User(
        firebase_uid="consent-bg", email="consent-bg@example.com", is_premium=True, ai_data_consent=False
    )
    db_session.add(user)
    await db_session.flush()
    event = await ProactiveInsightService.stage_event(
        db_session,
        user_id=user.id,
        trigger=ProactiveTrigger.DAILY.value,
        affected_date=dt.date(2026, 7, 20),
        source_versions={},
        discriminator="consent",
    )

    class _Forbidden:
        async def verbalize(self, *args, **kwargs):
            raise AssertionError("AI called after withdrawal")

        verbalize_insight_stories = verbalize

    result = await ProactiveInsightService(db_session, verbalizer=_Forbidden()).process_event(event.event_id)
    assert result == {"status": "completed", "persisted": 0}
    assert event.result_json["reason"] == "ai_consent_withdrawn"
    stories = await InsightSnapshotService(db_session, provider=_Forbidden(), debounce_seconds=0).get_stories(
        user, today=dt.date(2026, 7, 20)
    )
    assert stories.stories == []


async def test_deletion_removes_consents(client: AsyncClient, db_session: AsyncSession):
    headers, me = await _account(client, "mock_token_consent_delete")
    await _set_ai(client, headers, True)

    class _Job:
        target_user_id = me["id"]
        target_revenuecat_app_user_id = None
        target_firebase_uid = me["firebase_uid"]

    await _delete_database_records(db_session, _Job())
    assert await db_session.scalar(select(User.id).where(User.id == me["id"])) is None
    assert await db_session.scalar(select(UserConsent.id).where(UserConsent.user_id == me["id"])) is None


def test_privacy_routing_survives_the_structured_output_fallback(monkeypatch):
    payload = {"provider": {"require_parameters": True, "data_collection": "deny"}}
    monkeypatch.setattr(settings, "AI_DATA_COLLECTION", "deny")
    OpenRouterProvider._set_routing(payload)
    assert payload["provider"] == {"data_collection": "deny"}
    monkeypatch.setattr(settings, "AI_DATA_COLLECTION", "allow")
    OpenRouterProvider._set_routing(payload)
    assert "provider" not in payload
