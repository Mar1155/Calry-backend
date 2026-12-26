"""indexes for the admin dashboard: every metric filters on one of these times

Revision ID: admin_reporting_idx_0001
Revises: burned_source_0001
Create Date: 2026-12-26 00:00:01.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "admin_reporting_idx_0001"
down_revision: str | None = "burned_source_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = (
    ("ix_users_created_at", "users", "created_at"),
    ("ix_users_onboarding_completed_at", "users", "onboarding_completed_at"),
    ("ix_meals_confirmed_at", "meals", "confirmed_at"),
    ("ix_onboarding_events_occurred_at", "onboarding_events", "occurred_at"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column])


def downgrade() -> None:
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
