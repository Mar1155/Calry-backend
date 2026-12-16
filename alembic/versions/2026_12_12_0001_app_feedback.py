"""app_feedback: notes users send from Settings

Revision ID: app_feedback_0001
Revises: user_growth_client_0001
Create Date: 2026-12-12 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "app_feedback_0001"
down_revision: str | None = "user_growth_client_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_feedback",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("app_version", sa.String(length=32), nullable=True),
        sa.Column("platform", sa.String(length=16), nullable=True),
        sa.Column("locale", sa.String(length=35), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_app_feedback_user_created", "app_feedback", ["user_id", "created_at"])
    op.create_index("ix_app_feedback_created_at", "app_feedback", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_app_feedback_created_at", table_name="app_feedback")
    op.drop_index("ix_app_feedback_user_created", table_name="app_feedback")
    op.drop_table("app_feedback")
