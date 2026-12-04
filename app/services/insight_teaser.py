"""Free insight teaser and first free weekly report (``free_insights_v1``).

Free accounts in the treatment arm get proactive insights too. The first
insight of each UTC week (Monday 00:00) is theirs to read and may be pushed;
later ones that week are shown locked, with the title as a teaser and the
body withheld, and never pushed. The same arm may open one weekly report for
free; it stays readable for the rest of that week.
"""

from __future__ import annotations

import datetime as dt

from fastapi import Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import experiments as experiments_registry
from app.core.experiments import FREE_INSIGHTS, is_treatment
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.dependencies.premium import FEATURE_LOCKED_PRO, has_premium_access, has_verified_premium_access
from app.models.ai_usage import UserAiUsage
from app.models.insight import ProactiveInsight
from app.models.user import User
from app.schemas.insights import ProactiveInsightResponse

FREE_WEEKLY_UNLOCKED_INSIGHTS = 1
# Locked teasers still cost a generation; a few a week are enough to show
# what Pro keeps finding.
FREE_WEEKLY_INSIGHT_CAP = 3
LOCKED_NOTIFICATION_STATUS = "locked"
TASTE_WEEKLY_REPORT_SOURCE = "taste_weekly_report"


def free_insights_running() -> bool:
    """On for everyone, or a running experiment."""
    if experiments_registry.is_launched(FREE_INSIGHTS):
        return True
    experiment = experiments_registry.EXPERIMENTS.get(FREE_INSIGHTS)
    return experiment is not None and experiment.active


def in_free_insights(user: User) -> bool:
    """Free insights need an app build that can show a locked entry."""
    return user.growth_client_seen_at is not None and is_treatment(user, FREE_INSIGHTS)


def week_start(moment: dt.datetime) -> dt.datetime:
    moment = moment.replace(tzinfo=dt.UTC) if moment.tzinfo is None else moment.astimezone(dt.UTC)
    day = moment.date() - dt.timedelta(days=moment.weekday())
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)


def locked_error(feature: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": FEATURE_LOCKED_PRO,
            "code": FEATURE_LOCKED_PRO,
            "feature": feature,
            "message": "CueBite Pro is required for this feature.",
        },
    )


async def insights_this_week(db: AsyncSession, user_id: int, *, now: dt.datetime) -> int:
    count = await db.scalar(
        select(func.count(ProactiveInsight.id)).where(
            ProactiveInsight.user_id == user_id,
            ProactiveInsight.created_at >= week_start(now),
        )
    )
    return int(count or 0)


async def unlocked_insight_ids(db: AsyncSession, user_id: int) -> set[str]:
    """The earliest insight of every week; stable as later ones arrive."""
    rows = (
        await db.execute(
            select(ProactiveInsight.id, ProactiveInsight.created_at)
            .where(ProactiveInsight.user_id == user_id)
            .order_by(ProactiveInsight.created_at, ProactiveInsight.id)
        )
    ).all()
    unlocked: dict[dt.datetime, list[str]] = {}
    for insight_id, created_at in rows:
        ids = unlocked.setdefault(week_start(created_at), [])
        if len(ids) < FREE_WEEKLY_UNLOCKED_INSIGHTS:
            ids.append(insight_id)
    return {insight_id for ids in unlocked.values() for insight_id in ids}


class InsightAccess:
    """Who is asking for the diary, and which entries they may read."""

    def __init__(self, user: User, *, premium: bool, unlocked: set[str] | None = None):
        self.user = user
        self.premium = premium
        self._unlocked = unlocked or set()

    def is_locked(self, insight: ProactiveInsight) -> bool:
        return not self.premium and insight.id not in self._unlocked

    def ensure_unlocked(self, insight: ProactiveInsight) -> None:
        if self.is_locked(insight):
            raise locked_error("insight_diary")


async def require_insight_access(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InsightAccess:
    """Pro, or a free account in the teaser arm; everyone else gets the old 403."""
    if await has_premium_access(current_user, db):
        return InsightAccess(current_user, premium=True)
    if in_free_insights(current_user):
        return InsightAccess(current_user, premium=False, unlocked=await unlocked_insight_ids(db, current_user.id))
    if await has_verified_premium_access(current_user, db):
        return InsightAccess(current_user, premium=True)
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="CueBite Premium subscription required for this feature.",
    )


def present(insight: ProactiveInsight, access: InsightAccess) -> dict:
    """Response payload for one diary entry; locked ones keep only a teaser."""
    payload = ProactiveInsightResponse.model_validate(insight).model_dump()
    if access.is_locked(insight):
        payload.update(body="", evidence_json={}, locked=True)
    return payload


async def free_weekly_report_allowed(db: AsyncSession, user: User, *, now: dt.datetime | None = None) -> bool:
    """The teaser arm's one free weekly report: claimed on first open, then
    readable until the week it was claimed in ends."""
    if not in_free_insights(user):
        return False
    now = now or dt.datetime.now(dt.UTC)
    used_on = await db.scalar(
        select(UserAiUsage.usage_date).where(
            UserAiUsage.user_id == user.id,
            UserAiUsage.source_type == TASTE_WEEKLY_REPORT_SOURCE,
        ).limit(1)
    )
    if used_on is None:
        try:
            async with db.begin_nested():
                db.add(
                    UserAiUsage(
                        user_id=user.id,
                        usage_date=now.date(),
                        source_type=TASTE_WEEKLY_REPORT_SOURCE,
                        request_key=TASTE_WEEKLY_REPORT_SOURCE,
                    )
                )
            await db.commit()
            return True
        except IntegrityError:
            used_on = now.date()
    return used_on >= week_start(now).date()


async def require_weekly_report_access(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Pro, or the teaser arm's one free weekly report."""
    if await has_premium_access(current_user, db):
        return current_user
    if await free_weekly_report_allowed(db, current_user):
        return current_user
    if await has_verified_premium_access(current_user, db):
        return current_user
    raise locked_error("weekly_report")
