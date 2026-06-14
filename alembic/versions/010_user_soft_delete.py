"""Soft delete for users (spec: users.md `deleted_at`).

Revision ID: 010_user_soft_delete
Revises: 009_user_onboarding_status
Create Date: 2026-06-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "010_user_soft_delete"
down_revision: str | None = "009_user_onboarding_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_users_deleted",
        "users",
        ["deleted_at"],
        postgresql_where=sa.text("deleted_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_users_deleted", table_name="users")
    op.drop_column("users", "deleted_at")
