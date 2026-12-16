import asyncio
import datetime as dt
import logging
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from firebase_admin import auth as firebase_auth
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core import experiments as experiments_registry
from app.core.experiments import bucket_variant
from app.core.exceptions import CalryException, NotFoundException, ValidationException
from app.core.security import init_firebase
from app.dependencies.admin import AdminIdentity, enforce_admin_rate_limit, get_current_admin, new_audit
from app.dependencies.db import get_db
from app.models.admin import AdminAuditLog, UserDeletionJob
from app.models.app_feedback import AppFeedback
from app.models.app_setting import AppSetting
from app.models.meal import Meal
from app.models.onboarding_event import OnboardingEvent
from app.models.promo_code import PromoCode
from app.models.revenuecat_event import RevenueCatEvent
from app.models.user import User
from app.repositories.user import UserRepository
from app.schemas.app_setting import AppVersionPolicy, AppVersionPolicyUpdate
from app.services.app_version_service import invalidate_policy_cache
from app.schemas.admin import (
    AccessRestrictionRequest,
    AccessRestrictionResponse,
    AdminMeResponse,
    AuditLogListResponse,
    CreateDeletionJobRequest,
    CreatePromoCodeRequest,
    DeletionJobCreatedResponse,
    DeletionJobResponse,
    DeletionPreviewResponse,
    FeedbackItemResponse,
    FeedbackListResponse,
    GrowthMetricsDay,
    GrowthMetricsResponse,
    GrowthMetricsSubscriptions,
    GrowthMetricsUsers,
    LiftAccessRestrictionRequest,
    MonetizationEventsResponse,
    MonetizationSourceCounts,
    OnboardingFunnelResponse,
    OnboardingFunnelStage,
    PromoCodeCreatedResponse,
    RetentionCohort,
    RetentionMetricsResponse,
    RetentionRate,
    RevokePromotionalEntitlementRequest,
    RevokePromotionalEntitlementResponse,
    SubscriptionResponse,
    UserDetailResponse,
    UserSearchItemResponse,
    UserSearchResponse,
    UserSummaryResponse,
)
from app.services.admin_deletion import (
    build_preview_snapshot,
    deletion_status_for,
    initial_steps,
    preview_version,
    process_deletion_job,
)
from app.services.promo_code_service import generate_promo_code, promo_code_digest, promo_code_hint
from app.services.revenuecat_service import RevenueCatAPIError, RevenueCatClient, derive_entitlement_state
from app.services.retention_metrics import (
    ACTIVATION_MIN_ACTIVE_DAYS,
    ACTIVATION_WINDOW_DAYS,
    CohortMember,
    CohortStats,
    Rate,
    compute_cohorts,
    group_counts,
    week_start,
)
from app.services.subscription_metrics import REPORTING_TZ, compute_store_metrics, local_day, normalise_event

router = APIRouter()
logger = logging.getLogger("app.api.admin")

# Mirrors the raw onboarding-event retention enforced in routes/onboarding.py.
ONBOARDING_EVENT_RETENTION_DAYS = 30


def _percentile(values: list[int], percentile: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * percentile
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower))


def _utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _abbreviate(value: str) -> str:
    return value if len(value) <= 12 else f"{value[:6]}…{value[-4:]}"


async def _summary(db: AsyncSession, user: User, *, abbreviate_uid: bool = False) -> UserSummaryResponse:
    return UserSummaryResponse(
        id=user.id,
        email=user.email,
        name=user.name,
        firebase_uid=_abbreviate(user.firebase_uid) if abbreviate_uid else user.firebase_uid,
        revenuecat_app_user_id=user.revenuecat_app_user_id,
        created_at=user.created_at,
        updated_at=user.updated_at,
        onboarding_status=user.onboarding_status,
        is_premium=user.is_premium,
        deletion_status=await deletion_status_for(db, user.id),
        access_status=user.access_status,
        access_restriction_reason=user.access_restriction_reason,
        access_restriction_legal_basis=user.access_restriction_legal_basis,
        access_restriction_expires_at=user.access_restriction_expires_at,
    )


async def _get_user(db: AsyncSession, user_id: int) -> User:
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundException("User not found.", "ADMIN_USER_NOT_FOUND")
    return user


def _job_response(job: UserDeletionJob) -> DeletionJobResponse:
    now = dt.datetime.now(dt.UTC)
    created_at = job.created_at.replace(tzinfo=job.created_at.tzinfo or dt.UTC)
    started_at = job.started_at.replace(tzinfo=job.started_at.tzinfo or dt.UTC) if job.started_at else None
    stale_pending = (
        job.status == "pending" and (now - created_at).total_seconds() >= settings.ADMIN_DELETION_STALE_SECONDS
    )
    stale_running = bool(
        job.status == "running"
        and started_at
        and (now - started_at).total_seconds() >= settings.ADMIN_DELETION_STALE_SECONDS
    )
    return DeletionJobResponse(
        id=job.id,
        target_user_id=job.target_user_id,
        target_email=job.target_email,
        status=job.status,
        current_step=job.current_step,
        steps=job.steps_json,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        failed_at=job.failed_at,
        retry_count=job.retry_count,
        can_retry=job.status == "partially_failed" or stale_pending or stale_running,
        last_error_code=job.last_error_code,
        last_error_message=job.last_error_message,
    )


@router.get("/me", response_model=AdminMeResponse)
async def admin_me(
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminMeResponse:
    db.add(new_audit(request, admin, "admin_login", "success"))
    return AdminMeResponse(uid=admin.uid, email=admin.email)


@router.get("/app-version", response_model=AppVersionPolicy)
async def get_app_version_policy(
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> AppVersionPolicy:
    row = (await db.execute(select(AppSetting).where(AppSetting.id == 1))).scalar_one_or_none()
    if row is None:
        return AppVersionPolicy(min_supported_app_version="0.0.1")
    return AppVersionPolicy.model_validate(row)


@router.put("/app-version", response_model=AppVersionPolicy)
async def update_app_version_policy(
    payload: AppVersionPolicyUpdate,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> AppVersionPolicy:
    """Set the force-update thresholds. Clients below the minimum get HTTP 426 / the update screen."""
    enforce_admin_rate_limit(request, "app_version_update", 30)
    row = (await db.execute(select(AppSetting).where(AppSetting.id == 1))).scalar_one_or_none()
    previous = AppVersionPolicy.model_validate(row).model_dump() if row else None
    if row is None:
        row = AppSetting(id=1)
        db.add(row)
    for field, value in payload.model_dump().items():
        setattr(row, field, value)
    db.add(
        new_audit(
            request,
            admin,
            "app_version_policy_updated",
            "success",
            metadata={"previous": previous, "new": payload.model_dump()},
        )
    )
    await db.commit()
    invalidate_policy_cache()
    logger.info("admin_app_version_policy_updated admin_uid=%s", admin.uid)
    return AppVersionPolicy.model_validate(row)


@router.get("/onboarding-funnel", response_model=OnboardingFunnelResponse)
async def onboarding_funnel(
    request: Request,
    days: int = Query(30, ge=1, le=90),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> OnboardingFunnelResponse:
    """Aggregated launch funnel. Never returns answers or user identifiers."""
    enforce_admin_rate_limit(
        request,
        "onboarding_funnel",
        settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE,
    )
    now = dt.datetime.now(dt.UTC)
    starts_at = now - dt.timedelta(days=days)
    event_rows = (
        await db.execute(
            select(
                OnboardingEvent.event_name,
                OnboardingEvent.step,
                func.count(func.distinct(OnboardingEvent.journey_id)),
            )
            .where(OnboardingEvent.occurred_at >= starts_at)
            .group_by(OnboardingEvent.event_name, OnboardingEvent.step)
        )
    ).all()
    event_counts = {(name, step): int(count) for name, step, count in event_rows}

    async def event_durations(event_name: str) -> list[int]:
        return list(
            await db.scalars(
                select(func.min(OnboardingEvent.duration_ms))
                .where(
                    OnboardingEvent.event_name == event_name,
                    OnboardingEvent.occurred_at >= starts_at,
                    OnboardingEvent.duration_ms.is_not(None),
                )
                .group_by(OnboardingEvent.journey_id)
            )
        )

    first_frame_durations = await event_durations("app_first_frame")
    welcome_durations = await event_durations("welcome_ready")
    paywall_exposed = int(
        await db.scalar(
            select(func.count(func.distinct(OnboardingEvent.journey_id))).where(
                OnboardingEvent.occurred_at >= starts_at,
                OnboardingEvent.event_name.in_(["paywall_closed", "paywall_purchased", "paywall_restored"]),
                # Feature-gate paywalls report the same events without a step.
                OnboardingEvent.step == "offer",
            )
        )
        or 0
    )

    cohort_rows = (
        await db.execute(
            select(
                User.firebase_uid,
                User.revenuecat_app_user_id,
                User.onboarding_journey_id,
                User.onboarding_completed_at,
                func.min(Meal.confirmed_at),
            )
            .outerjoin(
                Meal,
                and_(Meal.user_id == User.id, Meal.confirmed_at.is_not(None)),
            )
            .where(
                User.onboarding_completed_at >= starts_at,
                User.onboarding_journey_id.is_not(None),
            )
            .group_by(
                User.id,
                User.firebase_uid,
                User.revenuecat_app_user_id,
                User.onboarding_journey_id,
                User.onboarding_completed_at,
            )
        )
    ).all()
    completed_profiles = len(cohort_rows)
    activated = 0
    activation_minutes: list[int] = []
    cohort_purchase_ids: set[str] = set()
    for firebase_uid, revenuecat_id, _, completed_at, first_meal_at in cohort_rows:
        if first_meal_at is not None and completed_at is not None:
            first = first_meal_at.replace(tzinfo=first_meal_at.tzinfo or dt.UTC)
            completed = completed_at.replace(tzinfo=completed_at.tzinfo or dt.UTC)
            if completed <= first <= completed + dt.timedelta(hours=24):
                activated += 1
                activation_minutes.append(round((first - completed).total_seconds() / 60))
        cohort_purchase_ids.add(firebase_uid)
        if revenuecat_id:
            cohort_purchase_ids.add(revenuecat_id)

    paid_ids = (
        set(
            await db.scalars(
                select(RevenueCatEvent.app_user_id)
                .where(
                    RevenueCatEvent.app_user_id.in_(cohort_purchase_ids),
                    RevenueCatEvent.processing_status == "processed",
                    RevenueCatEvent.event_type.in_(["INITIAL_PURCHASE", "NON_RENEWING_PURCHASE"]),
                    or_(RevenueCatEvent.environment.is_(None), RevenueCatEvent.environment != "SANDBOX"),
                    RevenueCatEvent.received_at >= starts_at,
                )
                .distinct()
            )
        )
        if cohort_purchase_ids
        else set()
    )
    paid_users = sum(
        1
        for firebase_uid, revenuecat_id, *_ in cohort_rows
        if firebase_uid in paid_ids or (revenuecat_id is not None and revenuecat_id in paid_ids)
    )

    stage_specs = [
        ("welcome", "Welcome viewed", event_counts.get(("step_viewed", "welcome"), 0)),
        ("personalization", "Personalization completed", event_counts.get(("step_completed", "target"), 0)),
        ("account", "Account viewed", event_counts.get(("auth_viewed", "account"), 0)),
        ("profile", "Profile completed", completed_profiles),
        ("paywall", "Paywall shown", paywall_exposed),
        ("paid", "Verified purchase", paid_users),
        ("activated", "First meal within 24h", activated),
    ]
    db.add(
        new_audit(
            request,
            admin,
            "onboarding_funnel_view",
            "success",
            metadata={"days": days},
        )
    )
    return OnboardingFunnelResponse(
        days=days,
        starts_at=starts_at,
        generated_at=now,
        stages=[OnboardingFunnelStage(key=key, label=label, journeys=count) for key, label, count in stage_specs],
        completed_profiles=completed_profiles,
        activated_within_24h=activated,
        verified_paid_users=paid_users,
        paywall_unavailable=event_counts.get(("paywall_unavailable", "offer"), 0),
        median_first_frame_ms=_percentile(first_frame_durations, 0.5),
        p90_first_frame_ms=_percentile(first_frame_durations, 0.9),
        median_welcome_ready_ms=_percentile(welcome_durations, 0.5),
        p90_welcome_ready_ms=_percentile(welcome_durations, 0.9),
        median_activation_minutes=_percentile(activation_minutes, 0.5),
    )


@router.get("/growth-metrics", response_model=GrowthMetricsResponse)
async def growth_metrics(
    request: Request,
    days: int = Query(30, ge=1, le=365),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> GrowthMetricsResponse:
    """RevenueCat-style overview built from registered accounts and production store events.

    Aggregated only: never returns user identifiers.
    """
    enforce_admin_rate_limit(
        request,
        "growth_metrics",
        settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE,
    )
    now = dt.datetime.now(dt.UTC)
    today = local_day(now)
    first_day = today - dt.timedelta(days=days - 1)
    starts_at = dt.datetime.combine(first_day, dt.time.min, tzinfo=REPORTING_TZ).astimezone(dt.UTC)
    onboarding_cutoff = now - dt.timedelta(days=ONBOARDING_EVENT_RETENTION_DAYS)

    total_users = int(await db.scalar(select(func.count(User.id))) or 0)
    new_user_days = [
        local_day(created_at)
        for created_at in await db.scalars(select(User.created_at).where(User.created_at >= starts_at))
    ]
    onboarding_completed = int(
        await db.scalar(select(func.count(User.id)).where(User.onboarding_completed_at >= starts_at)) or 0
    )
    active_users = int(
        await db.scalar(
            select(func.count(func.distinct(Meal.user_id))).where(
                Meal.confirmed_at.is_not(None),
                Meal.confirmed_at >= starts_at,
            )
        )
        or 0
    )
    active_promotional = int(
        await db.scalar(
            select(func.count(User.id)).where(
                User.is_premium.is_(True),
                func.lower(User.premium_store) == "promotional",
                or_(User.premium_expires_at.is_(None), User.premium_expires_at > now),
            )
        )
        or 0
    )
    onboarding_start_days = [
        local_day(first_seen)
        for first_seen in await db.scalars(
            select(func.min(OnboardingEvent.occurred_at))
            .where(
                OnboardingEvent.event_name == "step_viewed",
                OnboardingEvent.step == "welcome",
            )
            .group_by(OnboardingEvent.journey_id)
        )
        if first_seen is not None and _utc(first_seen) >= starts_at
    ]

    event_rows = (
        await db.execute(
            select(
                RevenueCatEvent.id,
                RevenueCatEvent.event_type,
                RevenueCatEvent.app_user_id,
                RevenueCatEvent.environment,
                RevenueCatEvent.processing_status,
                RevenueCatEvent.payload,
                RevenueCatEvent.received_at,
            )
        )
    ).all()
    store_events = [
        event
        for event in (
            normalise_event(
                row_id=row_id,
                event_type=event_type,
                app_user_id=app_user_id,
                environment=environment,
                processing_status=processing_status,
                payload=payload,
                received_at=received_at,
            )
            for row_id, event_type, app_user_id, environment, processing_status, payload, received_at in event_rows
        )
        if event is not None
    ]
    store = compute_store_metrics(store_events, now=now, starts_at=starts_at)

    new_users_by_day: dict[dt.date, int] = {}
    for day in new_user_days:
        new_users_by_day[day] = new_users_by_day.get(day, 0) + 1
    onboarding_by_day: dict[dt.date, int] = {}
    for day in onboarding_start_days:
        onboarding_by_day[day] = onboarding_by_day.get(day, 0) + 1
    onboarding_first_day = local_day(onboarding_cutoff)

    daily: list[GrowthMetricsDay] = []
    for offset in range(days):
        day = first_day + dt.timedelta(days=offset)
        bucket = store.daily.get(day)
        daily.append(
            GrowthMetricsDay(
                date=day,
                new_users=new_users_by_day.get(day, 0),
                onboarding_starts=onboarding_by_day.get(day, 0) if day > onboarding_first_day else None,
                trial_starts=bucket.trial_starts if bucket else 0,
                new_paid=bucket.new_paid if bucket else 0,
                revenue_usd=round(bucket.revenue_usd, 2) if bucket else 0.0,
            )
        )

    db.add(new_audit(request, admin, "growth_metrics_view", "success", metadata={"days": days}))
    return GrowthMetricsResponse(
        days=days,
        starts_at=starts_at,
        generated_at=now,
        timezone=str(REPORTING_TZ),
        onboarding_retention_days=ONBOARDING_EVENT_RETENTION_DAYS,
        users=GrowthMetricsUsers(
            total=total_users,
            new=len(new_user_days),
            onboarding_completed=onboarding_completed,
            active=active_users,
            onboarding_starts=len(onboarding_start_days) if starts_at >= onboarding_cutoff else None,
        ),
        subscriptions=GrowthMetricsSubscriptions(
            active_trials=store.active_trials,
            active_paid=store.active_paid,
            active_promotional=active_promotional,
            mrr_usd=round(store.mrr_usd, 2),
            trial_starts=store.trial_starts,
            trial_conversions=store.trial_conversions,
            trials_expired=store.trials_expired,
            new_paid=store.new_paid,
            churned_paid=store.churned_paid,
            revenue_usd=round(store.revenue_usd, 2),
            refunds_usd=round(store.refunds_usd, 2),
            proceeds_usd=round(store.proceeds_usd, 2),
            unlinked_store_events=store.unlinked_events,
        ),
        daily=daily,
    )


MONETIZATION_EVENTS = (
    "quota_exhausted",
    "upsell_viewed",
    "upsell_dismissed",
    "free_taste_used",
    "paywall_requested",
    "paywall_closed",
    "paywall_purchased",
    "paywall_restored",
    "paywall_unavailable",
    "paywall_not_presented",
)


def _zone(name: str | None) -> dt.tzinfo:
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return REPORTING_TZ


def _rate(rate: Rate) -> RetentionRate:
    return RetentionRate(eligible=rate.eligible, hits=rate.hits)


def _cohort_response(stats: CohortStats) -> RetentionCohort:
    return RetentionCohort(
        week_start=stats.week_start,
        variant=stats.variant,
        users=stats.users,
        d1=_rate(stats.retention[1]),
        d7=_rate(stats.retention[7]),
        d30=_rate(stats.retention[30]),
        activated=_rate(stats.activated),
        trial_started_7d=_rate(stats.trial_started),
        paid_30d=_rate(stats.paid),
    )


@router.get("/retention", response_model=RetentionMetricsResponse)
async def retention_metrics(
    request: Request,
    weeks: int = Query(8, ge=1, le=26),
    experiment: str | None = Query(None, max_length=64),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> RetentionMetricsResponse:
    """Weekly onboarding cohorts with D1/D7/D30, activation and conversion.

    Aggregated only: never returns user identifiers.
    """
    enforce_admin_rate_limit(request, "retention_metrics", settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE)
    selected = None
    if experiment is not None:
        selected = experiments_registry.EXPERIMENTS.get(experiment)
        if selected is None:
            raise ValidationException("Unknown experiment.")

    now = dt.datetime.now(dt.UTC)
    today = local_day(now)
    starts_on = week_start(today) - dt.timedelta(weeks=weeks - 1)
    # One day of margin: day 0 is computed in each person's own timezone.
    cutoff = dt.datetime.combine(starts_on - dt.timedelta(days=1), dt.time.min, tzinfo=REPORTING_TZ).astimezone(dt.UTC)

    user_rows = (
        await db.execute(
            select(
                User.id,
                User.firebase_uid,
                User.revenuecat_app_user_id,
                User.timezone,
                User.onboarding_completed_at,
            ).where(User.onboarding_completed_at >= cutoff)
        )
    ).all()
    members: list[CohortMember] = []
    for user_id, firebase_uid, revenuecat_id, timezone, completed_at in user_rows:
        completed = _utc(completed_at)
        start_day = completed.astimezone(_zone(timezone)).date()
        if start_day < starts_on:
            continue
        variant = None
        if selected is not None:
            # Cohorts compare people who onboarded while the experiment ran,
            # for whole-base experiments too: their whole journey saw one arm.
            if completed < selected.starts_at or (selected.ends_at is not None and completed >= selected.ends_at):
                continue
            variant = bucket_variant(selected, user_id)
        members.append(
            CohortMember(
                user_id=user_id,
                start_day=start_day,
                completed_at=completed,
                purchase_ids=frozenset(filter(None, (firebase_uid, revenuecat_id))),
                variant=variant,
            )
        )

    active_days: dict[int, set[dt.date]] = {}
    for user_id, day in (
        await db.execute(
            select(Meal.user_id, Meal.local_date)
            .join(User, User.id == Meal.user_id)
            .where(
                User.onboarding_completed_at >= cutoff,
                Meal.confirmed_at.is_not(None),
                Meal.local_date >= starts_on - dt.timedelta(days=1),
            )
            .distinct()
        )
    ).all():
        active_days.setdefault(user_id, set()).add(day)

    event_rows = (
        await db.execute(
            select(
                RevenueCatEvent.id,
                RevenueCatEvent.event_type,
                RevenueCatEvent.app_user_id,
                RevenueCatEvent.environment,
                RevenueCatEvent.processing_status,
                RevenueCatEvent.payload,
                RevenueCatEvent.received_at,
            ).where(RevenueCatEvent.received_at >= cutoff - dt.timedelta(days=1))
        )
    ).all()
    store_events = [
        event
        for event in (
            normalise_event(
                row_id=row_id,
                event_type=event_type,
                app_user_id=app_user_id,
                environment=environment,
                processing_status=processing_status,
                payload=payload,
                received_at=received_at,
            )
            for row_id, event_type, app_user_id, environment, processing_status, payload, received_at in event_rows
        )
        if event is not None
    ]

    weekly, totals = compute_cohorts(members, active_days, store_events, today=today)
    db.add(
        new_audit(
            request,
            admin,
            "retention_metrics_view",
            "success",
            metadata={"weeks": weeks, "experiment": experiment},
        )
    )
    return RetentionMetricsResponse(
        weeks=weeks,
        starts_on=starts_on,
        generated_at=now,
        experiment=experiment,
        variants=list(selected.variant_names) if selected else [],
        available_experiments=sorted(experiments_registry.EXPERIMENTS),
        activation_definition=(
            f"Meals confirmed on at least {ACTIVATION_MIN_ACTIVE_DAYS} distinct days "
            f"in the first {ACTIVATION_WINDOW_DAYS}"
        ),
        cohorts=[_cohort_response(row) for row in weekly],
        totals=[_cohort_response(row) for row in totals],
    )


@router.get("/monetization-events", response_model=MonetizationEventsResponse)
async def monetization_events(
    request: Request,
    days: int = Query(30, ge=1, le=ONBOARDING_EVENT_RETENTION_DAYS),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> MonetizationEventsResponse:
    """Distinct journeys per monetization event and source (gate, quota, profile...)."""
    enforce_admin_rate_limit(request, "monetization_events", settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE)
    now = dt.datetime.now(dt.UTC)
    starts_at = now - dt.timedelta(days=days)
    rows = (
        await db.execute(
            select(
                OnboardingEvent.event_name,
                OnboardingEvent.source,
                OnboardingEvent.step,
                func.count(func.distinct(OnboardingEvent.journey_id)),
            )
            .where(
                OnboardingEvent.occurred_at >= starts_at,
                OnboardingEvent.event_name.in_(MONETIZATION_EVENTS),
            )
            .group_by(OnboardingEvent.event_name, OnboardingEvent.source, OnboardingEvent.step)
        )
    ).all()
    grouped = group_counts(
        (event_name, source or ("onboarding_offer" if step == "offer" else None), count)
        for event_name, source, step, count in rows
    )
    db.add(new_audit(request, admin, "monetization_events_view", "success", metadata={"days": days}))
    return MonetizationEventsResponse(
        days=days,
        starts_at=starts_at,
        generated_at=now,
        sources=[
            MonetizationSourceCounts(source=source, events=events)
            for source, events in sorted(grouped.items(), key=lambda item: -sum(item[1].values()))
        ],
    )


@router.get("/users/search", response_model=UserSearchResponse)
async def search_users(
    request: Request,
    q: str = Query(max_length=255),
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> UserSearchResponse:
    enforce_admin_rate_limit(request, "search", settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE)
    term = q.strip()
    if (not term.isdigit() and len(term) < 3) or not term:
        raise ValidationException("Enter at least 3 characters, or an exact numeric user ID.", "SEARCH_QUERY_TOO_SHORT")
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    conditions = [
        User.email.ilike(pattern, escape="\\"),
        User.firebase_uid.ilike(pattern, escape="\\"),
        User.revenuecat_app_user_id.ilike(pattern, escape="\\"),
    ]
    if term.isdigit():
        conditions.append(User.id == int(term))
    where = or_(*conditions)
    total = int((await db.execute(select(func.count()).select_from(User).where(where))).scalar_one())
    users = (
        await db.scalars(select(User).where(where).order_by(User.created_at.desc()).offset(offset).limit(limit))
    ).all()
    db.add(new_audit(request, admin, "user_search", "success", metadata={"result_count": len(users)}))
    return UserSearchResponse(
        results=[
            UserSearchItemResponse(
                id=user.id,
                email=user.email,
                name=user.name,
                firebase_uid=_abbreviate(user.firebase_uid),
                created_at=user.created_at,
                onboarding_status=user.onboarding_status,
                is_premium=user.is_premium,
                deletion_status=await deletion_status_for(db, user.id),
                access_status=user.access_status,
                access_restriction_expires_at=user.access_restriction_expires_at,
            )
            for user in users
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/users/{user_id}", response_model=UserDetailResponse)
async def get_user_detail(
    user_id: int,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> UserDetailResponse:
    user = await _get_user(db, user_id)
    snapshot = await build_preview_snapshot(db, user)
    db.add(new_audit(request, admin, "user_viewed", "success", target_user_id=user.id, target_identifier=user.email))
    return UserDetailResponse(
        **(await _summary(db, user)).model_dump(),
        inventory=snapshot["inventory"],
        storage_objects=snapshot["storage_objects"],
        subscription=SubscriptionResponse(**snapshot["subscription"]),
    )


async def _revoke_firebase_sessions(firebase_uid: str) -> bool:
    if settings.is_testing:
        return True
    try:
        init_firebase()
        await asyncio.to_thread(firebase_auth.revoke_refresh_tokens, firebase_uid)
        return True
    except Exception as exc:
        logger.exception("admin firebase session revocation failed error_type=%s", type(exc).__name__)
        return False


@router.post("/users/{user_id}/access-restriction", response_model=AccessRestrictionResponse)
async def restrict_user_access(
    user_id: int,
    payload: AccessRestrictionRequest,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> AccessRestrictionResponse:
    enforce_admin_rate_limit(request, "access_restriction", settings.ADMIN_DELETION_RATE_LIMIT_PER_MINUTE)
    user = await _get_user(db, user_id)
    if user.firebase_uid == admin.uid:
        raise ValidationException("Administrators cannot restrict their own account.", "ADMIN_SELF_RESTRICTION")
    if payload.confirmation_value not in {user.email, str(user.id)}:
        raise ValidationException("Confirmation value does not match target user.", "RESTRICTION_CONFIRMATION_MISMATCH")

    expires_at = payload.expires_at
    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=dt.UTC)
    if payload.status == "suspended" and (expires_at is None or expires_at <= dt.datetime.now(dt.UTC)):
        raise ValidationException("A suspension requires a future expiration.", "INVALID_RESTRICTION_EXPIRATION")
    if payload.status == "banned" and expires_at is not None:
        raise ValidationException("A ban cannot have an expiration.", "INVALID_RESTRICTION_EXPIRATION")

    now = dt.datetime.now(dt.UTC)
    user.access_status = payload.status
    user.access_restriction_reason = payload.reason
    user.access_restriction_legal_basis = payload.legal_basis
    user.access_restricted_at = now
    user.access_restriction_expires_at = expires_at
    user.access_restricted_by_admin_uid = admin.uid
    db.add(
        new_audit(
            request,
            admin,
            "user_access_restricted",
            "success",
            target_user_id=user.id,
            target_identifier=user.email,
            metadata={
                "status": payload.status,
                "reason": payload.reason,
                "legal_basis": payload.legal_basis,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
        )
    )
    await db.commit()
    tokens_revoked = await _revoke_firebase_sessions(user.firebase_uid)
    return AccessRestrictionResponse(
        status=user.access_status,
        reason=user.access_restriction_reason,
        legal_basis=user.access_restriction_legal_basis,
        restricted_at=user.access_restricted_at,
        expires_at=user.access_restriction_expires_at,
        firebase_tokens_revoked=tokens_revoked,
    )


@router.post("/users/{user_id}/access-restriction/lift", response_model=AccessRestrictionResponse)
async def lift_user_access_restriction(
    user_id: int,
    payload: LiftAccessRestrictionRequest,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> AccessRestrictionResponse:
    user = await _get_user(db, user_id)
    previous_status = user.access_status
    user.access_status = "active"
    user.access_restriction_reason = None
    user.access_restriction_legal_basis = None
    user.access_restricted_at = None
    user.access_restriction_expires_at = None
    user.access_restricted_by_admin_uid = None
    db.add(
        new_audit(
            request,
            admin,
            "user_access_restored",
            "success",
            target_user_id=user.id,
            target_identifier=user.email,
            metadata={"previous_status": previous_status, "reason": payload.reason},
        )
    )
    await db.commit()
    return AccessRestrictionResponse(
        status="active",
        reason=None,
        legal_basis=None,
        restricted_at=None,
        expires_at=None,
        firebase_tokens_revoked=False,
    )


@router.post(
    "/users/{user_id}/premium/revoke-promotional",
    response_model=RevokePromotionalEntitlementResponse,
)
async def revoke_user_promotional_entitlement(
    user_id: int,
    payload: RevokePromotionalEntitlementRequest,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> RevokePromotionalEntitlementResponse:
    enforce_admin_rate_limit(request, "premium_revoke", settings.ADMIN_DELETION_RATE_LIMIT_PER_MINUTE)
    user = await _get_user(db, user_id)
    if payload.confirmation_value not in {user.email, str(user.id)}:
        raise ValidationException("Confirmation value does not match target user.", "PREMIUM_CONFIRMATION_MISMATCH")
    app_user_id = user.revenuecat_app_user_id or user.firebase_uid
    try:
        subscriber = await RevenueCatClient().revoke_promotional_entitlements(
            app_user_id,
            settings.REVENUECAT_ENTITLEMENT_ID,
        )
    except RevenueCatAPIError as exc:
        raise CalryException(
            "RevenueCat promotional grants could not be revoked.",
            502,
            "REVENUECAT_PROMOTIONAL_REVOKE_FAILED",
        ) from exc

    state = derive_entitlement_state(subscriber, settings.REVENUECAT_ENTITLEMENT_ID)
    await UserRepository(db).update_user_premium_status(
        user=user,
        is_premium=state.is_active,
        premium_entitlement=settings.REVENUECAT_ENTITLEMENT_ID if state.is_active else None,
        premium_expires_at=state.expires_at,
        revenuecat_app_user_id=app_user_id,
        premium_store=state.store,
        premium_product_id=state.product_id,
    )
    db.add(
        new_audit(
            request,
            admin,
            "promotional_entitlement_revoked",
            "success",
            target_user_id=user.id,
            target_identifier=user.email,
            metadata={
                "reason": payload.reason,
                "store_entitlement_remains_active": state.is_active,
                "resulting_store": state.store,
            },
        )
    )
    await db.commit()
    return RevokePromotionalEntitlementResponse(
        promotional_grants_revoked=True,
        entitlement_active=state.is_active,
        store=state.store,
        expiration_date=state.expires_at,
    )


@router.post("/promo-codes", response_model=PromoCodeCreatedResponse, status_code=201)
async def create_promo_code(
    payload: CreatePromoCodeRequest,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> PromoCodeCreatedResponse:
    """Create a free-access code whose plaintext is returned exactly once."""
    enforce_admin_rate_limit(request, "promo_code_create", settings.ADMIN_PROMO_CODE_RATE_LIMIT_PER_MINUTE)
    pepper = settings.PROMO_CODE_PEPPER
    if not pepper:
        raise CalryException(
            "Access-code generation is not configured.",
            503,
            "PROMO_CODE_NOT_CONFIGURED",
        )

    plaintext = generate_promo_code()
    valid_until = (
        dt.datetime.now(dt.UTC) + dt.timedelta(days=payload.valid_days) if payload.valid_days is not None else None
    )
    promo = PromoCode(
        code_digest=promo_code_digest(plaintext, pepper),
        code_hint=promo_code_hint(plaintext),
        kind="free_access",
        grant_duration=payload.grant_duration,
        max_redemptions=payload.max_redemptions,
        valid_until=valid_until,
    )
    db.add(promo)
    await db.flush()
    db.add(
        new_audit(
            request,
            admin,
            "promo_code_created",
            "success",
            metadata={
                "promo_code_id": promo.id,
                "code_hint": promo.code_hint,
                "grant_duration": promo.grant_duration,
                "max_redemptions": promo.max_redemptions,
                "valid_until": valid_until.isoformat() if valid_until else None,
            },
        )
    )
    await db.commit()
    logger.info("admin_promo_code_created promo_code_id=%s admin_uid=%s", promo.id, admin.uid)
    return PromoCodeCreatedResponse(
        id=promo.id,
        code=plaintext,
        code_hint=promo.code_hint,
        grant_duration=promo.grant_duration,
        max_redemptions=promo.max_redemptions,
        valid_until=promo.valid_until,
        created_at=promo.created_at,
    )


@router.get("/users/{user_id}/deletion-preview", response_model=DeletionPreviewResponse)
async def get_deletion_preview(
    user_id: int,
    request: Request,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> DeletionPreviewResponse:
    user = await _get_user(db, user_id)
    snapshot = await build_preview_snapshot(db, user)
    version = preview_version(snapshot)
    db.add(
        new_audit(
            request,
            admin,
            "deletion_preview",
            "success",
            target_user_id=user.id,
            target_identifier=user.email,
            metadata={"preview_version": version},
        )
    )
    return DeletionPreviewResponse(**snapshot, preview_version=version)


@router.post("/users/{user_id}/deletion-jobs", response_model=DeletionJobCreatedResponse, status_code=202)
async def create_deletion_job(
    user_id: int,
    payload: CreateDeletionJobRequest,
    request: Request,
    background: BackgroundTasks,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> DeletionJobCreatedResponse:
    enforce_admin_rate_limit(request, "deletion", settings.ADMIN_DELETION_RATE_LIMIT_PER_MINUTE)
    existing = await db.scalar(
        select(UserDeletionJob).where(UserDeletionJob.idempotency_key == payload.idempotency_key)
    )
    if existing:
        if existing.target_user_id != user_id or existing.requested_by_admin_uid != admin.uid:
            raise CalryException("Idempotency key is already in use.", 409, "IDEMPOTENCY_KEY_CONFLICT")
        return DeletionJobCreatedResponse(job_id=existing.id, status=existing.status)

    user = await _get_user(db, user_id)
    active = await db.scalar(
        select(UserDeletionJob).where(
            UserDeletionJob.target_user_id == user_id,
            UserDeletionJob.status.in_(["pending", "running", "partially_failed"]),
        )
    )
    if active:
        raise CalryException(
            "A deletion job already exists for this user.",
            409,
            "DELETION_JOB_ALREADY_ACTIVE",
            {"job_id": active.id},
        )
    if payload.confirmation_value not in {user.email, str(user.id)}:
        raise ValidationException("Confirmation value does not match target user.", "DELETION_CONFIRMATION_MISMATCH")
    snapshot = await build_preview_snapshot(db, user)
    current_version = preview_version(snapshot)
    if payload.preview_version != current_version:
        raise CalryException("Deletion preview is stale. Review it again.", 409, "DELETION_PREVIEW_STALE")

    user.deletion_in_progress = True
    job = UserDeletionJob(
        target_user_id=user.id,
        target_email=user.email,
        target_firebase_uid=user.firebase_uid,
        target_revenuecat_app_user_id=user.revenuecat_app_user_id,
        requested_by_admin_uid=admin.uid,
        requested_by_admin_email=None,
        reason=payload.reason,
        idempotency_key=payload.idempotency_key,
        preview_snapshot_json=snapshot,
        steps_json=initial_steps(),
    )
    db.add(job)
    await db.flush()
    db.add(
        new_audit(
            request,
            admin,
            "deletion_job_created",
            "success",
            target_user_id=user.id,
            target_identifier=user.email,
            deletion_job_id=job.id,
            metadata={"reason": payload.reason, "preview_version": current_version},
        )
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CalryException("Deletion request conflicts with an existing job.", 409, "DELETION_JOB_CONFLICT") from exc
    background.add_task(process_deletion_job, job.id)
    return DeletionJobCreatedResponse(job_id=job.id, status=job.status)


@router.get("/deletion-jobs/{job_id}", response_model=DeletionJobResponse)
async def get_deletion_job(
    job_id: str,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> DeletionJobResponse:
    job = await db.get(UserDeletionJob, job_id)
    if not job:
        raise NotFoundException("Deletion job not found.", "DELETION_JOB_NOT_FOUND")
    return _job_response(job)


@router.post("/deletion-jobs/{job_id}/retry", response_model=DeletionJobCreatedResponse, status_code=202)
async def retry_deletion_job(
    job_id: str,
    request: Request,
    background: BackgroundTasks,
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> DeletionJobCreatedResponse:
    enforce_admin_rate_limit(request, "deletion", settings.ADMIN_DELETION_RATE_LIMIT_PER_MINUTE)
    job = await db.get(UserDeletionJob, job_id)
    if not job:
        raise NotFoundException("Deletion job not found.", "DELETION_JOB_NOT_FOUND")
    if not _job_response(job).can_retry:
        raise CalryException("Job is active or already completed.", 409, "DELETION_JOB_NOT_RETRYABLE")
    job.status = "pending"
    job.retry_count += 1
    db.add(
        new_audit(
            request,
            admin,
            "deletion_job_retried",
            "success",
            target_user_id=job.target_user_id,
            target_identifier=job.target_email,
            deletion_job_id=job.id,
            metadata={"retry_count": job.retry_count},
        )
    )
    await db.commit()
    background.add_task(process_deletion_job, job.id)
    return DeletionJobCreatedResponse(job_id=job.id, status=job.status)


@router.get("/audit-log", response_model=AuditLogListResponse)
async def get_audit_log(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> AuditLogListResponse:
    total = int((await db.execute(select(func.count()).select_from(AdminAuditLog))).scalar_one())
    entries = (
        await db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.timestamp.desc()).offset(offset).limit(limit))
    ).all()
    return AuditLogListResponse(results=list(entries), total=total)


@router.get("/feedback", response_model=FeedbackListResponse)
async def list_feedback(
    request: Request,
    category: str | None = Query(None, pattern="^(idea|problem|other)$"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> FeedbackListResponse:
    """Notes users sent from Settings → Send feedback, newest first."""
    enforce_admin_rate_limit(request, "feedback", settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE)
    conditions = [AppFeedback.category == category] if category else []
    total = int((await db.execute(select(func.count()).select_from(AppFeedback).where(*conditions))).scalar_one())
    rows = (
        await db.execute(
            select(AppFeedback, User.email)
            .join(User, User.id == AppFeedback.user_id)
            .where(*conditions)
            .order_by(AppFeedback.created_at.desc(), AppFeedback.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    db.add(new_audit(request, admin, "feedback_view", "success", metadata={"result_count": len(rows)}))
    return FeedbackListResponse(
        results=[
            FeedbackItemResponse(
                id=entry.id,
                user_id=entry.user_id,
                user_email=email,
                category=entry.category,
                message=entry.message,
                app_version=entry.app_version,
                platform=entry.platform,
                locale=entry.locale,
                created_at=entry.created_at,
            )
            for entry, email in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )
