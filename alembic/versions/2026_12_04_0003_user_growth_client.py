"""users: first request from an app build with the growth features

Revision ID: user_growth_client_0001
Revises: user_reverse_trial_0001
Create Date: 2026-12-04 00:00:02.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "user_growth_client_0001"
down_revision: str | None = "user_reverse_trial_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("growth_client_seen_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "growth_client_seen_at")
