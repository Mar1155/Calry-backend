import datetime as dt

from sqlalchemy import Boolean, DateTime, Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    firebase_uid: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The app's supported language selected from the device on first sign-in.
    # Background AI jobs use this instead of a request header.
    locale: Mapped[str] = mapped_column(String(12), default="en", server_default="en", nullable=False)
    # IANA zone last reported by the app (X-Timezone). Background jobs use it
    # to know which calendar day "today" is for this user.
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    daily_calorie_goal: Mapped[int] = mapped_column(Integer, default=2000, nullable=False)
    # goal_type: "lose" | "maintain" | "gain"
    goal_type: Mapped[str] = mapped_column(String(50), default="maintain", nullable=False)
    sex: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    height_cm: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    # Optional goal weight the user chose; drawn as a reference on the weight
    # chart. Never used to compute the calorie target.
    target_weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    # Account-owned onboarding state. Never use a device flag as source of truth.
    onboarding_status: Mapped[str] = mapped_column(String(32), default="not_started", nullable=False)
    onboarding_step: Mapped[str | None] = mapped_column(String(32), nullable=True)
    onboarding_version: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    onboarding_started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    onboarding_completed_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
    preferred_unit_system: Mapped[str] = mapped_column(String(16), default="metric", nullable=False)
    activity_level: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_pace: Mapped[str | None] = mapped_column(String(32), nullable=True)
    calorie_target_source: Mapped[str] = mapped_column(String(32), default="calculated", nullable=False)
    onboarding_offer_status: Mapped[str] = mapped_column(String(16), default="handled", server_default="handled", nullable=False)
    onboarding_journey_id: Mapped[str | None] = mapped_column(String(32), unique=True, index=True, nullable=True)
    # Last time the user applied or dismissed an adaptive target suggestion
    # (weight trend vs logged intake). Suggestions pause for a cooldown after.
    adaptive_target_reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Premium Billing Fields
    is_premium: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    premium_entitlement: Mapped[str | None] = mapped_column(String(255), nullable=True)
    premium_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revenuecat_app_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Store the entitlement came from ("app_store", "play_store", ...) and the product bought.
    premium_store: Mapped[str | None] = mapped_column(String(50), nullable=True)
    premium_product_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    premium_last_verified_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Reverse-trial experiment: free Pro granted after skipping the onboarding offer.
    reverse_trial_granted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reverse_trial_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # First request from an app build that supports the growth features
    # (X-Client-Features: growth_v1). Older builds never set it, so the
    # server keeps their behaviour unchanged.
    growth_client_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Macro goals (premium feature)
    daily_protein_goal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    daily_carbs_goal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    daily_fat_goal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Push notification token (stored for future push support)
    fcm_token: Mapped[str | None] = mapped_column(String(512), nullable=True)
    deletion_in_progress: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    # Access restriction is distinct from erasure. It blocks API use while
    # retaining the account only for the documented enforcement period.
    access_status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", index=True, nullable=False
    )
    access_restriction_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    access_restriction_legal_basis: Mapped[str | None] = mapped_column(String(64), nullable=True)
    access_restricted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    access_restriction_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    access_restricted_by_admin_uid: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Current consent state; the dated evidence lives in user_consents.
    # Null: never answered on a build that reports it.
    health_data_consent: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    ai_data_consent: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        index=True,
        nullable=False,
    )
    updated_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        onupdate=lambda: dt.datetime.now(dt.UTC),
        nullable=True,
    )

    # Relationships
    meals: Mapped[list["Meal"]] = relationship("Meal", back_populates="user", cascade="all, delete-orphan")
    burned_calories: Mapped[list["BurnedCalories"]] = relationship(
        "BurnedCalories", back_populates="user", cascade="all, delete-orphan"
    )
    daily_summaries: Mapped[list["DailySummary"]] = relationship(
        "DailySummary", back_populates="user", cascade="all, delete-orphan"
    )
    weight_entries: Mapped[list["WeightEntry"]] = relationship(
        "WeightEntry", back_populates="user", cascade="all, delete-orphan"
    )
    food_memories: Mapped[list["UserFoodMemory"]] = relationship(
        "UserFoodMemory", back_populates="user", cascade="all, delete-orphan"
    )
    promo_code_redemptions: Mapped[list["PromoCodeRedemption"]] = relationship(
        "PromoCodeRedemption", back_populates="user", cascade="all, delete-orphan"
    )
    promo_code_attempts: Mapped[list["PromoCodeAttempt"]] = relationship(
        "PromoCodeAttempt", back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def experiments(self) -> dict[str, str]:
        """Running A/B variants for this account (see ``app.core.experiments``)."""
        from app.core.experiments import active_assignments

        return active_assignments(self)
