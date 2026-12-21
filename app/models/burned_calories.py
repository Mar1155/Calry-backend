import datetime as dt

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.local_day import track_local_date


class BurnedCalories(Base):
    __tablename__ = "burned_calories"
    __table_args__ = (
        Index("ix_burned_calories_user_local_date", "user_id", "local_date"),
        # One synced total per day and health source; manual entries are free.
        Index(
            "uq_burned_calories_synced_day",
            "user_id",
            "local_date",
            "source",
            unique=True,
            postgresql_where=text("source <> 'manual'"),
            sqlite_where=text("source <> 'manual'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    activity_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    calories: Mapped[int] = mapped_column(Integer, nullable=False)
    # "manual", or the health store a day's active energy was synced from
    # ("apple_health", "health_connect"); synced rows are not edited by hand.
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual", server_default="manual")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        nullable=False,
    )
    # The user's calendar day, fixed in their timezone (see app.core.client_time).
    local_date: Mapped[dt.date] = mapped_column(Date, nullable=False)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="burned_calories")


track_local_date(BurnedCalories)
