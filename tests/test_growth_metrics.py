import datetime as dt
import uuid

import pytest

from app.models.revenuecat_event import RevenueCatEvent
from app.models.user import User
from app.services.subscription_metrics import compute_store_metrics, normalise_event

NOW = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)
DAY_MS = 86_400_000


def _ms(value: dt.datetime) -> int:
    return int(value.timestamp() * 1000)


def _event(
    event_type: str,
    *,
    app_user_id: str = "firebase-a",
    environment: str = "PRODUCTION",
    status: str = "processed",
    period_type: str = "NORMAL",
    store: str = "APP_STORE",
    price: float = 0.0,
    purchased_at: dt.datetime | None = None,
    expires_in_days: float | None = 30,
    original_transaction_id: str = "otx-a",
    is_trial_conversion: bool = False,
    row_id: int = 0,
):
    purchased = purchased_at or NOW - dt.timedelta(days=1)
    payload = {
        "event": {
            "type": event_type,
            "app_user_id": app_user_id,
            "original_app_user_id": app_user_id,
            "period_type": period_type,
            "store": store,
            "price": price,
            "tax_percentage": 0.1,
            "commission_percentage": 0.15,
            "product_id": "calry_pro_monthly",
            "purchased_at_ms": _ms(purchased),
            "event_timestamp_ms": _ms(purchased),
            "expiration_at_ms": _ms(purchased) + int(expires_in_days * DAY_MS) if expires_in_days else None,
            "original_transaction_id": original_transaction_id,
            "is_trial_conversion": is_trial_conversion,
        }
    }
    return normalise_event(
        row_id=row_id,
        event_type=event_type,
        app_user_id=app_user_id,
        environment=environment,
        processing_status=status,
        payload=payload,
        received_at=purchased,
    )


def test_excludes_sandbox_internal_probes_and_test_events():
    assert _event("INITIAL_PURCHASE", environment="SANDBOX") is None
    assert _event("INITIAL_PURCHASE", app_user_id="probe_entitlement_test_999") is None
    assert _event("TEST") is None
    assert _event("INITIAL_PURCHASE") is not None


def test_trial_conversion_counts_as_paid_with_mrr_and_revenue():
    events = [
        _event(
            "INITIAL_PURCHASE",
            period_type="TRIAL",
            purchased_at=NOW - dt.timedelta(days=10),
            expires_in_days=7,
            row_id=1,
        ),
        _event(
            "RENEWAL",
            price=6.99,
            purchased_at=NOW - dt.timedelta(days=3),
            expires_in_days=30.4375,
            is_trial_conversion=True,
            row_id=2,
        ),
    ]
    metrics = compute_store_metrics(events, now=NOW, starts_at=NOW - dt.timedelta(days=30))

    assert metrics.trial_starts == 1
    assert metrics.trial_conversions == 1
    assert metrics.new_paid == 1
    assert metrics.active_trials == 0
    assert metrics.active_paid == 1
    assert metrics.mrr_usd == pytest.approx(6.99)
    assert metrics.revenue_usd == pytest.approx(6.99)
    assert metrics.proceeds_usd == pytest.approx(6.99 * 0.9 * 0.85)


def test_cancelled_trial_stays_active_until_expiry_then_counts_as_expired():
    trial = _event("INITIAL_PURCHASE", period_type="TRIAL", expires_in_days=7, row_id=1)
    cancellation = _event("CANCELLATION", period_type="TRIAL", expires_in_days=7, row_id=2)
    active = compute_store_metrics([trial, cancellation], now=NOW, starts_at=NOW - dt.timedelta(days=30))
    assert active.active_trials == 1

    expiration = _event(
        "EXPIRATION",
        period_type="TRIAL",
        purchased_at=NOW - dt.timedelta(hours=1),
        expires_in_days=None,
        row_id=3,
    )
    ended = compute_store_metrics([trial, cancellation, expiration], now=NOW, starts_at=NOW - dt.timedelta(days=30))
    assert ended.active_trials == 0
    assert ended.trials_expired == 1


def test_promotional_grants_are_never_revenue_or_subscriptions():
    promo = _event("NON_RENEWING_PURCHASE", period_type="PROMOTIONAL", store="PROMOTIONAL", expires_in_days=365)
    metrics = compute_store_metrics([promo], now=NOW, starts_at=NOW - dt.timedelta(days=30))
    assert metrics.active_paid == 0
    assert metrics.revenue_usd == 0
    assert metrics.new_paid == 0


def test_refund_is_subtracted_and_unlinked_events_are_reported():
    purchase = _event("INITIAL_PURCHASE", price=59.99, expires_in_days=365, row_id=1)
    refund = _event(
        "CANCELLATION",
        price=-59.99,
        purchased_at=NOW - dt.timedelta(hours=2),
        expires_in_days=None,
        row_id=2,
    )
    anonymous_trial = _event(
        "INITIAL_PURCHASE",
        app_user_id="$RCAnonymousID:abc",
        status="user_not_found",
        period_type="TRIAL",
        original_transaction_id="otx-anon",
        expires_in_days=3,
        row_id=3,
    )
    metrics = compute_store_metrics(
        [purchase, refund, anonymous_trial], now=NOW, starts_at=NOW - dt.timedelta(days=30)
    )
    assert metrics.revenue_usd == pytest.approx(0)
    assert metrics.refunds_usd == pytest.approx(59.99)
    assert metrics.active_paid == 0
    assert metrics.active_trials == 1
    assert metrics.unlinked_events == 1


@pytest.mark.asyncio
async def test_growth_metrics_endpoint_counts_registered_users_not_sdk_customers(client, db_session):
    now = dt.datetime.now(dt.UTC)
    suffix = uuid.uuid4().hex[:8]
    db_session.add(User(firebase_uid=f"growth-{suffix}", email=f"growth-{suffix}@example.com"))
    db_session.add(
        RevenueCatEvent(
            event_id=f"growth-{uuid.uuid4().hex}",
            event_type="INITIAL_PURCHASE",
            app_user_id=f"$RCAnonymousID:{suffix}",
            environment="PRODUCTION",
            payload={
                "event": {
                    "period_type": "TRIAL",
                    "store": "APP_STORE",
                    "price": 0,
                    "purchased_at_ms": _ms(now - dt.timedelta(minutes=5)),
                    "expiration_at_ms": _ms(now + dt.timedelta(days=3)),
                    "original_transaction_id": f"otx-{suffix}",
                }
            },
            processing_status="user_not_found",
            received_at=now,
        )
    )
    await db_session.flush()

    response = await client.get("/api/v1/admin/growth-metrics?period=7d", headers={"Authorization": "Bearer mock_token_admin_operator"})

    assert response.status_code == 200
    body = response.json()
    assert body["window"]["period"] == "7d"
    assert len(body["series"]) == 7
    assert body["users"]["new"] >= 1
    assert sum(day["new_users"] for day in body["series"]) == body["users"]["new"]
    assert body["subscriptions"]["active_trials"] >= 1
    assert body["subscriptions"]["unlinked_store_events"] >= 1
    assert "firebase_uid" not in str(body)
    assert f"growth-{suffix}" not in str(body)


@pytest.mark.asyncio
async def test_growth_metrics_requires_admin(client):
    response = await client.get("/api/v1/admin/growth-metrics?period=7d", headers={"Authorization": "Bearer mock_token"})
    assert response.status_code in {401, 403}
