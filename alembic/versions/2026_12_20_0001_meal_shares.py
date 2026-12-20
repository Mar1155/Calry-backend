"""meal_shares: a meal handed to someone else through a QR code

Revision ID: meal_shares_0001
Revises: app_feedback_0001
Create Date: 2026-12-20 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "meal_shares_0001"
down_revision: str | None = "app_feedback_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "meal_shares",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("secret_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("meal_id", sa.Integer(), sa.ForeignKey("meals.id", ondelete="SET NULL"), nullable=True),
        sa.Column("mode", sa.String(length=12), nullable=False),
        sa.Column("portion_json", sa.Text(), nullable=False),
        sa.Column("owner_split_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "claimed_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "claimed_meal_id", sa.Integer(), sa.ForeignKey("meals.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_meal_shares_code", "meal_shares", ["code"], unique=True)
    op.create_index("ix_meal_shares_owner_user_id", "meal_shares", ["owner_user_id"])
    op.create_index("ix_meal_shares_meal_id", "meal_shares", ["meal_id"])


def downgrade() -> None:
    op.drop_index("ix_meal_shares_meal_id", table_name="meal_shares")
    op.drop_index("ix_meal_shares_owner_user_id", table_name="meal_shares")
    op.drop_index("ix_meal_shares_code", table_name="meal_shares")
    op.drop_table("meal_shares")
