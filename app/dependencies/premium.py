import datetime as dt
import logging
import uuid
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_time import client_today
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.models.ai_usage import UserAiUsage
from app.models.user import User
from app.services.premium_service import PremiumService
from app.services.revenuecat_service import RevenueCatAPIError

FREE_HISTORY_DAYS = 7
# AI meal analyses (text, photo, and voice) a free account may start in any
# rolling 7-day window: each analysis comes back exactly 7 days after it was
# used. Barcode scans and saved/recent meals are not counted.
FREE_WEEKLY_AI_CREDITS = 10
AI_QUOTA_WINDOW = dt.timedelta(days=7)
FREE_LEGACY_DAILY_AI_CREDITS = 3
PRO_AI_CREDITS: int | None = None  # unlimited

MEAL_AI_SOURCE_TYPES = ("text", "photo", "voice")
LEGACY_MEAL_AI_SOURCE_TYPES = ("photo", "voice")
TASTE_COMPLETE_DAY_SOURCE = "taste_complete_day"
TASTE_MENU_SCAN_SOURCE = "taste_menu_scan"

QUOTA_POLICY_HEADER = "X-Quota-Policy"
WEEKLY_UNIFIED_QUOTA_POLICY = "weekly_unified"
LEGACY_DAILY_QUOTA_POLICY = "legacy_daily"
_current_quota_policy: ContextVar[str] = ContextVar("ai_quota_policy", default=WEEKLY_UNIFIED_QUOTA_POLICY)


def resolve_quota_policy_from_headers(headers: Mapping[str, str]) -> str:
    """Routes legacy mobile builds (sending X-App-Version without X-Quota-Policy)
    to the legacy daily photo/voice quota until they upgrade."""
    if (headers.get(QUOTA_POLICY_HEADER) or "").strip().lower() == WEEKLY_UNIFIED_QUOTA_POLICY:
        return WEEKLY_UNIFIED_QUOTA_POLICY
    if (headers.get("X-App-Version") or "").strip():
        return LEGACY_DAILY_QUOTA_POLICY
    return WEEKLY_UNIFIED_QUOTA_POLICY


def set_quota_policy(policy: str) -> Token[str]:
    return _current_quota_policy.set(policy)


def reset_quota_policy(token: Token[str]) -> None:
    _current_quota_policy.reset(token)


def current_quota_policy() -> str:
    return _current_quota_policy.get()

AI_QUOTA_EXCEEDED = "AI_QUOTA_EXCEEDED"
FEATURE_LOCKED_PRO = "FEATURE_LOCKED_PRO"
logger = logging.getLogger("app.dependencies.premium")


async def has_premium_access(user: User, db: AsyncSession) -> bool:
    """Resolves cached access consistently, including expiry and test bypass."""
    premium = await PremiumService(db).get_premium_status(user)
    return premium.is_premium


async def has_verified_premium_access(user: User, db: AsyncSession) -> bool:
    """Cached access, re-verified with RevenueCat before denying.

    Covers a purchase whose webhook has not reached us yet without ever
    trusting a client flag. Failed verification remains safely locked.
    """
    service = PremiumService(db)
    premium = await service.get_premium_status(user)
    if not premium.is_premium:
        try:
            premium = await service.refresh_from_revenuecat(user)
        except RevenueCatAPIError as exc:
            logger.info("premium_gate_refresh_unavailable user_id=%s error=%s", user.id, exc)
    return premium.is_premium


async def ensure_pro_feature(user: User, db: AsyncSession, feature: str) -> None:
    """Locks a single Pro feature with a machine-readable code the app can
    turn into a contextual paywall instead of a generic error."""
    if await has_verified_premium_access(user, db):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": FEATURE_LOCKED_PRO,
            "code": FEATURE_LOCKED_PRO,
            "feature": feature,
            "message": "CueBite Pro is required for this feature.",
        },
    )


async def require_premium_user(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Server-side authorization dependency for every CueBite Pro API."""
    if not await has_verified_premium_access(current_user, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CueBite Premium subscription required for this feature.",
        )
    return current_user


def free_history_cutoff(today: dt.date | None = None) -> dt.date:
    return (today or client_today()) - dt.timedelta(days=FREE_HISTORY_DAYS - 1)


async def ensure_history_date_access(
    date_value: dt.date,
    user: User,
    db: AsyncSession,
) -> None:
    """Free accounts may read and edit today plus the previous six days."""
    if date_value >= free_history_cutoff() or await has_verified_premium_access(user, db):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="CueBite Pro is required to access history older than 7 days.",
    )


@dataclass(frozen=True)
class AiQuotaStatus:
    unlimited: bool
    limit: int | None
    used: int
    remaining: int | None
    reset_at: dt.datetime
    period: str = "week"
    free_complete_day_available: bool = False
    free_menu_scan_available: bool = False


def _ai_usage_now() -> dt.datetime:
    # Deliberately UTC, unlike diary days: a quota keyed on the device zone
    # could be refilled by switching timezones. The app shows reset_at locally.
    return dt.datetime.now(dt.UTC)


def _ai_usage_today() -> dt.date:
    return _ai_usage_now().date()


def _as_utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


async def _ai_rolling_usage(db: AsyncSession, user_id: int, now: dt.datetime) -> tuple[int, dt.datetime]:
    """Meal analyses charged in the trailing window (now - 7 days, now], and
    when the next one comes back: the oldest counted analysis + 7 days, or
    now + 7 days when none is counted (when one started now would return)."""
    result = await db.execute(
        select(func.count(UserAiUsage.id), func.min(UserAiUsage.created_at)).where(
            UserAiUsage.user_id == user_id,
            UserAiUsage.created_at > now - AI_QUOTA_WINDOW,
            UserAiUsage.created_at <= now,
            UserAiUsage.source_type.in_(MEAL_AI_SOURCE_TYPES),
        )
    )
    used, oldest = result.one()
    reset_at = (_as_utc(oldest) if oldest is not None else now) + AI_QUOTA_WINDOW
    return int(used), reset_at


async def has_used_free_taste(db: AsyncSession, user_id: int, source_type: str) -> bool:
    existing = await db.execute(
        select(UserAiUsage.id).where(
            UserAiUsage.user_id == user_id,
            UserAiUsage.source_type == source_type,
        ).limit(1)
    )
    return existing.scalar_one_or_none() is not None


async def has_recent_free_taste(
    db: AsyncSession,
    user_id: int,
    source_type: str,
    within: dt.timedelta = dt.timedelta(hours=24),
) -> bool:
    result = await db.execute(
        select(UserAiUsage.created_at)
        .where(
            UserAiUsage.user_id == user_id,
            UserAiUsage.source_type == source_type,
        )
        .order_by(UserAiUsage.created_at.desc())
        .limit(1)
    )
    created_at = result.scalar_one_or_none()
    if created_at is None:
        return False
    return (dt.datetime.now(dt.UTC) - _as_utc(created_at)) <= within


async def ensure_pro_or_free_taste_preview(
    user: User,
    db: AsyncSession,
    *,
    feature: str,
    source_type: str,
) -> bool:
    """Returns True for Pro, False if the user still has their one-time free taste.

    Raises 403 FEATURE_LOCKED_PRO if the free taste was already used and the
    user is still not Pro after re-verifying with RevenueCat.
    """
    if await has_premium_access(user, db):
        return True
    if not await has_used_free_taste(db, user.id, source_type):
        return False
    if await has_verified_premium_access(user, db):
        return True
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": FEATURE_LOCKED_PRO,
            "code": FEATURE_LOCKED_PRO,
            "feature": feature,
            "message": "CueBite Pro is required for this feature.",
        },
    )


async def check_and_consume_free_taste(
    user: User,
    db: AsyncSession,
    *,
    feature: str,
    source_type: str,
) -> str | None:
    """Consumes the user's one-time free taste for a Pro feature, returning its
    refund key, or returns None for Pro users. Raises 403 once already used."""
    if await has_premium_access(user, db):
        return None
    if await has_used_free_taste(db, user.id, source_type):
        if await has_verified_premium_access(user, db):
            return None
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": FEATURE_LOCKED_PRO,
                "code": FEATURE_LOCKED_PRO,
                "feature": feature,
                "message": "CueBite Pro is required for this feature.",
            },
        )
    try:
        async with db.begin_nested():
            db.add(
                UserAiUsage(
                    user_id=user.id,
                    usage_date=_ai_usage_today(),
                    source_type=source_type,
                    request_key=source_type,
                )
            )
    except IntegrityError:
        if await has_verified_premium_access(user, db):
            return None
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": FEATURE_LOCKED_PRO,
                "code": FEATURE_LOCKED_PRO,
                "feature": feature,
                "message": "CueBite Pro is required for this feature.",
            },
        )
    await db.commit()
    return source_type


def _ai_daily_reset_at(today: dt.date) -> dt.datetime:
    return dt.datetime.combine(today + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC)


async def _ai_daily_credits_used(db: AsyncSession, user_id: int, today: dt.date) -> int:
    result = await db.execute(
        select(func.count(UserAiUsage.id)).where(
            UserAiUsage.user_id == user_id,
            UserAiUsage.usage_date == today,
            UserAiUsage.source_type.in_(LEGACY_MEAL_AI_SOURCE_TYPES),
        )
    )
    return int(result.scalar_one())


async def get_ai_quota_status(user: User, db: AsyncSession) -> AiQuotaStatus:
    now = _ai_usage_now()
    today = now.date()
    if current_quota_policy() == LEGACY_DAILY_QUOTA_POLICY:
        reset_at = _ai_daily_reset_at(today)
        used = await _ai_daily_credits_used(db, user.id, today)
        if await has_premium_access(user, db):
            return AiQuotaStatus(
                unlimited=True,
                limit=PRO_AI_CREDITS,
                used=used,
                remaining=None,
                reset_at=reset_at,
                period="day",
                free_complete_day_available=False,
                free_menu_scan_available=False,
            )
        return AiQuotaStatus(
            unlimited=False,
            limit=FREE_LEGACY_DAILY_AI_CREDITS,
            used=used,
            remaining=max(FREE_LEGACY_DAILY_AI_CREDITS - used, 0),
            reset_at=reset_at,
            period="day",
            free_complete_day_available=False,
            free_menu_scan_available=False,
        )

    used, reset_at = await _ai_rolling_usage(db, user.id, now)
    if await has_premium_access(user, db):
        return AiQuotaStatus(
            unlimited=True,
            limit=PRO_AI_CREDITS,
            used=used,
            remaining=None,
            reset_at=reset_at,
            period="week",
            free_complete_day_available=False,
            free_menu_scan_available=False,
        )
    return AiQuotaStatus(
        unlimited=False,
        limit=FREE_WEEKLY_AI_CREDITS,
        used=used,
        remaining=max(FREE_WEEKLY_AI_CREDITS - used, 0),
        reset_at=reset_at,
        period="week",
        free_complete_day_available=not await has_used_free_taste(db, user.id, TASTE_COMPLETE_DAY_SOURCE),
        free_menu_scan_available=not await has_used_free_taste(db, user.id, TASTE_MENU_SCAN_SOURCE),
    )


def new_ai_request_key() -> str:
    return str(uuid.uuid4())


async def check_and_consume_ai_credit(
    user: User,
    db: AsyncSession,
    *,
    source_type: str,
    request_key: str,
) -> bool:
    """Charges one AI analysis to a free account, or raises 403 AI_QUOTA_EXCEEDED.

    Pro accounts are never charged. Idempotent per ``request_key`` (the
    client_request_id when the app sends one): a retry or reconnect of an
    already-charged request passes without consuming again. Commits, so the
    charge is durable before a long-running analysis starts.
    """
    if await has_premium_access(user, db):
        return True

    legacy_daily = current_quota_policy() == LEGACY_DAILY_QUOTA_POLICY
    if legacy_daily and source_type == "text":
        return True

    existing = await db.execute(
        select(UserAiUsage.id).where(UserAiUsage.user_id == user.id, UserAiUsage.request_key == request_key)
    )
    if existing.scalar_one_or_none() is not None:
        return True

    now = _ai_usage_now()
    today = now.date()
    if legacy_daily:
        used = await _ai_daily_credits_used(db, user.id, today)
        if used >= FREE_LEGACY_DAILY_AI_CREDITS:
            if await has_verified_premium_access(user, db):
                return True
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": AI_QUOTA_EXCEEDED,
                    "code": AI_QUOTA_EXCEEDED,
                    "period": "day",
                    "limit": FREE_LEGACY_DAILY_AI_CREDITS,
                    "remaining": 0,
                    "reset_at": _ai_daily_reset_at(today).isoformat(),
                    "message": "Daily free AI analyses used up.",
                },
            )
    else:
        used, reset_at = await _ai_rolling_usage(db, user.id, now)
        if used >= FREE_WEEKLY_AI_CREDITS:
            # A purchase made seconds ago on the paywall may not have reached us
            # through the webhook yet.
            if await has_verified_premium_access(user, db):
                return True
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": AI_QUOTA_EXCEEDED,
                    "code": AI_QUOTA_EXCEEDED,
                    "period": "week",
                    "limit": FREE_WEEKLY_AI_CREDITS,
                    "remaining": 0,
                    "reset_at": reset_at.isoformat(),
                    "message": "Free AI analyses for the last 7 days used up.",
                },
            )

    try:
        async with db.begin_nested():
            db.add(
                UserAiUsage(
                    user_id=user.id,
                    usage_date=today,
                    source_type=source_type,
                    request_key=request_key,
                    created_at=now,
                )
            )
    except IntegrityError:
        # A concurrent retry of the same request charged it first. Only the
        # savepoint is rolled back, so the caller's loaded objects stay valid.
        pass
    await db.commit()
    return True


async def refund_ai_credit(db: AsyncSession, user_id: int, request_key: str | None) -> None:
    """Returns the credit of an analysis that produced no meal (failed,
    timed out in the worker, or cancelled by the user). Commits."""
    if not request_key:
        return
    await db.execute(delete(UserAiUsage).where(UserAiUsage.user_id == user_id, UserAiUsage.request_key == request_key))
    await db.commit()
