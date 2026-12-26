"""Reporting periods, the overview and the browsable user list."""

import datetime as dt
import uuid
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, select

from app.models.admin import AdminAuditLog, UserDeletionJob
from app.models.app_feedback import AppFeedback
from app.models.inference import AIInferenceLog
from app.models.meal import Meal
from app.models.onboarding_event import OnboardingEvent
from app.models.promo_code import PromoCode
from app.models.push_device import PushDevice
from app.models.revenuecat_event import RevenueCatEvent
from app.models.user import User
from app.services.reporting_window import resolve_window

ROME = ZoneInfo("Europe/Rome")
HEADERS = {"Authorization": "Bearer mock_token_admin_operator"}


def _rome(*args: int) -> dt.datetime:
    return dt.datetime(*args, tzinfo=ROME).astimezone(dt.UTC)


# ---- periods -----------------------------------------------------------------


def test_today_runs_from_local_midnight_to_the_next():
    # 00:30 in Rome is still the previous day in UTC.
    window = resolve_window("today", _rome(2026, 12, 26, 0, 30))
    assert window.starts_at == _rome(2026, 12, 26)
    assert window.ends_at == _rome(2026, 12, 27)
    assert window.granularity == "hour"
    assert len(window.buckets()) == 24


def test_today_is_compared_with_yesterday_until_the_same_time():
    window = resolve_window("today", _rome(2026, 12, 26, 15, 45))
    assert window.previous_starts_at == _rome(2026, 12, 25)
    assert window.previous_ends_at == _rome(2026, 12, 25, 15, 45)


def test_yesterday_is_a_whole_day_and_excludes_today():
    window = resolve_window("yesterday", _rome(2026, 12, 26, 15, 45))
    assert (window.starts_at, window.ends_at) == (_rome(2026, 12, 25), _rome(2026, 12, 26))
    assert (window.previous_starts_at, window.previous_ends_at) == (_rome(2026, 12, 24), _rome(2026, 12, 25))


def test_24h_rolls_with_the_clock():
    now = _rome(2026, 12, 26, 15, 45)
    window = resolve_window("24h", now)
    assert window.starts_at == now - dt.timedelta(hours=24)
    assert window.ends_at == now


def test_multi_day_periods_are_calendar_days_including_today():
    window = resolve_window("7d", _rome(2026, 12, 26, 9, 0))
    assert window.starts_at == _rome(2026, 12, 20)
    assert window.previous_starts_at == _rome(2026, 12, 13)
    assert window.previous_ends_at == _rome(2026, 12, 19, 9, 0)
    assert len(window.buckets()) == 7


@pytest.mark.parametrize(("day", "hours"), [((2026, 3, 29), 23), ((2026, 10, 25), 25)])
def test_clock_changes_keep_days_whole(day, hours):
    window = resolve_window("today", _rome(*day, 12, 0))
    assert len(window.buckets()) == hours
    weekly = resolve_window("7d", _rome(*day, 12, 0))
    assert len(weekly.buckets()) == 7
    assert weekly.bucket_start(_rome(*day, 23, 59)) == _rome(*day)


# ---- endpoints ---------------------------------------------------------------


@pytest.fixture
async def people(db_session):
    """Three sign-ups today (paid trial, one meal, nothing yet) and one from yesterday."""
    window = resolve_window("today")
    now = window.now
    suffix = uuid.uuid4().hex[:8]
    journey = uuid.uuid4().hex

    def person(label: str, created_at: dt.datetime, **fields) -> User:
        user = User(
            firebase_uid=f"{label}-{suffix}", email=f"{label}-{suffix}@example.com", created_at=created_at, **fields
        )
        db_session.add(user)
        return user

    trial = person(
        "trial",
        now,
        onboarding_completed_at=now,
        onboarding_journey_id=journey,
        is_premium=True,
        premium_store="app_store",
        premium_expires_at=now + dt.timedelta(days=3),
    )
    eater = person("eater", now, onboarding_completed_at=now)
    idle = person("idle", now)
    old = person("old", window.starts_at - dt.timedelta(minutes=1), onboarding_completed_at=now)
    await db_session.flush()

    for user in (eater, old):
        db_session.add(
            Meal(
                user_id=user.id,
                source_type="text",
                original_input="pasta",
                confirmed_at=now,
                local_date=now.date(),
            )
        )
    db_session.add_all(
        [
            OnboardingEvent(
                event_id=uuid.uuid4().hex,
                journey_id=journey,
                event_name="step_viewed",
                step="welcome",
                locale="it",
                platform="ios",
                occurred_at=now,
                received_at=now,
            ),
            PushDevice(user_id=eater.id, token=uuid.uuid4().hex, platform="android"),
            AppFeedback(user_id=eater.id, category="problem", message="It crashed"),
            AIInferenceLog(
                user_id=eater.id,
                provider="openrouter",
                model_name="m",
                prompt_version="v1",
                input_type="text",
                raw_input="pasta",
                latency_ms=10,
                success=False,
            ),
            RevenueCatEvent(
                event_id=uuid.uuid4().hex,
                event_type="INITIAL_PURCHASE",
                app_user_id=trial.firebase_uid,
                environment="PRODUCTION",
                processing_status="processed",
                received_at=now,
                payload={
                    "event": {
                        "period_type": "TRIAL",
                        "store": "APP_STORE",
                        "price": 0,
                        "purchased_at_ms": int(now.timestamp() * 1000) - 1,
                        "expiration_at_ms": int((now + dt.timedelta(days=3)).timestamp() * 1000),
                        "original_transaction_id": f"otx-{suffix}",
                    }
                },
            ),
        ]
    )
    await db_session.flush()
    return {"trial": trial, "eater": eater, "idle": idle, "old": old}


@pytest.mark.asyncio
async def test_overview_defaults_to_today_and_returns_no_identifiers(client, people):
    response = await client.get("/api/v1/admin/overview", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()

    assert body["window"]["period"] == "today"
    assert body["window"]["timezone"] == "Europe/Rome"
    assert body["metrics"]["signups"]["value"] >= 3
    assert body["metrics"]["scans_failed"]["value"] >= 1
    assert body["metrics"]["trial_starts"]["value"] >= 1
    assert body["funnel"]["upgraded"] >= 1
    assert body["funnel"]["first_meal"] >= 1
    assert body["funnel"]["opened"] >= 1
    assert body["attention"]["reported_problems"] >= 1
    # Charts and headline numbers must agree.
    assert sum(point["signups"] for point in body["series"]) == body["metrics"]["signups"]["value"]
    assert sum(point["meals"] for point in body["series"]) == body["metrics"]["meals"]["value"]
    assert "@example.com" not in response.text
    assert people["trial"].firebase_uid not in response.text


@pytest.mark.asyncio
async def test_user_list_shows_who_signed_up_today_and_how_far_they_got(client, db_session, people):
    response = await client.get("/api/v1/admin/users", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    listed = {item["id"]: item for item in body["results"]}

    assert people["old"].id not in listed
    trial, eater, idle = (listed[people[key].id] for key in ("trial", "eater", "idle"))
    assert (trial["plan"], trial["platform"]) == ("trial", "ios")
    assert (eater["plan"], eater["platform"], eater["meals_logged"]) == ("free", "android", 1)
    assert (idle["meals_logged"], idle["first_meal_at"], idle["platform"]) == (0, None, None)
    assert body["counts"]["all"] == body["total"]
    assert body["counts"]["logged_meal"] + body["counts"]["no_meal"] == body["counts"]["all"]

    await db_session.flush()
    audit = await db_session.scalar(
        select(AdminAuditLog).where(AdminAuditLog.action == "user_list_viewed").order_by(AdminAuditLog.timestamp.desc())
    )
    assert audit.metadata_json["period"] == "today"


@pytest.mark.asyncio
async def test_user_list_filters_by_state_and_can_list_everyone(client, people):
    no_meal = await client.get("/api/v1/admin/users?state=no_meal", headers=HEADERS)
    ids = {item["id"] for item in no_meal.json()["results"]}
    assert people["idle"].id in ids
    assert people["eater"].id not in ids

    everyone = await client.get("/api/v1/admin/users?everyone=true&limit=100", headers=HEADERS)
    assert everyone.json()["window"] is None
    assert people["old"].id in {item["id"] for item in everyone.json()["results"]}

    page = await client.get("/api/v1/admin/users?limit=1&offset=1", headers=HEADERS)
    assert len(page.json()["results"]) == 1
    assert page.json()["total"] >= 3


@pytest.mark.asyncio
async def test_user_list_query_count_does_not_grow_with_the_page(client, db_session, test_engine, people):
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_):
        statements.append(statement)

    async def queries(limit: int) -> int:
        statements.clear()
        response = await client.get(f"/api/v1/admin/users?limit={limit}", headers=HEADERS)
        assert response.status_code == 200
        return sum(1 for statement in statements if statement.lstrip().upper().startswith("SELECT"))

    event.listen(test_engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await queries(3) <= await queries(1) + 2
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.asyncio
async def test_promo_codes_and_deletion_jobs_can_be_browsed(client, db_session):
    suffix = uuid.uuid4().hex
    db_session.add(
        PromoCode(code_digest=f"{suffix}{suffix}", code_hint="CALR…ZZZZ", grant_duration="monthly", redemption_count=2)
    )
    db_session.add(
        UserDeletionJob(
            target_user_id=1,
            target_email="[erased]",
            target_firebase_uid=f"erased:{suffix}",
            requested_by_admin_uid="admin",
            reason="admin_requested_deletion",
            idempotency_key=suffix,
            preview_snapshot_json={},
            status="completed",
        )
    )
    await db_session.flush()

    codes = await client.get("/api/v1/admin/promo-codes", headers=HEADERS)
    assert codes.status_code == 200
    assert any(code["code_hint"] == "CALR…ZZZZ" and code["redemption_count"] == 2 for code in codes.json()["results"])
    assert suffix not in codes.text

    jobs = await client.get("/api/v1/admin/deletion-jobs", headers=HEADERS)
    assert jobs.status_code == 200
    assert jobs.json()["total"] >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["overview", "users", "promo-codes", "deletion-jobs"])
async def test_new_endpoints_require_admin(client, path):
    response = await client.get(f"/api/v1/admin/{path}", headers={"Authorization": "Bearer mock_token_regular_user"})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_unknown_period_is_rejected(client):
    response = await client.get("/api/v1/admin/overview?period=forever", headers=HEADERS)
    assert response.status_code == 422
