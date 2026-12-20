import datetime as dt

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class MealMicronutrients(Base):
    """Micronutrients per 100 g of a meal's ingredients (Pro), one row per meal.

    ``foods_json`` maps a food key (canonical name plus energy density, see
    app.services.micronutrients.food_key) to its per-100 g values, so the
    meal's totals follow weight edits and splits without another AI call, and
    only ingredients that are new or renamed need one."""

    __tablename__ = "meal_micronutrients"

    meal_id: Mapped[int] = mapped_column(ForeignKey("meals.id", ondelete="CASCADE"), primary_key=True)
    foods_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )
