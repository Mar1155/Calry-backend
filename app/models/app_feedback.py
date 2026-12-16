import datetime as dt

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class AppFeedback(Base):
    """A note a user sent from Settings → Send feedback.

    Free text plus the context needed to act on it (build, platform,
    language). Removed with the account.
    """

    __tablename__ = "app_feedback"
    __table_args__ = (Index("ix_app_feedback_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # "idea" | "problem" | "other"
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # "ios" | "android" | other client platform names
    platform: Mapped[str | None] = mapped_column(String(16), nullable=True)
    locale: Mapped[str | None] = mapped_column(String(35), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        index=True,
        nullable=False,
    )

    user: Mapped["User"] = relationship("User")
