"""EPIC-18: csv_jobs table for CSV import/export job tracking.

Revision ID: 023_epic18_csv_jobs
Revises: 022_epic16_audit_log_indexes
Create Date: 2026-06-24

Design notes
------------
RLS policy
    Uses the canonical bypass-disjunct form (mirrored from
    017_epic13_search_index.py) so that background workers (which call
    ``set_rls_bypass(True)``) can INSERT/UPDATE rows, while normal sessions
    see only their own workspace's records.

Downgrade
    Drops the policy first (consistent with 017), removes FORCE, then
    drops the table.  Does NOT emit NO FORCE / DISABLE before the DROP
    TABLE because the table drop itself removes all policies; the explicit
    policy DROP is sufficient for a clean downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "023_epic18_csv_jobs"
down_revision: str | None = "022_epic16_audit_log_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def _bypass() -> str:
    return "current_setting('app.rls_bypass', true) = 'true'"


def upgrade() -> None:
    bypass = _bypass()

    # ------------------------------------------------------------------
    # csv_jobs
    # ------------------------------------------------------------------
    op.create_table(
        "csv_jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=_UUID7,
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("record_type", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default="'pending'",
        ),
        # Progress / result counts
        sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Integer(), nullable=False, server_default="0"),
        # Result / error
        sa.Column("result_storage_key", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        # Timestamps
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
    )

    # Indexes for common query patterns
    op.create_index(
        "ix_csv_jobs_workspace_status",
        "csv_jobs",
        ["workspace_id", "status"],
    )
    op.create_index(
        "ix_csv_jobs_workspace_kind",
        "csv_jobs",
        ["workspace_id", "kind"],
    )

    # RLS — bypass disjunct allows background workers to write rows;
    # regular sessions see only rows whose workspace_id matches the
    # session-local app.workspace_id setting.
    # FORCE ROW LEVEL SECURITY enforces the policy even for table owners
    # and superusers (defence-in-depth; consistent with the pattern
    # established in 017_epic13_search_index.py).
    op.execute("ALTER TABLE csv_jobs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE csv_jobs FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY csv_jobs_workspace_access ON csv_jobs
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS csv_jobs_workspace_access ON csv_jobs")
    op.execute("ALTER TABLE csv_jobs NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_csv_jobs_workspace_kind", table_name="csv_jobs")
    op.drop_index("ix_csv_jobs_workspace_status", table_name="csv_jobs")
    op.drop_table("csv_jobs")
