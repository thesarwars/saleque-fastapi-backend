"""EPIC-14 analytics: partial index on leads (workspace_id, created_at) WHERE deleted_at IS NULL.

Revision ID: 019_epic14_leads_analytics_index
Revises: 018_epic14_deals_analytics_index
Create Date: 2026-06-23

Design notes
------------
Additive, online-safe migration — only adds a partial B-tree index; no table
rewrites or locks beyond ShareLock (standard for CREATE INDEX without
CONCURRENTLY).

Index supports analytics queries that aggregate lead acquisition over time per
workspace, e.g. leads-created-per-period trend charts and funnel top-of-funnel
volume metrics.  The partial predicate (deleted_at IS NULL) excludes
soft-deleted rows so the planner only scans live leads.

CONCURRENTLY is intentionally NOT used here, consistent with all existing
migrations in this project — Alembic wraps each migration in a transaction
and CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "019_epic14_leads_analytics_index"
down_revision: str | None = "018_epic14_deals_analytics_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_leads_ws_created_at",
        "leads",
        ["workspace_id", "created_at"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_leads_ws_created_at", table_name="leads")
