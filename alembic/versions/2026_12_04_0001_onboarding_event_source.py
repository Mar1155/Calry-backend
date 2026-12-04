"""onboarding events: source of monetization events

Revision ID: onboarding_event_source_0001
Revises: push_foundations_0001
Create Date: 2026-12-04 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "onboarding_event_source_0001"
down_revision: str | None = "push_foundations_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("onboarding_events", sa.Column("source", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("onboarding_events", "source")
