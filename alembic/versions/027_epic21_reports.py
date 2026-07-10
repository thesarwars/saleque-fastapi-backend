"""EPIC-21: reports table for Saved Report Builder.

Revision ID: 027_epic21_reports
Revises: 026_purged_at_remaining_tables
Create Date: 2026-06-29

Design notes
------------
Table layout
    Standard tenanted + soft-delete layout (organization_id, workspace_id,
    deleted_at, purged_at) to match the Tenanted and SoftDelete mixins.

RLS policy
    Uses a user-aware policy rather than the plain workspace-only form used
    for csv_jobs, because reports carry a ``visibility`` dimension:

    * 'workspace'  — visible to any member of the workspace
    * 'private'    — visible only to the owning user

    The bypass disjunct (app.rls_bypass = 'true') remains first so that
    background workers can bypass the check when needed.

Downgrade
    Drop the policy first, then NO FORCE (mirrors the upgrade order in
    reverse), then drop the index and the table.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "027_epic21_reports"
down_revision: str | None = "026_purged_at_remaining_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def upgrade() -> None:
    op.create_table(
        "reports",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=_UUID7,
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "owner_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "visibility",
            sa.Text(),
            nullable=False,
            server_default="'private'",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "visibility IN ('private', 'workspace')",
            name="ck_reports_visibility",
        ),
    )

    op.create_index(
        "ix_reports_ws_deleted",
        "reports",
        ["workspace_id", "deleted_at"],
    )

    # ------------------------------------------------------------------
    # Row-Level Security
    # Bypass disjunct allows background workers (set_rls_bypass=True) to
    # access all rows.  For normal sessions: a report is accessible when
    # it belongs to the session workspace AND either:
    #   • visibility = 'workspace'  (shared with the whole workspace), or
    #   • owner_user_id matches the session user  (private to owner).
    # ------------------------------------------------------------------
    op.execute("ALTER TABLE reports ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE reports FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY reports_access ON reports
            USING (
                current_setting('app.rls_bypass', true) = 'true'
                OR (
                    workspace_id = current_setting('app.workspace_id', true)::uuid
                    AND (
                        visibility = 'workspace'
                        OR owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                    )
                )
            )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS reports_access ON reports")
    op.execute("ALTER TABLE reports NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_reports_ws_deleted", table_name="reports")
    op.drop_table("reports")
