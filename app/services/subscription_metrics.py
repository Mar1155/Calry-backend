"""Subscription and growth metrics computed from first-party data only.

RevenueCat's dashboard counts every SDK app_user_id as a "customer", including
anonymous ``$RCAnonymousID`` users created on first launch before sign-up, so
its customer charts overstate real growth. These metrics count registered
accounts from ``users`` and derive subscription state from the production
webhook ledger (``revenuecat_events``), excluding sandbox, internal probes and
promotional grants from revenue.

The computation is pure Python over already-loaded rows so it behaves the same
on Postgres and on the SQLite test database.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

REPORTING_TZ = ZoneInfo("Europe/Rome")

# App user ids used by internal entitlement probes; never real customers.
INTERNAL_APP_USER_PREFIXES = ("probe_",)

TRANSACTION_TYPES = {"INITIAL_PURCHASE", "RENEWAL", "NON_RENEWING_PURCHASE"}
PROMOTIONAL = "PROMOTIONAL"
AVG_MONTH_DAYS = 30.4375


def _utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _from_ms(value: Any) -> dt.datetime | None:
    try:
        return dt.datetime.fromtimestamp(int(value) / 1000, tz=dt.UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def local_day(value: dt.datetime) -> dt.date:
    return _utc(value).astimezone(REPORTING_TZ).date()


@dataclass(frozen=True)
class StoreEvent:
    """A production RevenueCat event normalised for metric computation."""

    row_id: int
    event_type: str
    app_user_id: str | None
    store: str | None
    period_type: str | None
    product_id: str | None
    price_usd: float
    proceeds_usd: float
    purchased_at: dt.datetime | None
    expires_at: dt.datetime | None
    occurred_at: dt.datetime
    subscription_key: str
    is_trial_conversion: bool
    linked_to_account: bool

    @property
    def is_promotional(self) -> bool:
        return (self.store or "").upper() == PROMOTIONAL or (self.period_type or "").upper() == PROMOTIONAL

    @property
    def is_trial(self) -> bool:
        return (self.period_type or "").upper() == "TRIAL"


def normalise_event(
    *,
    row_id: int,
    event_type: str,
    app_user_id: str | None,
    environment: str | None,
    processing_status: str,
    payload: dict[str, Any] | None,
    received_at: dt.datetime,
) -> StoreEvent | None:
    """Returns ``None`` for anything that is not a real production store event."""
    if (environment or "").upper() == "SANDBOX" or event_type == "TEST":
        return None
    event = (payload or {}).get("event") or {}
    original_app_user_id = event.get("original_app_user_id")
    for candidate in (app_user_id, original_app_user_id):
        if candidate and candidate.startswith(INTERNAL_APP_USER_PREFIXES):
            return None

    purchased_at = _from_ms(event.get("purchased_at_ms"))
    occurred_at = (
        purchased_at
        if event_type in TRANSACTION_TYPES and purchased_at is not None
        else _from_ms(event.get("event_timestamp_ms")) or _utc(received_at)
    )
    price = _float(event.get("price")) or 0.0
    tax = _float(event.get("tax_percentage"))
    commission = _float(event.get("commission_percentage"))
    takehome = _float(event.get("takehome_percentage"))
    if tax is not None and commission is not None:
        proceeds = price * (1 - tax) * (1 - commission)
    elif takehome is not None:
        proceeds = price * takehome
    else:
        proceeds = price

    product_id = event.get("product_id")
    key = (
        event.get("original_transaction_id")
        or event.get("transaction_id")
        or f"{original_app_user_id or app_user_id}:{product_id}"
    )
    return StoreEvent(
        row_id=row_id,
        event_type=event_type,
        app_user_id=app_user_id,
        store=event.get("store"),
        period_type=event.get("period_type"),
        product_id=product_id,
        price_usd=price,
        proceeds_usd=proceeds,
        purchased_at=purchased_at,
        expires_at=_from_ms(event.get("expiration_at_ms")),
        occurred_at=occurred_at,
        subscription_key=str(key),
        is_trial_conversion=bool(event.get("is_trial_conversion")),
        linked_to_account=processing_status != "user_not_found",
    )


def _period_days(event: StoreEvent) -> float:
    if event.purchased_at and event.expires_at and event.expires_at > event.purchased_at:
        return (event.expires_at - event.purchased_at).total_seconds() / 86400
    product = (event.product_id or "").lower()
    if "year" in product or "annual" in product:
        return 365.0
    if "week" in product:
        return 7.0
    return AVG_MONTH_DAYS


@dataclass
class DailyBucket:
    trial_starts: int = 0
    new_paid: int = 0
    revenue_usd: float = 0.0


@dataclass
class StoreMetrics:
    active_trials: int = 0
    active_paid: int = 0
    mrr_usd: float = 0.0
    trial_starts: int = 0
    trial_conversions: int = 0
    trials_expired: int = 0
    new_paid: int = 0
    churned_paid: int = 0
    revenue_usd: float = 0.0
    refunds_usd: float = 0.0
    proceeds_usd: float = 0.0
    unlinked_events: int = 0
    # Keyed by whatever ``bucket_of`` returns: local days unless told otherwise.
    daily: dict[Any, DailyBucket] = field(default_factory=lambda: defaultdict(DailyBucket))


def compute_store_metrics(
    events: Iterable[StoreEvent],
    *,
    now: dt.datetime,
    starts_at: dt.datetime,
    ends_at: dt.datetime | None = None,
    bucket_of: Callable[[dt.datetime], Any] = local_day,
) -> StoreMetrics:
    """Flows between ``starts_at`` and ``ends_at`` (default: now), state as of ``now``."""
    metrics = StoreMetrics()
    # ``now`` itself is included; an explicit earlier end is exclusive.
    cutoff = now if ends_at is None or ends_at > now else ends_at - dt.timedelta(microseconds=1)
    store_events = sorted(
        (event for event in events if not event.is_promotional),
        key=lambda event: (event.occurred_at, event.row_id),
    )

    latest: dict[str, StoreEvent] = {}
    last_priced: dict[str, StoreEvent] = {}
    for event in store_events:
        latest[event.subscription_key] = event
        if event.event_type in TRANSACTION_TYPES and event.price_usd > 0:
            last_priced[event.subscription_key] = event

        if not (starts_at <= event.occurred_at <= cutoff):
            continue
        bucket = metrics.daily[bucket_of(event.occurred_at)]
        if not event.linked_to_account:
            metrics.unlinked_events += 1

        if event.event_type in TRANSACTION_TYPES:
            metrics.revenue_usd += event.price_usd
            metrics.proceeds_usd += event.proceeds_usd
            bucket.revenue_usd += event.price_usd
        elif event.event_type == "CANCELLATION" and event.price_usd < 0:
            # RevenueCat reports refunds as cancellations with a negative price.
            metrics.refunds_usd += -event.price_usd
            metrics.revenue_usd += event.price_usd
            metrics.proceeds_usd += event.proceeds_usd
            bucket.revenue_usd += event.price_usd

        if event.event_type == "INITIAL_PURCHASE":
            if event.is_trial:
                metrics.trial_starts += 1
                bucket.trial_starts += 1
            else:
                metrics.new_paid += 1
                bucket.new_paid += 1
        elif event.event_type == "RENEWAL" and event.is_trial_conversion:
            metrics.trial_conversions += 1
            metrics.new_paid += 1
            bucket.new_paid += 1
        elif event.event_type == "EXPIRATION":
            if event.is_trial:
                metrics.trials_expired += 1
            else:
                metrics.churned_paid += 1

    for key, event in latest.items():
        if event.event_type == "EXPIRATION" or event.expires_at is None or event.expires_at <= now:
            continue
        if event.is_trial:
            metrics.active_trials += 1
            continue
        metrics.active_paid += 1
        priced = last_priced.get(key)
        if priced is not None:
            metrics.mrr_usd += priced.price_usd * AVG_MONTH_DAYS / _period_days(priced)

    return metrics
