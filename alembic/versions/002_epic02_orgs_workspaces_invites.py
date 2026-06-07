"""EPIC-02: organisations, workspaces, workspace_members, invites schema.

Revision ID: 002_epic02_orgs_workspaces_invites
Revises: 001_initial_schema
Create Date: 2026-06-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "002_epic02_orgs_workspaces_invites"
down_revision: str | None = "001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def _uuid_pk() -> sa.Column:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        server_default=_UUID7,
        nullable=False,
    )


def _bypass() -> str:
    return "current_setting('app.rls_bypass', true) = 'true'"


def _uuid_setting(key: str) -> str:
    return f"nullif(current_setting('{key}', true), '')::uuid"


def upgrade() -> None:
    bypass = _bypass()
    user_id = _uuid_setting("app.user_id")
    org_id = _uuid_setting("app.organization_id")
    workspace_id = _uuid_setting("app.workspace_id")

    # ── organizations: add missing columns ──────────────────────────────
    op.add_column(
        "organizations",
        sa.Column("plan_id", sa.String(32), nullable=False, server_default="free"),
    )
    op.add_column(
        "organizations",
        sa.Column("default_currency", sa.String(8), nullable=False, server_default="USD"),
    )
    op.add_column(
        "organizations",
        sa.Column("stripe_customer_id", sa.String(255), nullable=True),
    )
    op.add_column(
        "organizations",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_org_stripe_customer", "organizations", ["stripe_customer_id"]
    )

    # ── workspaces: add settings columns ────────────────────────────────
    op.add_column(
        "workspaces",
        sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"),
    )
    op.add_column(
        "workspaces",
        sa.Column("currency", sa.String(8), nullable=False, server_default="USD"),
    )
    op.add_column(
        "workspaces",
        sa.Column("locale", sa.String(16), nullable=False, server_default="en-US"),
    )
    op.add_column(
        "workspaces",
        sa.Column(
            "date_format", sa.String(32), nullable=False, server_default="YYYY-MM-DD"
        ),
    )
    op.add_column(
        "workspaces",
        sa.Column("working_hours_start", sa.Time(), nullable=True),
    )
    op.add_column(
        "workspaces",
        sa.Column("working_hours_end", sa.Time(), nullable=True),
    )
    op.add_column(
        "workspaces",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_workspaces_org_deleted", "workspaces", ["organization_id", "deleted_at"]
    )

    # ── memberships: restructure from workspace-level to org-level ───────
    # drop old RLS policy that referenced workspace_id
    op.execute("DROP POLICY IF EXISTS memberships_isolation ON memberships")
    # drop old unique constraint
    op.drop_constraint("uq_membership_user_workspace", "memberships", type_="unique")
    # drop workspace_id FK + column
    op.drop_constraint(
        "memberships_workspace_id_fkey", "memberships", type_="foreignkey"
    )
    op.drop_column("memberships", "workspace_id")
    # add new columns
    op.add_column(
        "memberships",
        sa.Column("status", sa.String(32), nullable=False, server_default="active"),
    )
    op.add_column(
        "memberships",
        sa.Column(
            "joined_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.add_column(
        "memberships",
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    # new unique constraint + index
    op.create_unique_constraint(
        "uq_membership_user_org", "memberships", ["user_id", "organization_id"]
    )
    op.create_index(
        "ix_memberships_org_status", "memberships", ["organization_id", "status"]
    )
    # new org-level RLS policy
    op.execute(
        f"""
        CREATE POLICY memberships_isolation ON memberships
        FOR ALL
        USING (
            {bypass}
            OR user_id = {user_id}
            OR organization_id = {org_id}
        )
        WITH CHECK (
            {bypass}
            OR user_id = {user_id}
            OR organization_id = {org_id}
        )
        """
    )

    # ── workspace_members ────────────────────────────────────────────────
    op.create_table(
        "workspace_members",
        _uuid_pk(),
        sa.Column("membership_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["membership_id"], ["memberships.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "membership_id", "workspace_id", name="uq_workspace_member"
        ),
    )
    op.create_index(
        "ix_workspace_members_workspace", "workspace_members", ["workspace_id"]
    )
    op.execute("ALTER TABLE workspace_members ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE workspace_members FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY workspace_members_isolation ON workspace_members
        FOR ALL
        USING (
            {bypass}
            OR workspace_id = {workspace_id}
            OR workspace_id IN (
                SELECT w.id FROM workspaces w
                WHERE w.organization_id = {org_id}
            )
        )
        WITH CHECK (
            {bypass}
            OR workspace_id = {workspace_id}
            OR workspace_id IN (
                SELECT w.id FROM workspaces w
                WHERE w.organization_id = {org_id}
            )
        )
        """
    )

    # ── invites ──────────────────────────────────────────────────────────
    op.create_table(
        "invites",
        _uuid_pk(),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("role_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("invited_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status", sa.String(32), nullable=False, server_default="pending"
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["invited_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_invites_token_hash", "invites", ["token_hash"])
    op.create_index("ix_invites_status_expires", "invites", ["status", "expires_at"])
    op.execute(
        "CREATE UNIQUE INDEX uq_invite_active ON invites (organization_id, email) "
        "WHERE status = 'pending'"
    )
    op.execute("ALTER TABLE invites ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE invites FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY invites_isolation ON invites
        FOR ALL
        USING (
            {bypass}
            OR organization_id = {org_id}
        )
        WITH CHECK (
            {bypass}
            OR organization_id = {org_id}
        )
        """
    )


def downgrade() -> None:
    bypass = _bypass()
    user_id = _uuid_setting("app.user_id")
    org_id = _uuid_setting("app.organization_id")
    workspace_id = _uuid_setting("app.workspace_id")

    # invites
    op.execute("DROP POLICY IF EXISTS invites_isolation ON invites")
    op.drop_index("uq_invite_active", table_name="invites")
    op.drop_index("ix_invites_status_expires", table_name="invites")
    op.drop_index("ix_invites_token_hash", table_name="invites")
    op.drop_table("invites")

    # workspace_members
    op.execute("DROP POLICY IF EXISTS workspace_members_isolation ON workspace_members")
    op.drop_index("ix_workspace_members_workspace", table_name="workspace_members")
    op.drop_table("workspace_members")

    # memberships: restore old workspace-scoped schema
    op.execute("DROP POLICY IF EXISTS memberships_isolation ON memberships")
    op.drop_index("ix_memberships_org_status", table_name="memberships")
    op.drop_constraint("uq_membership_user_org", "memberships", type_="unique")
    op.drop_column("memberships", "last_seen_at")
    op.drop_column("memberships", "joined_at")
    op.drop_column("memberships", "status")
    op.add_column(
        "memberships",
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
    )
    op.create_foreign_key(
        "memberships_workspace_id_fkey",
        "memberships",
        "workspaces",
        ["workspace_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_membership_user_workspace", "memberships", ["user_id", "workspace_id"]
    )
    op.execute(
        f"""
        CREATE POLICY memberships_isolation ON memberships
        FOR ALL
        USING (
            {bypass}
            OR user_id = {user_id}
            OR (organization_id = {org_id} AND workspace_id = {workspace_id})
        )
        WITH CHECK (
            {bypass}
            OR user_id = {user_id}
            OR (organization_id = {org_id} AND workspace_id = {workspace_id})
        )
        """
    )

    # workspaces
    op.drop_index("ix_workspaces_org_deleted", table_name="workspaces")
    op.drop_column("workspaces", "deleted_at")
    op.drop_column("workspaces", "working_hours_end")
    op.drop_column("workspaces", "working_hours_start")
    op.drop_column("workspaces", "date_format")
    op.drop_column("workspaces", "locale")
    op.drop_column("workspaces", "currency")
    op.drop_column("workspaces", "timezone")

    # organizations
    op.drop_constraint("uq_org_stripe_customer", "organizations", type_="unique")
    op.drop_column("organizations", "deleted_at")
    op.drop_column("organizations", "stripe_customer_id")
    op.drop_column("organizations", "default_currency")
    op.drop_column("organizations", "plan_id")
