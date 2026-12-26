import datetime as dt
import uuid

import pytest

from app.core import experiments as experiments_module
from app.core.experiments import Experiment, active_assignments, bucket_variant, variant_for
from app.models.meal import Meal
from app.models.onboarding_event import OnboardingEvent
from app.models.revenuecat_event import RevenueCatEvent
from app.models.user import User
from app.services.retention_metrics import CohortMember, compute_cohorts, week_start
from app.services.subscription_metrics import local_day, normalise_event

TODAY = dt.date(2026, 12, 3)  # Thursday
START = dt.date(2026, 10, 26)  # Monday, 38 days before TODAY
COMPLETED = dt.datetime(2026, 10, 26, 9, 0, tzinfo=dt.UTC)


def admin_headers() -> dict[str, str]:
    return {"Authorization": "Bearer mock_token_admin_operator"}


def _store(event_type: str, app_user_id: str, at: dt.datetime, *, period_type: str = "NORMAL", conversion=False):
    return normalise_event(
        row_id=1,
        event_type=event_type,
        app_user_id=app_user_id,
        environment="PRODUCTION",
        processing_status="processed",
        payload={
            "event": {
                "period_type": period_type,
                "store": "APP_STORE",
                "purchased_at_ms": int(at.timestamp() * 1000),
                "is_trial_conversion": conversion,
                "original_transaction_id": f"otx-{app_user_id}",
            }
        },
        received_at=at,
    )


def _member(user_id: int, *, start=START, completed=COMPLETED, variant=None) -> CohortMember:
    return CohortMember(
        user_id=user_id,
        start_day=start,
        completed_at=completed,
        purchase_ids=frozenset({f"uid-{user_id}"}),
        variant=variant,
    )


def test_cohort_retention_activation_and_conversion_windows():
    members = [_member(1), _member(2), _member(3)]
    active = {
        1: {START, START + dt.timedelta(days=1), START + dt.timedelta(days=2), START + dt.timedelta(days=7)},
        2: {START + dt.timedelta(days=30)},
        3: set(),
    }
    events = [
        _store("INITIAL_PURCHASE", "uid-1", COMPLETED + dt.timedelta(minutes=5), period_type="TRIAL"),
        _store("RENEWAL", "uid-1", COMPLETED + dt.timedelta(days=7), conversion=True),
        # Outside the 7-day trial window and the 30-day paid window.
        _store("INITIAL_PURCHASE", "uid-2", COMPLETED + dt.timedelta(days=31)),
    ]

    weekly, totals = compute_cohorts(members, active, events, today=TODAY)

    assert len(weekly) == 1 and weekly[0].week_start == START
    row = weekly[0]
    assert row.users == 3
    assert (row.retention[1].eligible, row.retention[1].hits) == (3, 1)
    assert (row.retention[7].eligible, row.retention[7].hits) == (3, 1)
    assert (row.retention[30].eligible, row.retention[30].hits) == (3, 1)
    assert (row.activated.eligible, row.activated.hits) == (3, 1)
    assert (row.trial_started.eligible, row.trial_started.hits) == (3, 1)
    assert (row.paid.eligible, row.paid.hits) == (3, 1)
    assert totals[0].users == 3 and totals[0].week_start is None


def test_young_cohorts_are_not_eligible_yet():
    yesterday = TODAY - dt.timedelta(days=1)
    member = _member(1, start=yesterday, completed=dt.datetime.combine(yesterday, dt.time(9), tzinfo=dt.UTC))
    weekly, _ = compute_cohorts([member], {1: {yesterday}}, [], today=TODAY)
    row = weekly[0]
    assert row.retention[1].eligible == 0
    assert row.retention[7].eligible == 0
    assert row.activated.eligible == 0
    assert row.paid.eligible == 0


def test_promotional_grants_never_count_as_conversion():
    promo = normalise_event(
        row_id=1,
        event_type="INITIAL_PURCHASE",
        app_user_id="uid-1",
        environment="PRODUCTION",
        processing_status="processed",
        payload={"event": {"store": "PROMOTIONAL", "period_type": "PROMOTIONAL"}},
        received_at=COMPLETED + dt.timedelta(hours=1),
    )
    weekly, _ = compute_cohorts([_member(1)], {}, [promo], today=TODAY)
    assert weekly[0].paid.hits == 0
    assert weekly[0].trial_started.hits == 0


def test_variants_split_rows_and_totals():
    weekly, totals = compute_cohorts(
        [_member(1, variant="treatment"), _member(2, variant="control"), _member(3, variant="control")],
        {},
        [],
        today=TODAY,
    )
    assert [(row.variant, row.users) for row in weekly] == [("control", 2), ("treatment", 1)]
    assert [(row.variant, row.users) for row in totals] == [("control", 2), ("treatment", 1)]


def test_experiment_assignment_is_stable_weighted_and_new_user_only():
    experiment = Experiment(
        key="reverse_trial_v1",
        variants=(("control", 1), ("treatment", 1)),
        starts_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
    )
    counts = {"control": 0, "treatment": 0}
    for user_id in range(1, 2001):
        counts[bucket_variant(experiment, user_id)] += 1
    assert 900 < counts["control"] < 1100
    assert bucket_variant(experiment, 42) == bucket_variant(experiment, 42)

    old = type("U", (), {"id": 7, "onboarding_completed_at": dt.datetime(2026, 11, 30, tzinfo=dt.UTC)})()
    new = type("U", (), {"id": 7, "onboarding_completed_at": dt.datetime(2026, 12, 2, tzinfo=dt.UTC)})()
    unfinished = type("U", (), {"id": 7, "onboarding_completed_at": None})()
    assert variant_for(experiment, old) is None
    assert variant_for(experiment, unfinished) is None
    assert variant_for(experiment, new) == bucket_variant(experiment, 7)
    stopped = Experiment(key="old", variants=(("a", 1),), starts_at=experiment.starts_at, active=False)
    assert active_assignments(new, {"reverse_trial_v1": experiment, "old": stopped}) == {
        "reverse_trial_v1": bucket_variant(experiment, 7)
    }


def test_experiment_rejects_invalid_configuration():
    with pytest.raises(ValueError):
        Experiment(key="x", variants=(("a", 0),), starts_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    with pytest.raises(ValueError):
        Experiment(key="x", variants=(("a", 1), ("a", 1)), starts_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    with pytest.raises(ValueError):
        Experiment(key="x", variants=(("a", 1),), starts_at=dt.datetime(2026, 1, 1))


@pytest.mark.asyncio
async def test_me_exposes_running_experiment_variants(client, monkeypatch):
    monkeypatch.setattr(experiments_module, "LAUNCHED", frozenset())
    monkeypatch.setattr(
        experiments_module,
        "EXPERIMENTS",
        {"all_users_v1": Experiment(key="all_users_v1", variants=(("on", 1),), starts_at=COMPLETED, new_users_only=False)},
    )
    response = await client.get("/api/v1/users/me", headers={"Authorization": "Bearer mock_token_experiment"})
    assert response.status_code == 200
    assert response.json()["experiments"] == {"all_users_v1": "on"}


@pytest.mark.asyncio
async def test_monetization_events_accept_source_and_are_grouped(client):
    now = dt.datetime.now(dt.UTC).isoformat()
    base = {"locale": "it", "platform": "ios", "occurred_at": now}
    events = [
        {**base, "event_id": uuid.uuid4().hex, "journey_id": "a" * 32, "event_name": "quota_exhausted", "source": "ai_quota"},
        {**base, "event_id": uuid.uuid4().hex, "journey_id": "a" * 32, "event_name": "upsell_viewed", "source": "ai_quota"},
        {**base, "event_id": uuid.uuid4().hex, "journey_id": "b" * 32, "event_name": "upsell_viewed", "source": "ai_quota"},
        {**base, "event_id": uuid.uuid4().hex, "journey_id": "b" * 32, "event_name": "paywall_closed", "step": "offer"},
        {**base, "event_id": uuid.uuid4().hex, "journey_id": "c" * 32, "event_name": "free_taste_used", "source": "menu_scan"},
    ]
    assert (await client.post("/api/v1/onboarding/events", json={"events": events})).status_code == 204
    bad = {**events[0], "event_id": uuid.uuid4().hex, "source": "Not Allowed!"}
    assert (await client.post("/api/v1/onboarding/events", json={"events": [bad]})).status_code == 422

    response = await client.get("/api/v1/admin/monetization-events?period=7d", headers=admin_headers())
    assert response.status_code == 200
    sources = {row["source"]: row["events"] for row in response.json()["sources"]}
    assert sources["ai_quota"] == {"quota_exhausted": 1, "upsell_viewed": 2}
    assert sources["onboarding_offer"] == {"paywall_closed": 1}
    assert sources["menu_scan"] == {"free_taste_used": 1}


@pytest.mark.asyncio
async def test_onboarding_funnel_ignores_feature_gate_paywalls(client, db_session):
    now = dt.datetime.now(dt.UTC)
    db_session.add(
        OnboardingEvent(
            event_id=uuid.uuid4().hex,
            journey_id=uuid.uuid4().hex,
            event_name="paywall_closed",
            step=None,
            source="history",
            locale="en",
            platform="ios",
            occurred_at=now,
            received_at=now,
        )
    )
    await db_session.flush()
    response = await client.get("/api/v1/admin/onboarding-funnel?period=28d", headers=admin_headers())
    stages = {stage["key"]: stage["journeys"] for stage in response.json()["stages"]}
    assert stages["paywall"] == 0


@pytest.mark.asyncio
async def test_retention_endpoint_is_aggregated(client, db_session, monkeypatch):
    now = dt.datetime.now(dt.UTC)
    # Far enough back that users created by other tests never share the cohort.
    completed = now - dt.timedelta(days=120)
    start_day = local_day(completed)
    suffix = uuid.uuid4().hex[:8]
    user = User(
        firebase_uid=f"ret-{suffix}",
        email=f"ret-{suffix}@example.com",
        onboarding_status="completed",
        onboarding_completed_at=completed,
        timezone="Europe/Rome",
    )
    db_session.add(user)
    await db_session.flush()
    for offset in (0, 1, 2, 7):
        db_session.add(
            Meal(
                user_id=user.id,
                source_type="text",
                original_input="synthetic",
                local_date=start_day + dt.timedelta(days=offset),
                confirmed_at=completed + dt.timedelta(days=offset),
            )
        )
    db_session.add(
        RevenueCatEvent(
            event_id=f"trial-{uuid.uuid4().hex}",
            event_type="INITIAL_PURCHASE",
            app_user_id=user.firebase_uid,
            environment="PRODUCTION",
            payload={"event": {"period_type": "TRIAL", "purchased_at_ms": int(completed.timestamp() * 1000) + 60_000}},
            processing_status="processed",
            received_at=completed + dt.timedelta(minutes=1),
        )
    )
    await db_session.flush()

    response = await client.get("/api/v1/admin/retention?weeks=26", headers=admin_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["experiment"] is None
    row = next(c for c in body["cohorts"] if c["week_start"] == week_start(start_day).isoformat())
    assert row["users"] == 1
    assert row["d1"] == {"eligible": 1, "hits": 1}
    assert row["d7"] == {"eligible": 1, "hits": 1}
    assert row["d30"] == {"eligible": 1, "hits": 0}
    assert row["activated"] == {"eligible": 1, "hits": 1}
    assert row["trial_started_7d"] == {"eligible": 1, "hits": 1}
    assert "email" not in response.text and user.firebase_uid not in response.text

    unknown = await client.get("/api/v1/admin/retention?experiment=nope", headers=admin_headers())
    assert unknown.status_code in (400, 422)

    monkeypatch.setattr(
        experiments_module,
        "EXPERIMENTS",
        {"split_v1": Experiment(key="split_v1", variants=(("control", 1), ("treatment", 1)), starts_at=completed - dt.timedelta(days=1))},
    )
    split = (await client.get("/api/v1/admin/retention?weeks=26&experiment=split_v1", headers=admin_headers())).json()
    assert split["variants"] == ["control", "treatment"]
    assert split["available_experiments"] == ["split_v1"]
    assert {row["variant"] for row in split["totals"]} <= {"control", "treatment"}
    assert sum(row["users"] for row in split["totals"]) >= 1
