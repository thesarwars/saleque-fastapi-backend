"""EPIC-14 analytics: partial index on deals (workspace_id, closed_at) WHERE deleted_at IS NULL.

Revision ID: 018_epic14_deals_analytics_index
Revises: 017_epic13_search_index
Create Date: 2026-06-23

Design notes
------------
Additive, online-safe migration — only adds a partial B-tree index; no table
rewrites or locks beyond ShareLock (standard for CREATE INDEX without
CONCURRENTLY).

Index supports analytics queries that aggregate closed deals per workspace
within time windows, e.g. win/lose revenue reports and funnel trend charts.
The partial predicate (deleted_at IS NULL) excludes soft-deleted rows so the
planner only scans live deals, keeping the index small and selective.

CONCURRENTLY is intentionally NOT used here, consistent with all existing
migrations in this project — Alembic wraps each migration in a transaction
and CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "018_epic14_deals_analytics_index"
down_revision: str | None = "017_epic13_search_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_deals_ws_closed_at",
        "deals",
        ["workspace_id", "closed_at"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_deals_ws_closed_at", table_name="deals")
