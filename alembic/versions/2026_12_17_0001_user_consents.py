"""user_consents: evidence of health-data and AI-processing consent

Revision ID: user_consents_0001
Revises: meal_micronutrients_0001
Create Date: 2026-12-17 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "user_consents_0001"
down_revision: str | None = "meal_micronutrients_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_consents",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("granted", sa.Boolean(), nullable=False),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column("locale", sa.String(length=35), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_user_consents_user_kind", "user_consents", ["user_id", "kind", "created_at"])
    # Null means the account has not answered yet (older app builds).
    op.add_column("users", sa.Column("health_data_consent", sa.Boolean(), nullable=True))
    op.add_column("users", sa.Column("ai_data_consent", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "ai_data_consent")
    op.drop_column("users", "health_data_consent")
    op.drop_index("ix_user_consents_user_kind", table_name="user_consents")
    op.drop_table("user_consents")
