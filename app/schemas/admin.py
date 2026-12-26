import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

JobStatus = Literal["pending", "running", "partially_failed", "completed"]
AccessStatus = Literal["active", "suspended", "banned"]
PromoGrantDuration = Literal[
    "daily",
    "three_day",
    "weekly",
    "monthly",
    "three_month",
    "six_month",
    "yearly",
    "lifetime",
]


class AdminMeResponse(BaseModel):
    uid: str
    email: str | None
    authorized: bool = True


class ReportingWindowResponse(BaseModel):
    """The period every number in a response covers, and what it is compared with."""

    period: str
    starts_at: dt.datetime
    ends_at: dt.datetime
    previous_starts_at: dt.datetime
    previous_ends_at: dt.datetime
    granularity: Literal["hour", "day"]
    timezone: str


class ComparedCount(BaseModel):
    value: int
    previous: int


class ComparedAmount(BaseModel):
    value: float
    previous: float


class OverviewMetrics(BaseModel):
    signups: ComparedCount
    active_users: ComparedCount
    meals: ComparedCount
    scans: ComparedCount
    scans_failed: ComparedCount
    trial_starts: ComparedCount
    new_paid: ComparedCount
    revenue_usd: ComparedAmount


class OverviewFunnel(BaseModel):
    """How far the people who arrived in the period got."""

    opened: int | None  # None once raw onboarding events have expired
    signed_up: int
    onboarded: int
    first_meal: int
    upgraded: int


class OverviewNow(BaseModel):
    total_users: int
    active_paid: int
    active_trials: int
    active_promotional: int
    mrr_usd: float


class OverviewAttention(BaseModel):
    failed_scans: int
    new_feedback: int
    reported_problems: int
    paywall_unavailable: int
    unlinked_store_events: int
    stuck_deletion_jobs: int


class OverviewPoint(BaseModel):
    starts_at: dt.datetime
    signups: int
    meals: int


class OverviewResponse(BaseModel):
    window: ReportingWindowResponse
    generated_at: dt.datetime
    metrics: OverviewMetrics
    funnel: OverviewFunnel
    now: OverviewNow
    attention: OverviewAttention
    series: list[OverviewPoint]


class OnboardingFunnelStage(BaseModel):
    key: str
    label: str
    journeys: int


class OnboardingFunnelResponse(BaseModel):
    window: ReportingWindowResponse
    generated_at: dt.datetime
    stages: list[OnboardingFunnelStage]
    completed_profiles: int
    activated_within_24h: int
    verified_paid_users: int
    paywall_unavailable: int
    median_first_frame_ms: int | None
    p90_first_frame_ms: int | None
    median_welcome_ready_ms: int | None
    p90_welcome_ready_ms: int | None
    median_activation_minutes: int | None


class GrowthMetricsUsers(BaseModel):
    total: int
    new: int
    onboarding_completed: int
    active: int
    onboarding_starts: int | None


class GrowthMetricsSubscriptions(BaseModel):
    active_trials: int
    active_paid: int
    active_promotional: int
    mrr_usd: float
    trial_starts: int
    trial_conversions: int
    trials_expired: int
    new_paid: int
    churned_paid: int
    revenue_usd: float
    refunds_usd: float
    proceeds_usd: float
    unlinked_store_events: int


class GrowthMetricsPrevious(BaseModel):
    """The same figures for the comparable stretch before the period."""

    new: int
    active: int
    trial_starts: int
    trial_conversions: int
    new_paid: int
    churned_paid: int
    revenue_usd: float


class GrowthMetricsPoint(BaseModel):
    starts_at: dt.datetime
    new_users: int
    onboarding_starts: int | None
    trial_starts: int
    new_paid: int
    revenue_usd: float


class RetentionRate(BaseModel):
    """Hits among people whose window has fully elapsed; ``eligible`` 0 means too early."""

    eligible: int
    hits: int


class RetentionCohort(BaseModel):
    week_start: dt.date | None  # None on the totals row
    variant: str | None
    users: int
    d1: RetentionRate
    d7: RetentionRate
    d30: RetentionRate
    activated: RetentionRate
    trial_started_7d: RetentionRate
    paid_30d: RetentionRate


class RetentionMetricsResponse(BaseModel):
    weeks: int
    starts_on: dt.date
    generated_at: dt.datetime
    experiment: str | None
    variants: list[str]
    available_experiments: list[str]
    activation_definition: str
    cohorts: list[RetentionCohort]
    totals: list[RetentionCohort]


class MonetizationSourceCounts(BaseModel):
    source: str
    # Distinct journeys per event name.
    events: dict[str, int]


class MonetizationEventsResponse(BaseModel):
    window: ReportingWindowResponse
    generated_at: dt.datetime
    sources: list[MonetizationSourceCounts]


class GrowthMetricsResponse(BaseModel):
    window: ReportingWindowResponse
    generated_at: dt.datetime
    onboarding_retention_days: int
    users: GrowthMetricsUsers
    subscriptions: GrowthMetricsSubscriptions
    previous: GrowthMetricsPrevious
    series: list[GrowthMetricsPoint]


class UserSummaryResponse(BaseModel):
    id: int
    email: str
    name: str | None
    firebase_uid: str
    revenuecat_app_user_id: str | None
    created_at: dt.datetime
    updated_at: dt.datetime | None
    onboarding_status: str
    is_premium: bool
    deletion_status: JobStatus | None
    access_status: AccessStatus
    access_restriction_reason: str | None
    access_restriction_legal_basis: str | None
    access_restriction_expires_at: dt.datetime | None


class UserListItem(BaseModel):
    id: int
    email: str
    name: str | None
    firebase_uid: str
    created_at: dt.datetime
    onboarding_status: str
    is_premium: bool
    plan: Literal["free", "trial", "pro", "gift"]
    platform: str | None
    locale: str
    meals_logged: int
    first_meal_at: dt.datetime | None
    last_meal_at: dt.datetime | None
    deletion_status: JobStatus | None
    access_status: AccessStatus
    access_restriction_expires_at: dt.datetime | None


class UserSearchResponse(BaseModel):
    results: list[UserListItem]
    total: int
    limit: int
    offset: int


UserListState = Literal["all", "onboarded", "logged_meal", "no_meal", "premium"]


class UserListResponse(BaseModel):
    window: ReportingWindowResponse | None  # None when listing everyone
    results: list[UserListItem]
    total: int
    # People per state in the period, for the filter chips.
    counts: dict[UserListState, int]
    limit: int
    offset: int


class SubscriptionResponse(BaseModel):
    revenuecat_customer_found: bool | None
    entitlement_active: bool
    entitlement: str | None
    product_id: str | None
    store: str | None
    expiration_date: dt.datetime | None
    management_url: str | None = None


class UserDetailResponse(UserSummaryResponse):
    inventory: dict[str, int]
    storage_objects: list[str]
    subscription: SubscriptionResponse


class DeletionPreviewResponse(BaseModel):
    target: UserSummaryResponse
    inventory: dict[str, int]
    storage_objects: list[str]
    subscription: SubscriptionResponse
    warnings: list[str]
    deletion_allowed: bool
    preview_version: str


class CreateDeletionJobRequest(BaseModel):
    confirmation_value: str = Field(min_length=1, max_length=255)
    reason: Literal["admin_requested_deletion"]
    preview_version: str = Field(min_length=64, max_length=64)
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9_-]{16,64}$")


class DeletionJobCreatedResponse(BaseModel):
    job_id: str
    status: JobStatus


class AccessRestrictionRequest(BaseModel):
    status: Literal["suspended", "banned"]
    reason: Literal["terms_violation", "fraud_prevention", "security_risk", "abuse", "legal_requirement"]
    legal_basis: Literal["contract_enforcement", "legitimate_interest", "legal_obligation"]
    expires_at: dt.datetime | None = None
    confirmation_value: str = Field(min_length=1, max_length=255)


class LiftAccessRestrictionRequest(BaseModel):
    reason: Literal["appeal_accepted", "restriction_expired", "admin_correction"]


class AccessRestrictionResponse(BaseModel):
    status: AccessStatus
    reason: str | None
    legal_basis: str | None
    restricted_at: dt.datetime | None
    expires_at: dt.datetime | None
    firebase_tokens_revoked: bool


class RevokePromotionalEntitlementRequest(BaseModel):
    confirmation_value: str = Field(min_length=1, max_length=255)
    reason: Literal["promotion_ended", "terms_violation", "fraud_prevention", "admin_correction"]


class RevokePromotionalEntitlementResponse(BaseModel):
    promotional_grants_revoked: bool
    entitlement_active: bool
    store: str | None
    expiration_date: dt.datetime | None


class CreatePromoCodeRequest(BaseModel):
    grant_duration: PromoGrantDuration = "lifetime"
    max_redemptions: int = Field(default=1, ge=1, le=10_000)
    valid_days: int | None = Field(default=None, ge=1, le=3_650)


class PromoCodeCreatedResponse(BaseModel):
    id: int
    code: str
    code_hint: str
    grant_duration: PromoGrantDuration
    max_redemptions: int
    valid_until: dt.datetime | None
    created_at: dt.datetime


class PromoCodeSummary(BaseModel):
    """A code as it can be shown later: the full value is never stored."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    code_hint: str
    grant_duration: str
    is_active: bool
    max_redemptions: int | None
    redemption_count: int
    valid_until: dt.datetime | None
    created_at: dt.datetime


class PromoCodeListResponse(BaseModel):
    results: list[PromoCodeSummary]
    total: int


class DeletionStepResponse(BaseModel):
    key: str
    label: str
    status: Literal["waiting", "running", "completed", "failed", "already_absent", "skipped"]
    error_code: str | None = None
    message: str | None = None


class DeletionJobResponse(BaseModel):
    id: str
    target_user_id: int
    target_email: str
    status: JobStatus
    current_step: str | None
    steps: list[DeletionStepResponse]
    created_at: dt.datetime
    started_at: dt.datetime | None
    completed_at: dt.datetime | None
    failed_at: dt.datetime | None
    retry_count: int
    can_retry: bool
    last_error_code: str | None
    last_error_message: str | None


class DeletionJobListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    target_user_id: int
    target_email: str
    status: JobStatus
    created_at: dt.datetime
    completed_at: dt.datetime | None
    last_error_message: str | None


class DeletionJobListResponse(BaseModel):
    results: list[DeletionJobListItem]
    total: int


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    timestamp: dt.datetime
    admin_uid: str
    admin_email: str | None
    action: str
    target_user_id: int | None
    safe_target_identifier: str | None
    deletion_job_id: str | None
    result: str
    metadata_json: dict
    request_id: str | None
    source_ip: str | None


class AuditLogListResponse(BaseModel):
    results: list[AuditLogResponse]
    total: int


class FeedbackItemResponse(BaseModel):
    id: int
    user_id: int
    user_email: str | None
    category: str
    message: str
    app_version: str | None
    platform: str | None
    locale: str | None
    created_at: dt.datetime


class FeedbackListResponse(BaseModel):
    results: list[FeedbackItemResponse]
    total: int
    limit: int
    offset: int
