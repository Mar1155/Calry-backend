"""users: reverse-trial grant timestamps

Revision ID: user_reverse_trial_0001
Revises: onboarding_event_source_0001
Create Date: 2026-12-04 00:00:01.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "user_reverse_trial_0001"
down_revision: str | None = "onboarding_event_source_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("reverse_trial_granted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("reverse_trial_expires_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "reverse_trial_expires_at")
    op.drop_column("users", "reverse_trial_granted_at")
