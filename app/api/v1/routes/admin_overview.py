"""Admin landing page and the browsable lists behind it.

The overview is aggregated only. The lists show who signed up, which access
codes exist and which deletion jobs ran, so nothing needs an exact id first.
"""

import datetime as dt

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import and_, distinct, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.routes.admin_scans import ESTIMATE_TYPES
from app.core.config import settings
from app.dependencies.admin import AdminIdentity, enforce_admin_rate_limit, get_current_admin, new_audit
from app.dependencies.db import get_db
from app.models.admin import UserDeletionJob
from app.models.app_feedback import AppFeedback
from app.models.inference import AIInferenceLog
from app.models.meal import Meal
from app.models.onboarding_event import OnboardingEvent
from app.models.promo_code import PromoCode
from app.models.user import User
from app.schemas.admin import (
    ComparedAmount,
    ComparedCount,
    DeletionJobListResponse,
    OverviewAttention,
    OverviewFunnel,
    OverviewMetrics,
    OverviewNow,
    OverviewPoint,
    OverviewResponse,
    PromoCodeListResponse,
    UserListResponse,
    UserListState,
)
from app.services.admin_metrics import (
    count_by_bucket,
    count_new_purchasers,
    has_logged_meal,
    load_store_events,
    meal_totals,
    onboarding_starts,
    user_list_items,
    user_totals,
    window_response,
)
from app.services.reporting_window import ReportingPeriod, ReportingWindow, resolve_window
from app.services.subscription_metrics import compute_store_metrics

router = APIRouter()

# Mirrors the raw onboarding-event retention enforced in routes/onboarding.py.
ONBOARDING_EVENT_RETENTION = dt.timedelta(days=30)


async def _scan_counts(db: AsyncSession, window: ReportingWindow):
    current = window.contains(AIInferenceLog.created_at)
    previous = window.previous_contains(AIInferenceLog.created_at)
    failed = AIInferenceLog.success.is_(False)
    return (
        await db.execute(
            select(
                func.count(AIInferenceLog.id).filter(current).label("total"),
                func.count(AIInferenceLog.id).filter(previous).label("total_previous"),
                func.count(AIInferenceLog.id).filter(current, failed).label("failed"),
                func.count(AIInferenceLog.id).filter(previous, failed).label("failed_previous"),
            ).where(
                AIInferenceLog.created_at >= window.previous_starts_at,
                AIInferenceLog.created_at < window.ends_at,
                AIInferenceLog.input_type.in_(ESTIMATE_TYPES),
            )
        )
    ).one()


async def _stuck_deletion_jobs(db: AsyncSession, now: dt.datetime) -> int:
    stale = now - dt.timedelta(seconds=settings.ADMIN_DELETION_STALE_SECONDS)
    return int(
        await db.scalar(
            select(func.count(UserDeletionJob.id)).where(
                or_(
                    UserDeletionJob.status == "partially_failed",
                    and_(UserDeletionJob.status == "pending", UserDeletionJob.created_at < stale),
                    and_(UserDeletionJob.status == "running", UserDeletionJob.started_at < stale),
                )
            )
        )
        or 0
    )


@router.get("/overview", response_model=OverviewResponse)
async def overview(
    request: Request,
    period: ReportingPeriod = "today",
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> OverviewResponse:
    """Everything worth knowing about a period at a glance. Never returns identifiers."""
    enforce_admin_rate_limit(request, "overview", settings.ADMIN_SEARCH_RATE_LIMIT_PER_MINUTE)
    window = resolve_window(period)
    users = await user_totals(db, window)
    meals = await meal_totals(db, window)
    signups_by_bucket = await count_by_bucket(db, window, User.created_at)
    meals_by_bucket = await count_by_bucket(db, window, Meal.confirmed_at)
    scans = await _scan_counts(db, window)

    events = await load_store_events(db)
    store = compute_store_metrics(events, now=window.now, starts_at=window.starts_at, ends_at=window.ends_at)
    previous = compute_store_metrics(
        events, now=window.now, starts_at=window.previous_starts_at, ends_at=window.previous_ends_at
    )

    opened = None
    if window.starts_at >= window.now - ONBOARDING_EVENT_RETENTION:
        opened = await onboarding_starts(db, window)

    feedback, problems = (
        await db.execute(
            select(
                func.count(AppFeedback.id),
                func.count(AppFeedback.id).filter(AppFeedback.category == "problem"),
            ).where(window.contains(AppFeedback.created_at))
        )
    ).one()
    paywall_unavailable = await db.scalar(
        select(func.count(distinct(OnboardingEvent.journey_id))).where(
            window.contains(OnboardingEvent.occurred_at),
            OnboardingEvent.event_name == "paywall_unavailable",
        )
    )

    result = OverviewResponse(
        window=window_response(window),
        generated_at=window.now,
        metrics=OverviewMetrics(
            signups=ComparedCount(value=users.new, previous=users.new_previous),
            active_users=ComparedCount(value=meals.active_users, previous=meals.active_users_previous),
            meals=ComparedCount(value=meals.meals, previous=meals.meals_previous),
            scans=ComparedCount(value=scans.total, previous=scans.total_previous),
            scans_failed=ComparedCount(value=scans.failed, previous=scans.failed_previous),
            trial_starts=ComparedCount(value=store.trial_starts, previous=previous.trial_starts),
            new_paid=ComparedCount(value=store.new_paid, previous=previous.new_paid),
            revenue_usd=ComparedAmount(value=round(store.revenue_usd, 2), previous=round(previous.revenue_usd, 2)),
        ),
        funnel=OverviewFunnel(
            opened=opened,
            signed_up=users.new,
            onboarded=users.new_onboarded,
            first_meal=users.new_with_meal,
            upgraded=await count_new_purchasers(db, window, events),
        ),
        now=OverviewNow(
            total_users=users.total,
            active_paid=store.active_paid,
            active_trials=store.active_trials,
            active_promotional=users.promotional,
            mrr_usd=round(store.mrr_usd, 2),
        ),
        attention=OverviewAttention(
            failed_scans=scans.failed,
            new_feedback=feedback,
            reported_problems=problems,
            paywall_unavailable=int(paywall_unavailable or 0),
            unlinked_store_events=store.unlinked_events,
            stuck_deletion_jobs=await _stuck_deletion_jobs(db, window.now),
        ),
        series=[
            OverviewPoint(starts_at=start, signups=signups_by_bucket[start], meals=meals_by_bucket[start])
            for start in window.buckets()
        ],
    )
    db.add(new_audit(request, admin, "overview_view", "success", metadata={"period": period}))
    return result


@router.get("/users", response_model=UserListResponse)
async def list_users(
    request: Request,
    period: ReportingPeriod = "today",
    everyone: bool = Query(False, description="Ignore the period and list every account."),
    state: UserListState = "all",
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> UserListResponse:
    """People who signed up in the period, newest first, with how far they got."""
    enforce_admin_rate_limit(request, "user_list", settings.ADMIN_SCAN_RATE_LIMIT_PER_MINUTE)
    window = None if everyone else resolve_window(period)
    in_period = window.contains(User.created_at) if window else true()
    states = {
        "onboarded": User.onboarding_completed_at.is_not(None),
        "logged_meal": has_logged_meal(),
        "no_meal": ~has_logged_meal(),
        "premium": User.is_premium.is_(True),
    }
    row = (
        await db.execute(
            select(
                func.count(User.id).label("all"),
                *(func.count(User.id).filter(condition).label(name) for name, condition in states.items()),
            ).where(in_period)
        )
    ).one()
    counts = dict(row._mapping)

    statement = select(User).where(in_period)
    if state != "all":
        statement = statement.where(states[state])
    users = (
        await db.scalars(statement.order_by(User.created_at.desc(), User.id.desc()).offset(offset).limit(limit))
    ).all()
    results = await user_list_items(db, users)
    db.add(
        new_audit(
            request,
            admin,
            "user_list_viewed",
            "success",
            metadata={
                "period": "all" if everyone else period,
                "state": state,
                "offset": offset,
                "result_count": len(results),
            },
        )
    )
    return UserListResponse(
        window=window_response(window) if window else None,
        results=results,
        total=counts[state],
        counts=counts,
        limit=limit,
        offset=offset,
    )


@router.get("/promo-codes", response_model=PromoCodeListResponse)
async def list_promo_codes(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> PromoCodeListResponse:
    """Existing access codes and how often each was used. Only the hint is known."""
    total = int(await db.scalar(select(func.count(PromoCode.id))) or 0)
    codes = (
        await db.scalars(
            select(PromoCode).order_by(PromoCode.created_at.desc(), PromoCode.id.desc()).offset(offset).limit(limit)
        )
    ).all()
    return PromoCodeListResponse(results=list(codes), total=total)


@router.get("/deletion-jobs", response_model=DeletionJobListResponse)
async def list_deletion_jobs(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: AdminIdentity = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> DeletionJobListResponse:
    """Deletion jobs, newest first. Completed jobs keep no email address."""
    total = int(await db.scalar(select(func.count(UserDeletionJob.id))) or 0)
    jobs = (
        await db.scalars(
            select(UserDeletionJob).order_by(UserDeletionJob.created_at.desc()).offset(offset).limit(limit)
        )
    ).all()
    return DeletionJobListResponse(results=list(jobs), total=total)
