"""Onboarding status on users: pending until the wizard is completed or skipped.

Revision ID: 009_user_onboarding_status
Revises: 008_epic05_accounts_and_lead_account_id
Create Date: 2026-06-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "009_user_onboarding_status"
down_revision: str | None = "008_epic05_accounts_and_lead_account_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "onboarding_status",
            sa.String(32),
            nullable=False,
            server_default="pending",
        ),
    )
    op.add_column(
        "users",
        sa.Column("onboarding_skipped_steps", postgresql.JSONB(), nullable=True),
    )
    # Existing users predate the wizard — don't force them through it.
    op.execute("UPDATE users SET onboarding_status = 'completed'")


def downgrade() -> None:
    op.drop_column("users", "onboarding_skipped_steps")
    op.drop_column("users", "onboarding_status")
