"""The one definition of a dashboard period, shared by every admin metric.

Periods are calendar periods in ``REPORTING_TZ``: "today" runs from midnight to
the next midnight, "7d" is today plus the six days before it. Only "24h" rolls.
Each period carries the comparable stretch right before it, cut at the same
time of day, so "today so far" is compared with "yesterday until now" and never
with a whole day.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import ColumnElement, DateTime, and_
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from app.services.subscription_metrics import REPORTING_TZ

ReportingPeriod = Literal["today", "yesterday", "24h", "7d", "28d", "90d", "365d"]
Granularity = Literal["hour", "day"]

_CALENDAR_DAYS: dict[str, int] = {"7d": 7, "28d": 28, "90d": 90, "365d": 365}
_HOUR = dt.timedelta(hours=1)


def _utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _local(day: dt.date, time: dt.time = dt.time.min) -> dt.datetime:
    """A wall-clock moment in the reporting timezone, as UTC. Safe across DST."""
    return dt.datetime.combine(day, time, tzinfo=REPORTING_TZ).astimezone(dt.UTC)


@dataclass(frozen=True)
class ReportingWindow:
    """Half-open ``[starts_at, ends_at)`` plus the stretch it is compared with."""

    period: str
    now: dt.datetime
    starts_at: dt.datetime
    ends_at: dt.datetime
    previous_starts_at: dt.datetime
    previous_ends_at: dt.datetime
    granularity: Granularity

    def contains(self, column) -> ColumnElement[bool]:
        return and_(column >= self.starts_at, column < self.ends_at)

    def previous_contains(self, column) -> ColumnElement[bool]:
        return and_(column >= self.previous_starts_at, column < self.previous_ends_at)

    def bucket_start(self, value: dt.datetime) -> dt.datetime:
        """Start of the chart bucket ``value`` falls in, as UTC."""
        moment = _utc(value)
        if self.granularity == "hour":
            # REPORTING_TZ offsets are whole hours, so UTC and local hours align.
            return moment.replace(minute=0, second=0, microsecond=0)
        return _local(moment.astimezone(REPORTING_TZ).date())

    def buckets(self) -> list[dt.datetime]:
        """Every bucket in the period, including empty and still-to-come ones."""
        if self.granularity == "hour":
            starts = []
            current = self.bucket_start(self.starts_at)
            while current < self.ends_at:
                starts.append(current)
                current += _HOUR
            return starts
        first = self.starts_at.astimezone(REPORTING_TZ).date()
        last = (self.ends_at - dt.timedelta(microseconds=1)).astimezone(REPORTING_TZ).date()
        return [_local(first + dt.timedelta(days=offset)) for offset in range((last - first).days + 1)]


def resolve_window(period: ReportingPeriod, now: dt.datetime | None = None) -> ReportingWindow:
    now = _utc(now or dt.datetime.now(dt.UTC))
    if period == "24h":
        day = dt.timedelta(hours=24)
        return ReportingWindow(period, now, now - day, now, now - 2 * day, now - day, "hour")

    local_now = now.astimezone(REPORTING_TZ)
    today = local_now.date()
    one_day = dt.timedelta(days=1)
    if period == "yesterday":
        return ReportingWindow(
            period,
            now,
            _local(today - one_day),
            _local(today),
            _local(today - 2 * one_day),
            _local(today - one_day),
            "hour",
        )

    days = _CALENDAR_DAYS.get(period, 1)
    first_day = today - dt.timedelta(days=days - 1)
    shift = dt.timedelta(days=days)
    return ReportingWindow(
        period=period,
        now=now,
        starts_at=_local(first_day),
        ends_at=_local(today + one_day),
        previous_starts_at=_local(first_day - shift),
        previous_ends_at=_local(today - shift, local_now.time()),
        granularity="hour" if days == 1 else "day",
    )


class utc_hour(FunctionElement):  # noqa: N801 - reads as a SQL function
    """Truncates a timestamp to its UTC hour, so charts group in the database.

    Returns at most one row per hour instead of one per event; Python then maps
    hours to local days, which keeps DST handling in a single place.
    """

    type = DateTime(timezone=True)
    inherit_cache = True


@compiles(utc_hour)
def _utc_hour_postgres(element, compiler, **kw):
    return f"date_trunc('hour', {compiler.process(element.clauses, **kw)}, 'UTC')"


@compiles(utc_hour, "sqlite")
def _utc_hour_sqlite(element, compiler, **kw):
    return f"strftime('%Y-%m-%d %H:00:00.000000', {compiler.process(element.clauses, **kw)})"
