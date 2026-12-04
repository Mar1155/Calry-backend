import datetime as dt

from pydantic import BaseModel, Field


class PremiumSyncRequest(BaseModel):
    is_premium: bool
    entitlement: str | None = None
    expires_at: dt.datetime | None = None
    revenuecat_app_user_id: str


class PremiumStatusResponse(BaseModel):
    is_premium: bool
    entitlement: str | None = None
    expires_at: dt.datetime | None = None
    source: str
    store: str | None = None
    product_id: str | None = None
    last_verified_at: dt.datetime | None = None


class PromoCodeRedeemRequest(BaseModel):
    code: str = Field(min_length=4, max_length=128)


class PromoCodeRedeemResponse(PremiumStatusResponse):
    redeemed: bool
    message: str


class AiQuotaResponse(BaseModel):
    """Free AI analyses (text, photo, voice) in the rolling 7-day window plus one-time tastes.

    ``unlimited`` for Pro. ``reset_at`` is when the next analysis comes back (the
    oldest counted analysis + 7 days); ``period`` stays ``"week"`` for the app.
    """

    unlimited: bool
    limit: int | None = None
    used: int
    remaining: int | None = None
    reset_at: dt.datetime
    period: str = "week"
    free_complete_day_available: bool = False
    free_menu_scan_available: bool = False
