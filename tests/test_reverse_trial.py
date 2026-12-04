import datetime as dt
import uuid

import pytest
from sqlalchemy import select

from app.core import experiments as experiments_module
from app.core.experiments import REVERSE_TRIAL, Experiment
from app.models.insight import NotificationDelivery
from app.models.push_device import PushDevice
from app.models.user import User
from app.services import reverse_trial
from app.services.reverse_trial import (
    TYPE_REVERSE_TRIAL_ENDING,
    ReverseTrialEndingPolicy,
    grant_reverse_trial,
    wants_reverse_trial,
)

NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.UTC)
EXPIRES = NOW + dt.timedelta(days=3)


@pytest.fixture(autouse=True)
def _nothing_launched(monkeypatch):
    """These tests cover the A/B path; launched features have their own suite."""
    monkeypatch.setattr(experiments_module, "LAUNCHED", frozenset())


def _iso(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeRevenueCat:
    is_configured = True

    def __init__(self, *, already_premium: bool = False):
        self.already_premium = already_premium
        self.grants: list[tuple[str, str, str]] = []

    async def get_subscriber(self, app_user_id: str) -> dict:
        if not self.already_premium:
            return {"subscriber": {"entitlements": {}}}
        return {
            "subscriber": {
                "entitlements": {"pro_subscription": {"expires_date": _iso(EXPIRES + dt.timedelta(days=360)), "product_identifier": "pro_yearly"}},
                "subscriptions": {"pro_yearly": {"store": "app_store"}},
            }
        }

    async def grant_promotional_entitlement(self, app_user_id, entitlement_id, *, duration):
        self.grants.append((app_user_id, entitlement_id, duration))
        return {
            "subscriber": {
                "entitlements": {
                    entitlement_id: {"expires_date": _iso(EXPIRES), "product_identifier": "rc_promo_pro_three_day"}
                }
            }
        }


@pytest.fixture
def treatment_only(monkeypatch):
    monkeypatch.setattr(
        experiments_module,
        "EXPERIMENTS",
        {
            REVERSE_TRIAL: Experiment(
                key=REVERSE_TRIAL,
                variants=(("treatment", 1),),
                starts_at=NOW - dt.timedelta(days=1),
            )
        },
    )


async def _user(db_session, *, completed=NOW, offer_status="pending") -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        firebase_uid=f"rt-{suffix}",
        email=f"rt-{suffix}@example.com",
        onboarding_status="completed",
        onboarding_completed_at=completed,
        onboarding_offer_status=offer_status,
        onboarding_journey_id=uuid.uuid4().hex,
        locale="it",
    )
    db_session.add(user)
    await db_session.flush()
    return user


@pytest.mark.asyncio
async def test_no_trial_without_a_running_experiment(db_session):
    user = await _user(db_session)
    assert wants_reverse_trial(user, "closed") is False


@pytest.mark.asyncio
async def test_treatment_gets_one_grant_and_an_ending_notice(db_session, treatment_only):
    user = await _user(db_session)
    db_session.add(PushDevice(user_id=user.id, token=f"tok-{user.id}", platform="ios", created_at=NOW, last_seen_at=NOW))
    await db_session.flush()
    client = FakeRevenueCat()

    assert await grant_reverse_trial(db_session, user, paywall_result="closed", revenuecat_client=client, now=NOW) == "granted"
    assert client.grants == [(user.firebase_uid, "pro_subscription", "three_day")]
    assert user.is_premium is True
    assert user.premium_store == "promotional"
    assert user.reverse_trial_expires_at.replace(tzinfo=dt.UTC) == EXPIRES

    delivery = await db_session.scalar(
        select(NotificationDelivery).where(NotificationDelivery.idempotency_key == f"{TYPE_REVERSE_TRIAL_ENDING}:{user.id}")
    )
    assert delivery is not None
    assert delivery.category == "account"
    assert delivery.title == "Il tuo Pro gratuito finisce domani"
    assert delivery.scheduled_for.replace(tzinfo=dt.UTC) >= EXPIRES - dt.timedelta(hours=24)

    # Idempotent: a second handling never grants again.
    assert await grant_reverse_trial(db_session, user, paywall_result="closed", revenuecat_client=client, now=NOW) == "not_eligible"
    assert len(client.grants) == 1


@pytest.mark.asyncio
async def test_buyers_and_existing_subscribers_never_get_a_trial(db_session, treatment_only):
    buyer = await _user(db_session)
    client = FakeRevenueCat()
    assert await grant_reverse_trial(db_session, buyer, paywall_result="purchased", revenuecat_client=client, now=NOW) == "not_eligible"

    late_webhook = await _user(db_session)
    subscribed = FakeRevenueCat(already_premium=True)
    assert await grant_reverse_trial(db_session, late_webhook, paywall_result="skipped", revenuecat_client=subscribed, now=NOW) == "already_premium"
    assert client.grants == [] and subscribed.grants == []


@pytest.mark.asyncio
async def test_people_who_onboarded_before_the_experiment_are_not_enrolled(db_session, treatment_only):
    user = await _user(db_session, completed=NOW - dt.timedelta(days=5))
    assert wants_reverse_trial(user, "closed") is False


@pytest.mark.asyncio
async def test_ending_notice_is_suppressed_after_subscribing_or_expiry(db_session):
    user = await _user(db_session)
    policy = ReverseTrialEndingPolicy(db_session)
    user.reverse_trial_expires_at = EXPIRES
    user.premium_store = "promotional"
    assert await policy.state_reason(None, user, now=NOW) is None
    user.premium_store = "app_store"
    assert await policy.state_reason(None, user, now=NOW) == "already_subscribed"
    user.premium_store = "promotional"
    assert await policy.state_reason(None, user, now=EXPIRES + dt.timedelta(minutes=1)) == "stale"


@pytest.mark.asyncio
async def test_offer_handled_queues_the_grant_only_on_first_skip(client, db_session, treatment_only, monkeypatch):
    queued: list[tuple[int, str | None]] = []
    import app.api.v1.routes.onboarding as onboarding_routes

    monkeypatch.setattr(onboarding_routes, "enqueue_reverse_trial", lambda user_id, result: queued.append((user_id, result)))
    # Enrollment is by onboarding time; keep the mock user inside the window.
    monkeypatch.setattr(
        experiments_module,
        "EXPERIMENTS",
        {REVERSE_TRIAL: Experiment(key=REVERSE_TRIAL, variants=(("treatment", 1),), starts_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC))},
    )
    headers = {"Authorization": "Bearer mock_token_reverse_trial"}
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    user = await db_session.get(User, me["id"])
    user.onboarding_status = "completed"
    user.onboarding_completed_at = dt.datetime.now(dt.UTC)
    user.onboarding_offer_status = "pending"
    await db_session.flush()

    response = await client.post("/api/v1/onboarding/offer/handled", json={"paywall_result": "closed"}, headers=headers)
    assert response.status_code == 204
    again = await client.post("/api/v1/onboarding/offer/handled", json={"paywall_result": "closed"}, headers=headers)
    assert again.status_code == 204
    assert queued == [(user.id, "closed")]
    bad = await client.post("/api/v1/onboarding/offer/handled", json={"paywall_result": "maybe"}, headers=headers)
    assert bad.status_code == 422


def test_push_copy_exists_for_every_locale():
    from app.notifications.copy import _COPY, SUPPORTED_LOCALES

    for locale in SUPPORTED_LOCALES:
        assert "reverse_trial_ending.title" in _COPY[locale]
        assert "reverse_trial_ending.body" in _COPY[locale]


def test_schedule_parsing_rejects_unknown_keys_and_naive_times():
    with pytest.raises(ValueError):
        experiments_module.load_experiments('{"mystery_v1": {"starts_at": "2026-12-10T00:00:00Z"}}')
    with pytest.raises(ValueError):
        experiments_module.load_experiments('{"reverse_trial_v1": {"starts_at": "2026-12-10T00:00:00"}}')
    loaded = experiments_module.load_experiments(
        '{"quick_photo_v1": {"starts_at": "2026-12-10T00:00:00Z", "ends_at": "2027-01-10T00:00:00Z"}}'
    )
    assert loaded["quick_photo_v1"].new_users_only is False
    assert reverse_trial.ENDING_NOTICE == dt.timedelta(hours=24)
