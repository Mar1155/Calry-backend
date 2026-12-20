import datetime as dt
import logging
from collections import Counter
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import desc, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.ai.providers.openrouter import OpenRouterProvider
from app.core.client_time import client_today
from app.core.config import settings
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.dependencies.premium import require_premium_user
from app.insights import FeatureExtractor, FeatureSnapshot, InsightEngine
from app.insights.snapshot_service import InsightSnapshotService
from app.models.daily_summary import DailySummary
from app.models.insight import ProactiveInsight
from app.models.meal import Meal
from app.models.user import User
from app.schemas.insights import (
    InsightAnalyticsEventRequest,
    InsightFeedbackRequest,
    InsightNotificationPreferenceResponse,
    InsightNotificationPreferenceUpdate,
    InsightStoriesResponse,
    PatternInsightsResponse,
    ProactiveInsightResponse,
    ProactiveInsightUnreadResponse,
    StoryEvidence,
    WeeklyReportResponse,
)
from app.services.consent_service import ai_processing_withdrawn
from app.services.insight_teaser import (
    InsightAccess,
    present,
    require_insight_access,
    require_weekly_report_access,
)

logger = logging.getLogger("app.api.insights")
router = APIRouter()


@router.get("/insights/diary/unread", response_model=ProactiveInsightUnreadResponse)
async def get_unread_insight_count(
    access: InsightAccess = Depends(require_insight_access),
    db: AsyncSession = Depends(get_db),
) -> ProactiveInsightUnreadResponse:
    count = await db.scalar(
        select(func.count(ProactiveInsight.id)).where(
            ProactiveInsight.user_id == access.user.id,
            ProactiveInsight.read_at.is_(None),
            ProactiveInsight.superseded_at.is_(None),
        )
    )
    return ProactiveInsightUnreadResponse(unread_count=int(count or 0))


@router.get("/insights/diary", response_model=list[ProactiveInsightResponse])
async def get_insight_diary(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=30, ge=1, le=100),
    access: InsightAccess = Depends(require_insight_access),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    insights = (
        await db.scalars(
            select(ProactiveInsight)
            .where(ProactiveInsight.user_id == access.user.id)
            .order_by(desc(ProactiveInsight.created_at), desc(ProactiveInsight.id))
            .offset(skip)
            .limit(limit)
        )
    ).all()
    return [present(insight, access) for insight in insights]


@router.get("/insights/diary/{insight_id}", response_model=ProactiveInsightResponse)
async def get_diary_insight(
    insight_id: str,
    access: InsightAccess = Depends(require_insight_access),
    db: AsyncSession = Depends(get_db),
) -> ProactiveInsight:
    insight = await db.scalar(
        select(ProactiveInsight).where(
            ProactiveInsight.id == insight_id,
            ProactiveInsight.user_id == access.user.id,
        )
    )
    if insight is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Insight not found.")
    access.ensure_unlocked(insight)
    return insight


@router.patch("/insights/diary/{insight_id}/feedback", response_model=ProactiveInsightResponse)
async def update_insight_feedback(
    insight_id: str,
    payload: InsightFeedbackRequest,
    access: InsightAccess = Depends(require_insight_access),
    db: AsyncSession = Depends(get_db),
) -> ProactiveInsight:
    current_user = access.user
    insight = await db.scalar(select(ProactiveInsight).where(
        ProactiveInsight.id == insight_id, ProactiveInsight.user_id == current_user.id,
    ).with_for_update())
    if insight is None:
        raise HTTPException(status_code=404, detail="Insight not found.")
    access.ensure_unlocked(insight)
    if insight.helpful != payload.helpful:
        insight.helpful = payload.helpful
        from app.proactive_insights.analytics import InsightAnalytics
        await InsightAnalytics(db).record(
            user_id=current_user.id, insight=insight, event_name="insight_feedback_changed",
            source="app", metadata={"helpful": payload.helpful},
        )
        await db.flush()
    return insight


@router.patch("/insights/diary/{insight_id}/read", response_model=ProactiveInsightResponse)
async def mark_diary_insight_read(
    insight_id: str,
    access: InsightAccess = Depends(require_insight_access),
    db: AsyncSession = Depends(get_db),
) -> dict:
    current_user = access.user
    insight = await db.scalar(
        select(ProactiveInsight).where(
            ProactiveInsight.id == insight_id,
            ProactiveInsight.user_id == current_user.id,
        )
    )
    if insight is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Insight not found.")
    if insight.read_at is None:
        insight.read_at = dt.datetime.now(dt.UTC)
        await db.flush()
        from app.proactive_insights.analytics import InsightAnalytics

        await InsightAnalytics(db).record(
            user_id=current_user.id,
            event_name="insight_marked_read",
            insight=insight,
            source="app",
            event_id=f"{insight.id}:insight_marked_read",
        )
    # A locked teaser can be marked seen, but its body stays withheld.
    return present(insight, access)


@router.get("/insights/preferences", response_model=InsightNotificationPreferenceResponse)
async def get_insight_notification_preferences(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.proactive_insights.notifications import InsightNotificationService

    return await InsightNotificationService(db).preferences(current_user.id)


@router.patch("/insights/preferences", response_model=InsightNotificationPreferenceResponse)
async def update_insight_notification_preferences(
    payload: InsightNotificationPreferenceUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.proactive_insights.analytics import InsightAnalytics
    from app.proactive_insights.notifications import InsightNotificationService, validate_timezone

    service = InsightNotificationService(db)
    preference = await service.preferences(current_user.id)
    values = payload.model_dump(exclude_unset=True)
    if "disabled_categories" in values:
        from app.notifications.dispatcher import OPTIONAL_CATEGORIES

        requested = values["disabled_categories"] or []
        unknown = sorted(set(requested) - OPTIONAL_CATEGORIES)
        if unknown:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown notification categories: {', '.join(unknown)}",
            )
        values["disabled_categories"] = sorted(set(requested))
    if "timezone" in values:
        try:
            validate_timezone(values["timezone"])
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
    changed = {
        key: value
        for key, value in values.items()
        if getattr(preference, key) != value
    }
    for key, value in changed.items():
        setattr(preference, key, value)
    if not changed:
        return preference
    preference.updated_at = dt.datetime.now(dt.UTC)
    await db.flush()
    from app.notifications.devices import PushDeviceService

    if await PushDeviceService(db).has_devices(current_user.id):
        await service.reschedule_suppressed(current_user, now=dt.datetime.now(dt.UTC))
    await InsightAnalytics(db).record(
        user_id=current_user.id,
        event_name="notification_preferences_changed",
        source="app",
        metadata={
            "changed_fields": sorted(changed),
            **(
                {"proactive_enabled": preference.proactive_enabled}
                if "proactive_enabled" in changed
                else {}
            ),
        },
    )
    return preference


@router.post("/insights/analytics", status_code=status.HTTP_204_NO_CONTENT)
async def record_insight_analytics(
    payload: InsightAnalyticsEventRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    from app.proactive_insights.analytics import InsightAnalytics

    insight = None
    if payload.insight_id:
        insight = await db.scalar(
            select(ProactiveInsight).where(
                ProactiveInsight.id == payload.insight_id,
                ProactiveInsight.user_id == current_user.id,
            )
        )
        if insight is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Insight not found.")
    delivery_id = payload.metadata.get("delivery_id")
    if payload.event_name == "notification_opened" and isinstance(delivery_id, int):
        from app.models.insight import NotificationDelivery

        delivery = await db.scalar(
            select(NotificationDelivery).where(
                NotificationDelivery.id == delivery_id,
                NotificationDelivery.user_id == current_user.id,
            )
        )
        if delivery is not None and delivery.opened_at is None:
            delivery.opened_at = dt.datetime.now(dt.UTC)
    try:
        await InsightAnalytics(db).record(
            user_id=current_user.id,
            event_name=payload.event_name,
            insight=insight,
            source=payload.source,
            metadata=payload.metadata,
            event_id=payload.event_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


async def _load_features(
    db: AsyncSession,
    user: User,
    *,
    period_days: int,
    end_date: dt.date,
) -> tuple[FeatureSnapshot, list[Meal]]:
    start_date = end_date - dt.timedelta(days=period_days - 1)

    summary_result = await db.execute(
        select(DailySummary).where(
            DailySummary.user_id == user.id,
            DailySummary.date >= start_date,
            DailySummary.date <= end_date,
        )
    )
    meal_result = await db.execute(
        select(Meal).where(
            Meal.user_id == user.id,
            Meal.local_date >= start_date,
            Meal.local_date <= end_date,
        )
    )
    summaries = list(summary_result.scalars().all())
    meals = list(meal_result.scalars().all())
    snapshot = FeatureExtractor.extract(
        period_days=period_days,
        end_date=end_date,
        calorie_goal=user.daily_calorie_goal,
        summaries=summaries,
        meals=meals,
        current_weight_kg=user.weight_kg,
        protein_goal_g=user.daily_protein_goal,
        carbs_goal_g=user.daily_carbs_goal,
        fat_goal_g=user.daily_fat_goal,
    )
    return snapshot, meals


@router.get("/summary/weekly", response_model=WeeklyReportResponse)
async def get_weekly_report(
    current_user: User = Depends(require_premium_user),
    db: AsyncSession = Depends(get_db),
    accept_language: Annotated[str | None, Header()] = None,
) -> WeeklyReportResponse:
    """Returns deterministic weekly metrics plus one voiced verified pattern."""
    snapshot, meals = await _load_features(db, current_user, period_days=7, end_date=client_today())
    logged_days = snapshot.logged_days

    meal_names = [meal.meal_name for meal in meals if meal.meal_name]
    most_common_meal = Counter(meal_names).most_common(1)[0][0] if meal_names else None
    calories = [day.calories for day in logged_days]
    days_within_target = sum(day.within_goal for day in logged_days)

    patterns = InsightEngine().generate(snapshot, limit=1)
    observation = await OpenRouterProvider().generate_weekly_observation(
        patterns[0] if patterns and not ai_processing_withdrawn(current_user) else None,
        days_analyzed=7,
        locale=accept_language or "en",
    )

    return WeeklyReportResponse(
        average_calories=snapshot.average_calories,
        days_within_target=days_within_target,
        highest_calories=max(calories, default=0),
        lowest_calories=min(calories, default=0),
        most_frequent_meal=most_common_meal,
        days_logged=snapshot.days_logged,
        ai_observation=observation,
    )


@router.get("/insights/patterns", response_model=PatternInsightsResponse)
async def get_pattern_insights(
    current_user: User = Depends(require_premium_user),
    db: AsyncSession = Depends(get_db),
    accept_language: Annotated[str | None, Header()] = None,
) -> PatternInsightsResponse:
    """Voices at most four patterns already verified by deterministic detectors."""
    snapshot, _ = await _load_features(db, current_user, period_days=30, end_date=client_today())
    verified_patterns = InsightEngine().generate(snapshot, limit=4)
    insights = await OpenRouterProvider().generate_pattern_insights(
        [] if ai_processing_withdrawn(current_user) else verified_patterns,
        locale=accept_language or "en",
    )
    return PatternInsightsResponse(
        patterns=insights,
        days_logged=snapshot.days_logged,
        period_days=snapshot.period_days,
    )


@router.get("/insights/stories", response_model=InsightStoriesResponse)
async def get_insight_stories(
    scope: str = Query(default="rolling_30d", pattern="^(rolling_30d|weekly_current)$"),
    current_user: User = Depends(require_premium_user),
    db: AsyncSession = Depends(get_db),
    accept_language: Annotated[str | None, Header()] = None,
) -> InsightStoriesResponse:
    if not settings.ENABLE_VERSIONED_INSIGHT_SNAPSHOTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Versioned insights are disabled.")
    return await InsightSnapshotService(db).get_stories(
        current_user,
        scope=scope,
        locale=accept_language or "en",
    )


@router.get("/insights/stories/{story_id}/evidence", response_model=list[StoryEvidence])
async def get_story_evidence(
    story_id: str,
    current_user: User = Depends(require_premium_user),
    db: AsyncSession = Depends(get_db),
) -> list[StoryEvidence]:
    if not settings.ENABLE_VERSIONED_INSIGHT_SNAPSHOTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Versioned insights are disabled.")
    evidence = await InsightSnapshotService(db).story_evidence(current_user.id, story_id)
    if evidence is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Insight story not found.")
    return [StoryEvidence.model_validate(item) for item in evidence]


@router.get("/reports/weekly/current", response_model=InsightStoriesResponse)
async def get_current_weekly_stories(
    current_user: User = Depends(require_weekly_report_access),
    db: AsyncSession = Depends(get_db),
    accept_language: Annotated[str | None, Header()] = None,
) -> InsightStoriesResponse:
    if not settings.ENABLE_VERSIONED_INSIGHT_SNAPSHOTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Versioned insights are disabled.")
    return await InsightSnapshotService(db).get_stories(
        current_user,
        scope="weekly_current",
        locale=accept_language or "en",
    )


@router.get("/reports/weekly/{period_start}", response_model=InsightStoriesResponse)
async def get_closed_weekly_stories(
    period_start: dt.date,
    current_user: User = Depends(require_premium_user),
    db: AsyncSession = Depends(get_db),
    accept_language: Annotated[str | None, Header()] = None,
) -> InsightStoriesResponse:
    if not settings.ENABLE_VERSIONED_INSIGHT_SNAPSHOTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Versioned insights are disabled.")
    try:
        return await InsightSnapshotService(db).get_stories(
            current_user,
            scope="weekly_closed",
            locale=accept_language or "en",
            period_start=period_start,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
