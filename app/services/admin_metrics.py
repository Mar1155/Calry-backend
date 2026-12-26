"""Database reads shared by the admin dashboard pages.

Every counter for a period and for the stretch before it comes from one query
with ``FILTER`` aggregates, and charts are grouped by hour in the database, so
a page costs a handful of indexed reads no matter how long the period is.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, distinct, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin import UserDeletionJob
from app.models.meal import Meal
from app.models.onboarding_event import OnboardingEvent
from app.models.push_device import PushDevice
from app.models.revenuecat_event import RevenueCatEvent
from app.models.user import User
from app.schemas.admin import ReportingWindowResponse, UserListItem
from app.services.reporting_window import ReportingWindow, utc_hour
from app.services.subscription_metrics import (
    REPORTING_TZ,
    TRANSACTION_TYPES,
    StoreEvent,
    normalise_event,
)


def window_response(window: ReportingWindow) -> ReportingWindowResponse:
    return ReportingWindowResponse(
        period=window.period,
        starts_at=window.starts_at,
        ends_at=window.ends_at,
        previous_starts_at=window.previous_starts_at,
        previous_ends_at=window.previous_ends_at,
        granularity=window.granularity,
        timezone=str(REPORTING_TZ),
    )


def abbreviate(value: str) -> str:
    return value if len(value) <= 12 else f"{value[:6]}…{value[-4:]}"


# ---- people ------------------------------------------------------------------


def has_logged_meal() -> ColumnElement[bool]:
    return exists().where(Meal.user_id == User.id, Meal.confirmed_at.is_not(None))


def has_promotional_access(now: dt.datetime) -> ColumnElement[bool]:
    return and_(
        User.is_premium.is_(True),
        func.lower(User.premium_store) == "promotional",
        or_(User.premium_expires_at.is_(None), User.premium_expires_at > now),
    )


@dataclass(frozen=True)
class UserTotals:
    total: int
    new: int
    new_previous: int
    # Of the people who signed up in the period:
    new_onboarded: int
    new_with_meal: int
    # Anyone who finished onboarding in the period, whenever they signed up.
    onboarding_completed: int
    promotional: int


async def user_totals(db: AsyncSession, window: ReportingWindow) -> UserTotals:
    created = window.contains(User.created_at)
    row = (
        await db.execute(
            select(
                func.count(User.id),
                func.count(User.id).filter(created),
                func.count(User.id).filter(window.previous_contains(User.created_at)),
                func.count(User.id).filter(created, User.onboarding_completed_at.is_not(None)),
                func.count(User.id).filter(window.contains(User.onboarding_completed_at)),
                func.count(User.id).filter(has_promotional_access(window.now)),
            )
        )
    ).one()
    # Separate so the EXISTS only runs for people who joined in the period.
    with_meal = await db.scalar(select(func.count(User.id)).where(created, has_logged_meal()))
    return UserTotals(
        total=row[0],
        new=row[1],
        new_previous=row[2],
        new_onboarded=row[3],
        new_with_meal=int(with_meal or 0),
        onboarding_completed=row[4],
        promotional=row[5],
    )


@dataclass(frozen=True)
class MealTotals:
    meals: int
    meals_previous: int
    active_users: int
    active_users_previous: int


async def meal_totals(db: AsyncSession, window: ReportingWindow) -> MealTotals:
    current = window.contains(Meal.confirmed_at)
    previous = window.previous_contains(Meal.confirmed_at)
    row = (
        await db.execute(
            select(
                func.count(Meal.id).filter(current),
                func.count(Meal.id).filter(previous),
                func.count(distinct(Meal.user_id)).filter(current),
                func.count(distinct(Meal.user_id)).filter(previous),
            ).where(Meal.confirmed_at >= window.previous_starts_at, Meal.confirmed_at < window.ends_at)
        )
    ).one()
    return MealTotals(*row)


# ---- charts ------------------------------------------------------------------


async def count_by_bucket(db: AsyncSession, window: ReportingWindow, column) -> Counter[dt.datetime]:
    """Rows per chart bucket, grouped by hour in the database."""
    hour = utc_hour(column)
    rows = await db.execute(select(hour, func.count()).where(window.contains(column)).group_by(hour))
    counts: Counter[dt.datetime] = Counter()
    for starts_at, count in rows:
        counts[window.bucket_start(starts_at)] += count
    return counts


def _first_opens():
    """When each onboarding journey was first seen: the closest thing to an install."""
    return (
        select(func.min(OnboardingEvent.occurred_at).label("first_seen"))
        .where(OnboardingEvent.event_name == "step_viewed", OnboardingEvent.step == "welcome")
        .group_by(OnboardingEvent.journey_id)
        .subquery()
    )


async def onboarding_starts_by_bucket(db: AsyncSession, window: ReportingWindow) -> Counter[dt.datetime]:
    return await count_by_bucket(db, window, _first_opens().c.first_seen)


async def onboarding_starts(db: AsyncSession, window: ReportingWindow) -> int:
    first_seen = _first_opens().c.first_seen
    return int(await db.scalar(select(func.count()).where(window.contains(first_seen))) or 0)


# ---- store events ------------------------------------------------------------


async def load_store_events(
    db: AsyncSession,
    *,
    received_since: dt.datetime | None = None,
    app_user_ids: Collection[str] | None = None,
) -> list[StoreEvent]:
    """Production store events. Sandbox and test rows never leave the database."""
    conditions: list[ColumnElement[bool]] = [
        or_(RevenueCatEvent.environment.is_(None), func.upper(RevenueCatEvent.environment) != "SANDBOX"),
        RevenueCatEvent.event_type != "TEST",
    ]
    if received_since is not None:
        conditions.append(RevenueCatEvent.received_at >= received_since)
    if app_user_ids is not None:
        conditions.append(RevenueCatEvent.app_user_id.in_(app_user_ids))
    rows = await db.execute(
        select(
            RevenueCatEvent.id,
            RevenueCatEvent.event_type,
            RevenueCatEvent.app_user_id,
            RevenueCatEvent.environment,
            RevenueCatEvent.processing_status,
            RevenueCatEvent.payload,
            RevenueCatEvent.received_at,
        ).where(*conditions)
    )
    events = (
        normalise_event(
            row_id=row.id,
            event_type=row.event_type,
            app_user_id=row.app_user_id,
            environment=row.environment,
            processing_status=row.processing_status,
            payload=row.payload,
            received_at=row.received_at,
        )
        for row in rows
    )
    return [event for event in events if event is not None]


def purchaser_ids(events: Iterable[StoreEvent], since: dt.datetime) -> set[str]:
    """Store ids that started a trial or paid since ``since``. Free grants excluded."""
    return {
        event.app_user_id
        for event in events
        if event.app_user_id
        and event.event_type in TRANSACTION_TYPES
        and not event.is_promotional
        and event.occurred_at >= since
    }


async def count_new_purchasers(db: AsyncSession, window: ReportingWindow, events: Iterable[StoreEvent]) -> int:
    """People who signed up in the period and already started a trial or paid."""
    ids = purchaser_ids(events, window.starts_at)
    if not ids:
        return 0
    return int(
        await db.scalar(
            select(func.count(User.id)).where(
                window.contains(User.created_at),
                or_(User.firebase_uid.in_(ids), User.revenuecat_app_user_id.in_(ids)),
            )
        )
        or 0
    )


# ---- user list ---------------------------------------------------------------


def _plan(user: User, events: Iterable[StoreEvent], now: dt.datetime) -> str:
    """"free", "trial", "pro" (paying) or "gift" (promo code or free grant)."""
    expires_at = user.premium_expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=dt.UTC)
    if not user.is_premium or (expires_at is not None and expires_at <= now):
        return "free"
    if (user.premium_store or "").lower() == "promotional":
        return "gift"
    transactions = [
        event for event in events if event.event_type in TRANSACTION_TYPES and not event.is_promotional
    ]
    if transactions and max(transactions, key=lambda event: (event.occurred_at, event.row_id)).is_trial:
        return "trial"
    return "pro"


async def _pairs(db: AsyncSession, statement) -> dict:
    """Two-column rows as a dict; the last row wins for a repeated key."""
    return {key: value for key, value in (await db.execute(statement)).all()}  # noqa: C416


async def user_list_items(db: AsyncSession, users: Collection[User]) -> list[UserListItem]:
    """Everything the user list shows, in a fixed number of queries per page."""
    if not users:
        return []
    now = dt.datetime.now(dt.UTC)
    ids = [user.id for user in users]

    meals = {
        row.user_id: row
        for row in await db.execute(
            select(
                Meal.user_id,
                func.count(Meal.id).label("count"),
                func.min(Meal.confirmed_at).label("first_at"),
                func.max(Meal.confirmed_at).label("last_at"),
            )
            .where(Meal.user_id.in_(ids), Meal.confirmed_at.is_not(None))
            .group_by(Meal.user_id)
        )
    }

    # The signed-in phone wins; the onboarding journey covers people who never
    # allowed notifications (its raw events are kept for 30 days).
    journeys = [user.onboarding_journey_id for user in users if user.onboarding_journey_id]
    journey_platform = await _pairs(
        db,
        select(OnboardingEvent.journey_id, func.max(OnboardingEvent.platform))
        .where(OnboardingEvent.journey_id.in_(journeys))
        .group_by(OnboardingEvent.journey_id),
    )
    device_platform = await _pairs(
        db,
        select(PushDevice.user_id, PushDevice.platform)
        .where(PushDevice.user_id.in_(ids), PushDevice.platform.is_not(None))
        .order_by(PushDevice.last_seen_at),
    )

    # Oldest first, so the newest job of each person is the one kept.
    deletion_status = await _pairs(
        db,
        select(UserDeletionJob.target_user_id, UserDeletionJob.status)
        .where(UserDeletionJob.target_user_id.in_(ids))
        .order_by(UserDeletionJob.created_at),
    )

    premium_ids = {
        store_id
        for user in users
        if user.is_premium
        for store_id in (user.firebase_uid, user.revenuecat_app_user_id)
        if store_id
    }
    events = await load_store_events(db, app_user_ids=premium_ids) if premium_ids else []

    items = []
    for user in users:
        meal = meals.get(user.id)
        store_ids = {user.firebase_uid, user.revenuecat_app_user_id}
        items.append(
            UserListItem(
                id=user.id,
                email=user.email,
                name=user.name,
                firebase_uid=abbreviate(user.firebase_uid),
                created_at=user.created_at,
                onboarding_status=user.onboarding_status,
                is_premium=user.is_premium,
                plan=_plan(user, [event for event in events if event.app_user_id in store_ids], now),
                platform=device_platform.get(user.id) or journey_platform.get(user.onboarding_journey_id),
                locale=user.locale,
                meals_logged=meal.count if meal else 0,
                first_meal_at=meal.first_at if meal else None,
                last_meal_at=meal.last_at if meal else None,
                deletion_status=deletion_status.get(user.id),
                access_status=user.access_status,
                access_restriction_expires_at=user.access_restriction_expires_at,
            )
        )
    return items

