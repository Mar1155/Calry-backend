import datetime as dt
import math

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.local_day import track_local_date


class Meal(Base):
    __tablename__ = "meals"
    __table_args__ = (
        # Idempotency (C13): a client request id is unique per user. Multiple NULLs
        # are allowed, so legacy/keyless logs are unaffected.
        UniqueConstraint("user_id", "client_request_id", name="uq_meal_user_request"),
        Index("ix_meals_user_local_date", "user_id", "local_date"),
        # Timeline query: WHERE user_id = ? ORDER BY created_at DESC (scanned backward).
        Index("ix_meals_user_created_at", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    # source_type: "text" | "voice" | "photo"
    source_type: Mapped[str] = mapped_column(String(50), nullable=False)
    original_input: Mapped[str] = mapped_column(Text, nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    audio_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    meal_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # A light organisational label, never a required daily checklist.
    meal_category: Mapped[str] = mapped_column(String(20), default="snack", nullable=False)
    meal_category_suggestion: Mapped[str | None] = mapped_column(String(20), nullable=True)
    meal_category_confidence: Mapped[str | None] = mapped_column(String(10), nullable=True)
    estimated_calories: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    estimated_min_calories: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_max_calories: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_protein_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_carbs_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_fat_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimation_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_calories: Mapped[int | None] = mapped_column(Integer, nullable=True)
    correction_delta: Mapped[int | None] = mapped_column(Integer, nullable=True)
    correction_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_confidence: Mapped[str | None] = mapped_column(String(50), nullable=True)
    confidence_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    needs_clarification: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    clarifying_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Photo pins (C28): [{label, ymin, xmin, ymax, xmax}] normalised to 0-1 of
    # the upright photo, from the separate detection call. Display-only — never
    # an input to calories — and independent of the estimated item names.
    detected_regions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), index=True, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        nullable=False,
    )
    # The user's calendar day for this meal, fixed in their timezone when it
    # was logged (see app.core.client_time). Every per-day view filters on it.
    local_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        onupdate=lambda: dt.datetime.now(dt.UTC),
        nullable=False,
    )

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="meals")
    items: Mapped[list["MealItem"]] = relationship(
        "MealItem",
        back_populates="meal",
        cascade="all, delete-orphan",
        lazy="selectin",  # Preloads items asynchronously to avoid lazy loading issues
    )


class MealItem(Base):
    __tablename__ = "meal_items"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="ck_meal_item_name_not_blank"),
        CheckConstraint("weight_grams > 0", name="ck_meal_item_positive_weight"),
        CheckConstraint("weight_grams <= 2147483647", name="ck_meal_item_weight_upper_bound"),
        CheckConstraint("calories_per_100g >= 0", name="ck_meal_item_nonnegative_density"),
        CheckConstraint("calories_per_100g <= 900", name="ck_meal_item_density_upper_bound"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    meal_id: Mapped[int] = mapped_column(ForeignKey("meals.id", ondelete="CASCADE"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity_estimate: Mapped[str | None] = mapped_column(String(100), nullable=True)
    weight_grams: Mapped[int] = mapped_column(Integer, nullable=False)
    calories_per_100g: Mapped[float] = mapped_column(Float, nullable=False)
    protein_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    carbs_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    fat_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Filled in asynchronously by a Celery task after the meal is saved (C29):
    # NULL until the shared per-ingredient illustration is generated or reused.
    image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        nullable=False,
    )

    # Relationships
    meal: Mapped["Meal"] = relationship("Meal", back_populates="items")

    @property
    def estimated_calories(self) -> int:
        return max(0, int(math.floor(self.weight_grams * self.calories_per_100g / 100 + 0.5)))


class MealRevision(Base):
    __tablename__ = "meal_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    meal_id: Mapped[int] = mapped_column(ForeignKey("meals.id", ondelete="CASCADE"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    refinement_type: Mapped[str] = mapped_column(String(20), nullable=False)
    user_input: Mapped[str] = mapped_column(Text, nullable=False)
    previous_calories: Mapped[int] = mapped_column(Integer, nullable=False)
    revised_calories: Mapped[int] = mapped_column(Integer, nullable=False)
    calorie_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_items_json: Mapped[str] = mapped_column(Text, nullable=False)
    revised_items_json: Mapped[str] = mapped_column(Text, nullable=False)
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        nullable=False,
    )

    meal: Mapped["Meal"] = relationship("Meal")
    user: Mapped["User"] = relationship("User")


track_local_date(Meal)
