"""EPIC-24: workspace_integrations table for Integrations Marketplace.

Revision ID: 028_epic24_workspace_integrations
Revises: 027_epic21_reports
Create Date: 2026-06-30

Design notes
------------
Table layout
    Standard tenanted + soft-delete layout (organization_id, workspace_id,
    deleted_at, purged_at) to match the Tenanted and SoftDelete mixins.

RLS policy
    Uses the plain workspace-only form (mirrored from 023_epic18_csv_jobs.py)
    without a visibility dimension.  The bypass disjunct allows background
    workers (set_rls_bypass=True) to access all rows; normal sessions see
    only rows whose workspace_id matches the session-local app.workspace_id.
    FORCE ROW LEVEL SECURITY enforces the policy even for table owners
    and superusers (defence-in-depth).

Partial unique index
    (workspace_id, kind) WHERE deleted_at IS NULL — enforces at most one
    active integration of a given kind per workspace.

Downgrade
    Drop the policy first, then NO FORCE, then drop the indexes, then
    drop the table.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "028_epic24_workspace_integrations"
down_revision: str | None = "027_epic21_reports"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def _bypass() -> str:
    return "current_setting('app.rls_bypass', true) = 'true'"


def upgrade() -> None:
    bypass = _bypass()

    # ------------------------------------------------------------------
    # workspace_integrations
    # ------------------------------------------------------------------
    op.create_table(
        "workspace_integrations",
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
            "installed_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default="'disconnected'",
        ),
        sa.Column("access_token_encrypted", sa.Text(), nullable=True),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("scopes", sa.Text(), nullable=True),
        sa.Column("external_account_id", sa.Text(), nullable=True),
        sa.Column("external_account_name", sa.Text(), nullable=True),
        sa.Column(
            "config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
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
        # Soft-delete
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        # Check constraints
        sa.CheckConstraint(
            "kind IN ('slack', 'stripe', 'google')",
            name="ck_workspace_integrations_kind",
        ),
        sa.CheckConstraint(
            "status IN ('connected', 'disconnected', 'error', 'coming_soon')",
            name="ck_workspace_integrations_status",
        ),
    )

    # Plain index for common query pattern (workspace_id, kind)
    op.create_index(
        "ix_workspace_integrations_ws_kind",
        "workspace_integrations",
        ["workspace_id", "kind"],
    )

    # Partial unique index: at most one active integration per kind per workspace
    op.create_index(
        "uq_workspace_integrations_ws_kind_active",
        "workspace_integrations",
        ["workspace_id", "kind"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    # RLS — bypass disjunct allows background workers to write rows;
    # regular sessions see only rows whose workspace_id matches the
    # session-local app.workspace_id setting.
    op.execute("ALTER TABLE workspace_integrations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE workspace_integrations FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY workspace_integrations_workspace_access ON workspace_integrations
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
            WITH CHECK (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS workspace_integrations_workspace_access"
        " ON workspace_integrations"
    )
    op.execute("ALTER TABLE workspace_integrations NO FORCE ROW LEVEL SECURITY")
    op.drop_index(
        "uq_workspace_integrations_ws_kind_active",
        table_name="workspace_integrations",
    )
    op.drop_index(
        "ix_workspace_integrations_ws_kind",
        table_name="workspace_integrations",
    )
    op.drop_table("workspace_integrations")
