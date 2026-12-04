"""Weekly onboarding cohorts: retention, activation and store conversion.

A cohort is every account that finished onboarding in the same week (Monday
start). Day 0 is the onboarding day in the person's own timezone, so it lines
up with ``meals.local_date``. A person is *active* on a day when they confirmed
at least one meal that day.

Each rate only counts people whose window has fully elapsed (``eligible``), so
young cohorts are never shown as falsely low. Pure Python over loaded rows,
like ``subscription_metrics``, so Postgres and the SQLite tests agree.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.services.subscription_metrics import StoreEvent

RETENTION_DAYS = (1, 7, 30)
ACTIVATION_WINDOW_DAYS = 7
ACTIVATION_MIN_ACTIVE_DAYS = 3
TRIAL_WINDOW_DAYS = 7
PAID_WINDOW_DAYS = 30
# Store events can carry a timestamp a little before onboarding completion was
# saved (paywall and completion race on a slow network).
PURCHASE_CLOCK_SKEW = dt.timedelta(hours=1)


@dataclass(frozen=True)
class CohortMember:
    user_id: int
    start_day: dt.date
    completed_at: dt.datetime
    purchase_ids: frozenset[str]
    variant: str | None = None


@dataclass
class Rate:
    eligible: int = 0
    hits: int = 0

    def add(self, eligible: bool, hit: bool) -> None:
        if eligible:
            self.eligible += 1
            if hit:
                self.hits += 1


@dataclass
class CohortStats:
    week_start: dt.date | None
    variant: str | None
    users: int = 0
    retention: dict[int, Rate] = field(default_factory=lambda: {day: Rate() for day in RETENTION_DAYS})
    activated: Rate = field(default_factory=Rate)
    trial_started: Rate = field(default_factory=Rate)
    paid: Rate = field(default_factory=Rate)


def week_start(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def is_paid_start(event: StoreEvent) -> bool:
    if event.is_promotional:
        return False
    if event.event_type == "INITIAL_PURCHASE":
        return not event.is_trial
    if event.event_type == "RENEWAL":
        return event.is_trial_conversion
    return event.event_type == "NON_RENEWING_PURCHASE"


def is_trial_start(event: StoreEvent) -> bool:
    return event.event_type == "INITIAL_PURCHASE" and event.is_trial and not event.is_promotional


def _first_times(events: Iterable[StoreEvent], predicate) -> dict[str, dt.datetime]:
    first: dict[str, dt.datetime] = {}
    for event in events:
        if event.app_user_id is None or not predicate(event):
            continue
        current = first.get(event.app_user_id)
        if current is None or event.occurred_at < current:
            first[event.app_user_id] = event.occurred_at
    return first


def _first_for(member: CohortMember, first: dict[str, dt.datetime]) -> dt.datetime | None:
    times = [first[key] for key in member.purchase_ids if key in first]
    return min(times) if times else None


def _within(moment: dt.datetime | None, start: dt.datetime, days: int) -> bool:
    return moment is not None and start - PURCHASE_CLOCK_SKEW <= moment <= start + dt.timedelta(days=days)


def compute_cohorts(
    members: Iterable[CohortMember],
    active_days: dict[int, set[dt.date]],
    store_events: Iterable[StoreEvent],
    *,
    today: dt.date,
) -> tuple[list[CohortStats], list[CohortStats]]:
    """Returns (weekly rows newest first, totals per variant).

    A day-N window is complete once day N is strictly before ``today``.
    """
    events = list(store_events)
    first_trial = _first_times(events, is_trial_start)
    first_paid = _first_times(events, is_paid_start)

    rows: dict[tuple[dt.date, str | None], CohortStats] = {}
    totals: dict[str | None, CohortStats] = {}

    def complete(member: CohortMember, day_offset: int) -> bool:
        return member.start_day + dt.timedelta(days=day_offset) < today

    for member in members:
        week = week_start(member.start_day)
        targets = (
            rows.setdefault((week, member.variant), CohortStats(week_start=week, variant=member.variant)),
            totals.setdefault(member.variant, CohortStats(week_start=None, variant=member.variant)),
        )
        days = active_days.get(member.user_id, set())
        offsets = {(day - member.start_day).days for day in days}
        early_active = sum(1 for offset in offsets if 0 <= offset < ACTIVATION_WINDOW_DAYS)
        trial_at = _first_for(member, first_trial)
        paid_at = _first_for(member, first_paid)
        for stats in targets:
            stats.users += 1
            for day_offset, rate in stats.retention.items():
                rate.add(complete(member, day_offset), day_offset in offsets)
            stats.activated.add(
                complete(member, ACTIVATION_WINDOW_DAYS - 1),
                early_active >= ACTIVATION_MIN_ACTIVE_DAYS,
            )
            stats.trial_started.add(
                complete(member, TRIAL_WINDOW_DAYS),
                _within(trial_at, member.completed_at, TRIAL_WINDOW_DAYS),
            )
            stats.paid.add(
                complete(member, PAID_WINDOW_DAYS),
                _within(paid_at, member.completed_at, PAID_WINDOW_DAYS),
            )

    weekly = sorted(rows.values(), key=lambda row: row.variant or "")
    weekly.sort(key=lambda row: row.week_start, reverse=True)  # stable: variants stay alphabetical
    return weekly, sorted(totals.values(), key=lambda row: row.variant or "")


def group_counts(rows: Iterable[tuple[str, str | None, int]]) -> dict[str, dict[str, int]]:
    """``(event, source, journeys)`` rows → ``{source: {event: journeys}}``."""
    grouped: dict[str, dict[str, int]] = defaultdict(dict)
    for event_name, source, journeys in rows:
        grouped[source or "unknown"][event_name] = int(journeys)
    return dict(grouped)
