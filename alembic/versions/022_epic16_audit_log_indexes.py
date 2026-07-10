"""EPIC-16 STORY-062: Performance indexes on audit_log table.

Revision ID: 022_epic16_audit_log_indexes
Revises: 021_epic16_workspace_sells_description
Create Date: 2026-06-23

Design notes
------------
Additive, online-safe migration — only adds B-tree indexes; no table
rewrites or locks beyond ShareLock (standard for CREATE INDEX without
CONCURRENTLY).

Three indexes are created to cover the primary audit-log query patterns:

1. ix_audit_log_org_created — (organization_id, created_at DESC)
   Supports listing all audit events for an org in reverse-chronological
   order.  The most common access pattern for the audit log viewer.

2. ix_audit_log_org_action_created — (organization_id, action, created_at DESC)
   Supports filtering by action type within an org (e.g. "show me all
   DEAL_CREATED events"), still sorted by recency.

3. ix_audit_log_restype_resid — (resource_type, resource_id)
   Supports fetching the full history of a specific resource (e.g. all
   events that touched deal <uuid>), used by resource-detail panels.

CONCURRENTLY is intentionally NOT used here, consistent with all existing
migrations in this project — Alembic wraps each migration in a transaction
and CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "022_epic16_audit_log_indexes"
down_revision: str | None = "021_epic16_workspace_sells_description"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_audit_log_org_created",
        "audit_log",
        [sa.text("organization_id"), sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_audit_log_org_action_created",
        "audit_log",
        [sa.text("organization_id"), sa.text("action"), sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_audit_log_restype_resid",
        "audit_log",
        [sa.text("resource_type"), sa.text("resource_id")],
    )


def downgrade() -> None:
    op.drop_index("ix_audit_log_restype_resid", table_name="audit_log")
    op.drop_index("ix_audit_log_org_action_created", table_name="audit_log")
    op.drop_index("ix_audit_log_org_created", table_name="audit_log")
