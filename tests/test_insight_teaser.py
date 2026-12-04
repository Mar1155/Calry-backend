import datetime as dt
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, or_, select
from test_proactive_insights import NOW, TODAY, FakeVerbalizer, _logged_week, _persisted_insight

from app.core import experiments as experiments_module
from app.core.experiments import FREE_INSIGHTS, Experiment
from app.models.insight import ProactiveInsight
from app.models.user import User
from app.proactive_insights.candidates import ProactiveTrigger
from app.proactive_insights.service import ProactiveInsightService
from app.services.insight_teaser import (
    FREE_WEEKLY_INSIGHT_CAP,
    LOCKED_NOTIFICATION_STATUS,
    free_weekly_report_allowed,
    require_weekly_report_access,
    unlocked_insight_ids,
    week_start,
)


def _schedule(*variants: tuple[str, int]) -> dict[str, Experiment]:
    return {
        FREE_INSIGHTS: Experiment(
            key=FREE_INSIGHTS,
            variants=variants,
            starts_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
            new_users_only=False,
        )
    }


@pytest.fixture(autouse=True)
def _nothing_launched(monkeypatch):
    """These tests cover the A/B path; launched features have their own suite."""
    monkeypatch.setattr(experiments_module, "LAUNCHED", frozenset())


@pytest.fixture(autouse=True)
async def _drop_teaser_insights(db_session):
    """Other suites count insights across the shared test database."""
    yield
    await db_session.rollback()
    teaser_users = select(User.id).where(
        or_(User.email.like("teaser-%"), User.firebase_uid.like("%insight_teaser%"))
    )
    await db_session.execute(delete(ProactiveInsight).where(ProactiveInsight.user_id.in_(teaser_users)))
    await db_session.commit()


@pytest.fixture
def teaser_arm(monkeypatch):
    monkeypatch.setattr(experiments_module, "EXPERIMENTS", _schedule(("treatment", 1)))


@pytest.fixture
def control_arm(monkeypatch):
    monkeypatch.setattr(experiments_module, "EXPERIMENTS", _schedule(("control", 1)))


async def _free_user(db) -> User:
    token = uuid4().hex
    user = User(
        firebase_uid=f"teaser-{token}", email=f"teaser-{token}@example.com", daily_calorie_goal=2000, is_premium=False,
        growth_client_seen_at=NOW,
    )
    db.add(user)
    await db.flush()
    return user


def _insight(user_id: int, suffix: str, created_at: dt.datetime) -> ProactiveInsight:
    insight = _persisted_insight(user_id, suffix=f"{suffix}_{uuid4().hex[:8]}", dedup_key=f"teaser-{uuid4().hex}", created_at=created_at)
    return insight


def test_week_starts_monday_utc():
    assert week_start(NOW) == dt.datetime(2026, 8, 10, tzinfo=dt.UTC)
    assert week_start(dt.datetime(2026, 8, 16, 23, 59, tzinfo=dt.UTC)) == dt.datetime(2026, 8, 10, tzinfo=dt.UTC)


@pytest.mark.asyncio
async def test_first_insight_of_each_week_is_the_unlocked_one(db_session):
    user = await _free_user(db_session)
    first = _insight(user.id, "first", NOW)
    later = _insight(user.id, "later", NOW + dt.timedelta(hours=3))
    next_week = _insight(user.id, "next", NOW + dt.timedelta(days=7))
    db_session.add_all([later, next_week, first])
    await db_session.flush()

    assert await unlocked_insight_ids(db_session, user.id) == {first.id, next_week.id}


@pytest.mark.asyncio
async def test_teaser_arm_gets_locked_insights_without_push_and_a_weekly_cap(db_session, teaser_arm):
    user = await _free_user(db_session)
    await _logged_week(db_session, user)
    earlier = _insight(user.id, "earlier", NOW - dt.timedelta(hours=1))
    earlier.type = "unrelated_earlier_type"
    db_session.add(earlier)
    await db_session.flush()

    event = await ProactiveInsightService.stage_event(
        db_session, user_id=user.id, trigger=ProactiveTrigger.DAILY.value,
        affected_date=TODAY, source_versions={}, discriminator=TODAY.isoformat(),
    )
    result = await ProactiveInsightService(db_session, verbalizer=FakeVerbalizer()).process_event(event.event_id, today=TODAY, now=NOW)
    assert result["status"] == "completed"

    rows = list((await db_session.scalars(select(ProactiveInsight).where(ProactiveInsight.user_id == user.id))).all())
    generated = [row for row in rows if "earlier" not in row.id]
    assert generated, "the teaser arm should still receive insights"
    assert len(rows) <= FREE_WEEKLY_INSIGHT_CAP
    assert all(row.notification_status == LOCKED_NOTIFICATION_STATUS for row in generated)


@pytest.mark.asyncio
async def test_control_arm_free_user_gets_no_insights(db_session, control_arm):
    user = await _free_user(db_session)
    await _logged_week(db_session, user)
    event = await ProactiveInsightService.stage_event(
        db_session, user_id=user.id, trigger=ProactiveTrigger.DAILY.value,
        affected_date=TODAY, source_versions={}, discriminator=TODAY.isoformat(),
    )
    result = await ProactiveInsightService(db_session, verbalizer=FakeVerbalizer()).process_event(event.event_id, today=TODAY, now=NOW)
    assert result == {"status": "completed", "persisted": 0}


@pytest.mark.asyncio
async def test_periodic_staging_includes_teaser_arm_only(db_session, teaser_arm, monkeypatch):
    user = await _free_user(db_session)
    assert user.id in {u.id for u in await ProactiveInsightService(db_session)._insight_users()}
    monkeypatch.setattr(experiments_module, "EXPERIMENTS", {})
    assert user.id not in {u.id for u in await ProactiveInsightService(db_session)._insight_users()}


@pytest.mark.asyncio
async def test_diary_api_shows_teasers_locked(client, db_session, teaser_arm):
    headers = {"Authorization": "Bearer mock_token_insight_teaser", "X-Client-Features": "growth_v1"}
    user_id = (await client.get("/api/v1/users/me", headers=headers)).json()["id"]
    now = dt.datetime.now(dt.UTC)
    first = _insight(user_id, "api_first", now - dt.timedelta(minutes=10))
    locked = _insight(user_id, "api_locked", now - dt.timedelta(minutes=5))
    if week_start(first.created_at) != week_start(locked.created_at):
        first.created_at = locked.created_at - dt.timedelta(seconds=1)
    db_session.add_all([first, locked])
    await db_session.commit()

    diary = (await client.get("/api/v1/insights/diary", headers=headers)).json()
    by_id = {entry["id"]: entry for entry in diary}
    assert by_id[first.id]["locked"] is False and by_id[first.id]["body"]
    assert by_id[locked.id]["locked"] is True
    assert by_id[locked.id]["body"] == "" and by_id[locked.id]["evidence_json"] == {}
    assert by_id[locked.id]["title"]

    assert (await client.get(f"/api/v1/insights/diary/{first.id}", headers=headers)).status_code == 200
    assert (await client.get(f"/api/v1/insights/diary/{locked.id}", headers=headers)).status_code == 403
    feedback = await client.patch(f"/api/v1/insights/diary/{locked.id}/feedback", json={"helpful": True}, headers=headers)
    assert feedback.status_code == 403
    read = await client.patch(f"/api/v1/insights/diary/{locked.id}/read", headers=headers)
    assert read.status_code == 200 and read.json()["body"] == ""


@pytest.mark.asyncio
async def test_diary_stays_pro_only_outside_the_teaser_arm(client, control_arm):
    headers = {"Authorization": "Bearer mock_token_insight_teaser_control"}
    await client.get("/api/v1/users/me", headers=headers)
    assert (await client.get("/api/v1/insights/diary", headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_one_free_weekly_report_readable_all_week(db_session, teaser_arm):
    user = await _free_user(db_session)
    assert await free_weekly_report_allowed(db_session, user, now=NOW) is True
    assert await free_weekly_report_allowed(db_session, user, now=NOW + dt.timedelta(days=4)) is True
    assert await free_weekly_report_allowed(db_session, user, now=NOW + dt.timedelta(days=7)) is False


@pytest.mark.asyncio
async def test_weekly_report_stays_locked_outside_the_teaser_arm(db_session, control_arm):
    user = await _free_user(db_session)
    assert await free_weekly_report_allowed(db_session, user, now=NOW) is False
    with pytest.raises(HTTPException) as exc:
        await require_weekly_report_access(user, db_session)
    assert exc.value.status_code == 403
    assert exc.value.detail["feature"] == "weekly_report"
