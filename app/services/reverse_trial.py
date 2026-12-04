"""Reverse trial: free Pro for people who skip the onboarding offer.

Treatment-arm accounts of ``reverse_trial_v1`` that close the onboarding
paywall without buying receive a short RevenueCat promotional grant. A day
before it ends, an account push invites them to keep Pro. The grant happens in
a worker (``app.tasks.growth``) because RevenueCat calls retry for seconds and
the app fires the "offer handled" request without waiting.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.experiments import REVERSE_TRIAL, is_treatment
from app.models.insight import NotificationDelivery
from app.models.push_device import PushDevice
from app.models.user import User
from app.notifications.copy import push_text
from app.notifications.dispatcher import CATEGORY_ACCOUNT, TypePolicy
from app.repositories.user import UserRepository
from app.services.premium_service import PremiumService
from app.services.revenuecat_service import RevenueCatAPIError, RevenueCatClient, derive_entitlement_state

logger = logging.getLogger("app.services.reverse_trial")

TYPE_REVERSE_TRIAL_ENDING = "reverse_trial_ending"
ENDING_NOTICE = dt.timedelta(hours=24)
# Paywall outcomes after which no trial is given: the person already has Pro.
OWNED_RESULTS = frozenset({"purchased", "restored"})


def _aware(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value


def wants_reverse_trial(user: User, paywall_result: str | None) -> bool:
    """Cheap request-path check before queueing the grant."""
    # Older app builds send no paywall_result and cannot explain the trial,
    # so they never get one.
    return (
        paywall_result is not None
        and paywall_result not in OWNED_RESULTS
        and user.reverse_trial_granted_at is None
        and is_treatment(user, REVERSE_TRIAL)
    )


async def grant_reverse_trial(
    db: AsyncSession,
    user: User,
    *,
    paywall_result: str | None,
    revenuecat_client: RevenueCatClient | None = None,
    now: dt.datetime | None = None,
) -> str:
    """Grants the trial once. Returns an outcome label for logs and tests."""
    now = now or dt.datetime.now(dt.UTC)
    if not wants_reverse_trial(user, paywall_result):
        return "not_eligible"
    client = revenuecat_client or RevenueCatClient()
    if not client.is_configured:
        return "revenuecat_unconfigured"

    # The purchase webhook may not have arrived yet: ask RevenueCat directly.
    try:
        premium = await PremiumService(db, client).refresh_from_revenuecat(user)
    except RevenueCatAPIError as exc:
        logger.warning("reverse_trial_refresh_failed user_id=%s error=%s", user.id, exc)
        return "verification_failed"
    if premium.is_premium:
        return "already_premium"

    try:
        customer_info = await client.grant_promotional_entitlement(
            user.firebase_uid,
            settings.REVENUECAT_ENTITLEMENT_ID,
            duration=settings.REVERSE_TRIAL_DURATION,
        )
    except RevenueCatAPIError as exc:
        logger.error("reverse_trial_grant_failed user_id=%s error=%s", user.id, exc)
        return "grant_failed"
    entitlement = derive_entitlement_state(customer_info, settings.REVENUECAT_ENTITLEMENT_ID, now=now)
    if not entitlement.is_active:
        logger.error("reverse_trial_grant_inactive user_id=%s", user.id)
        return "grant_inactive"

    user.reverse_trial_granted_at = now
    user.reverse_trial_expires_at = entitlement.expires_at
    await UserRepository(db).update_user_premium_status(
        user=user,
        is_premium=True,
        premium_entitlement=settings.REVENUECAT_ENTITLEMENT_ID,
        premium_expires_at=entitlement.expires_at,
        revenuecat_app_user_id=user.firebase_uid,
        premium_store=entitlement.store or "promotional",
        premium_product_id=entitlement.product_id,
    )
    await db.commit()
    logger.info("reverse_trial_granted user_id=%s expires_at=%s", user.id, entitlement.expires_at)
    await schedule_ending_notice(db, user, now=now)
    return "granted"


async def schedule_ending_notice(db: AsyncSession, user: User, *, now: dt.datetime) -> NotificationDelivery | None:
    expires_at = user.reverse_trial_expires_at
    if expires_at is None or not settings.PUSH_NOTIFICATIONS_ENABLED:
        return None
    if not await db.scalar(select(PushDevice.id).where(PushDevice.user_id == user.id).limit(1)):
        return None
    from app.notifications.dispatcher import build_dispatcher

    return await build_dispatcher(db).enqueue(
        user,
        notification_type=TYPE_REVERSE_TRIAL_ENDING,
        category=CATEGORY_ACCOUNT,
        title=push_text(user.locale, "reverse_trial_ending.title"),
        body=push_text(user.locale, "reverse_trial_ending.body"),
        data={"type": TYPE_REVERSE_TRIAL_ENDING},
        idempotency_key=f"{TYPE_REVERSE_TRIAL_ENDING}:{user.id}",
        not_before=max(now, _aware(expires_at) - ENDING_NOTICE),
        now=now,
    )


class ReverseTrialEndingPolicy(TypePolicy):
    """Only remind people who are still on the free grant and have not ended it."""

    notification_type = TYPE_REVERSE_TRIAL_ENDING

    def __init__(self, db: AsyncSession):
        self.db = db

    async def can_revive(self, delivery: NotificationDelivery) -> bool:
        return False

    async def state_reason(self, delivery, user, *, now) -> str | None:
        expires_at = user.reverse_trial_expires_at
        if expires_at is None or _aware(expires_at) <= now:
            return "stale"
        if (user.premium_store or "").lower() not in ("", "promotional"):
            return "already_subscribed"
        return None
