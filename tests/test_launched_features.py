"""Growth features on for everyone, while older app builds keep today's behaviour."""

import datetime as dt
from uuid import uuid4

import pytest

from app.core import experiments as experiments_module
from app.core.config import Settings
from app.core.experiments import (
    FREE_INSIGHTS,
    QUICK_PHOTO,
    REVERSE_TRIAL,
    is_treatment,
    load_launched,
    supports_growth_features,
)
from app.models.user import User
from app.proactive_insights.service import ProactiveInsightService
from app.services.insight_teaser import in_free_insights
from app.services.reverse_trial import wants_reverse_trial

ALL = frozenset({REVERSE_TRIAL, FREE_INSIGHTS, QUICK_PHOTO})


class _Request:
    def __init__(self, headers: dict[str, str]):
        self.headers = headers


@pytest.fixture
def launched(monkeypatch):
    monkeypatch.setattr(experiments_module, "LAUNCHED", ALL)
    monkeypatch.setattr(experiments_module, "EXPERIMENTS", {})


async def _free_user(db, *, new_app: bool) -> User:
    token = uuid4().hex
    user = User(
        firebase_uid=f"launch-{token}",
        email=f"launch-{token}@example.com",
        daily_calorie_goal=2000,
        is_premium=False,
        onboarding_offer_status="pending",
        growth_client_seen_at=dt.datetime.now(dt.UTC) if new_app else None,
    )
    db.add(user)
    await db.flush()
    return user


def test_free_pro_days_are_off_by_default():
    defaults = load_launched(Settings.model_fields["LAUNCHED_FEATURES"].default)
    assert defaults == {FREE_INSIGHTS, QUICK_PHOTO}
    assert REVERSE_TRIAL not in defaults


def test_default_launch_list_is_valid_and_unknown_keys_fail():
    assert load_launched("reverse_trial_v1, free_insights_v1,quick_photo_v1") == ALL
    assert load_launched("") == frozenset()
    with pytest.raises(ValueError):
        load_launched("not_a_feature")


def test_the_client_header_announces_support():
    assert supports_growth_features(_Request({"X-Client-Features": "growth_v1"}))
    assert supports_growth_features(_Request({"X-Client-Features": "other, growth_v1"}))
    assert not supports_growth_features(_Request({}))


@pytest.mark.asyncio
async def test_everyone_on_the_new_app_gets_the_features(db_session, launched):
    user = await _free_user(db_session, new_app=True)
    assert all(is_treatment(user, key) for key in ALL)
    assert user.experiments == dict.fromkeys(sorted(ALL), "treatment")
    assert in_free_insights(user)
    assert wants_reverse_trial(user, "closed")
    assert user.id in {u.id for u in await ProactiveInsightService(db_session)._insight_users()}


@pytest.mark.asyncio
async def test_older_app_builds_keep_todays_behaviour(db_session, launched):
    user = await _free_user(db_session, new_app=False)
    assert not in_free_insights(user)
    # Older builds send no paywall result: no silent trial.
    assert not wants_reverse_trial(user, None)
    assert user.id not in {u.id for u in await ProactiveInsightService(db_session)._insight_users()}


@pytest.mark.asyncio
async def test_switching_everything_off(db_session, monkeypatch):
    monkeypatch.setattr(experiments_module, "LAUNCHED", frozenset())
    monkeypatch.setattr(experiments_module, "EXPERIMENTS", {})
    user = await _free_user(db_session, new_app=True)
    assert user.experiments == {}
    assert not in_free_insights(user)
    assert not wants_reverse_trial(user, "closed")


@pytest.mark.asyncio
async def test_me_marks_the_new_app_and_old_requests_do_not(client, db_session, launched):
    old = {"Authorization": "Bearer mock_token_launch_old"}
    new = {"Authorization": "Bearer mock_token_launch_new", "X-Client-Features": "growth_v1"}
    old_id = (await client.get("/api/v1/users/me", headers=old)).json()["id"]
    body = (await client.get("/api/v1/users/me", headers=new)).json()
    assert body["experiments"][FREE_INSIGHTS] == "treatment"

    assert (await db_session.get(User, old_id)).growth_client_seen_at is None
    assert (await db_session.get(User, body["id"])).growth_client_seen_at is not None
    # The old build still gets the Pro-only diary answer it understands.
    assert (await client.get("/api/v1/insights/diary", headers=old)).status_code == 403
    assert (await client.get("/api/v1/insights/diary", headers=new)).status_code == 200
