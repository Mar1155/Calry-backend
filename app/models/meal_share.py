import datetime as dt

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class MealShare(Base):
    """A meal handed to someone else at the table through a QR code.

    The code is public (it is in the QR); the secret travels with it but only
    its hash is stored, so the database alone cannot be used to claim a share.
    The recipient's portion is frozen when the code is made; the owner's own
    meal is only reduced once someone actually claims it.
    """

    __tablename__ = "meal_shares"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    meal_id: Mapped[int | None] = mapped_column(
        ForeignKey("meals.id", ondelete="SET NULL"), index=True, nullable=True
    )
    # "even" | "custom" | "items" | "copy"
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    # What the recipient gets: name, category, image and scaled ingredients.
    portion_json: Mapped[str] = mapped_column(Text, nullable=False)
    # How much of each owner ingredient leaves with the recipient:
    # [{"item_id", "name", "share"}]; empty when both ate a full portion.
    owner_split_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        nullable=False,
    )
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    claimed_meal_id: Mapped[int | None] = mapped_column(
        ForeignKey("meals.id", ondelete="SET NULL"), nullable=True
    )
    claimed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
