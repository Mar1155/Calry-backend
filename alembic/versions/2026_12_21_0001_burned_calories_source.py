"""burned_calories.source: manual entries vs. days synced from a health store

Revision ID: burned_source_0001
Revises: meal_micronutrients_0001
Create Date: 2026-12-21 00:00:01.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "burned_source_0001"
down_revision: str | None = "meal_micronutrients_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "burned_calories",
        sa.Column("source", sa.String(length=32), nullable=False, server_default="manual"),
    )
    op.create_index(
        "uq_burned_calories_synced_day",
        "burned_calories",
        ["user_id", "local_date", "source"],
        unique=True,
        postgresql_where=sa.text("source <> 'manual'"),
    )


def downgrade() -> None:
    op.drop_index("uq_burned_calories_synced_day", table_name="burned_calories")
    op.drop_column("burned_calories", "source")
