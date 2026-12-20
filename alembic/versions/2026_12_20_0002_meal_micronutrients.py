"""meal_micronutrients: per-100 g micronutrients of a meal's ingredients

Revision ID: meal_micronutrients_0001
Revises: meal_shares_0001
Create Date: 2026-12-20 00:00:01.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "meal_micronutrients_0001"
down_revision: str | None = "meal_shares_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "meal_micronutrients",
        sa.Column("meal_id", sa.Integer(), sa.ForeignKey("meals.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("foods_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("model_name", sa.String(length=100), nullable=False),
        sa.Column("prompt_version", sa.String(length=50), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("meal_micronutrients")
