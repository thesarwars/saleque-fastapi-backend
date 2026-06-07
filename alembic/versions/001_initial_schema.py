"""Initial schema: EPIC-01 foundation, UUID v7 defaults, row-level security.

Revision ID: 001_initial_schema
Revises:
Create Date: 2026-06-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")

_RLS_TABLES = (
    "roles",
    "users",
    "organizations",
    "workspaces",
    "memberships",
    "oauth_accounts",
    "user_sessions",
    "audit_log",
)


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


def _enable_rls_policies() -> None:
    for table in _RLS_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    bypass = _bypass()
    user_id = _uuid_setting("app.user_id")
    org_id = _uuid_setting("app.organization_id")
    workspace_id = _uuid_setting("app.workspace_id")

    op.execute(
        f"""
        CREATE POLICY users_isolation ON users
        FOR ALL
        USING ({bypass} OR id = {user_id})
        WITH CHECK ({bypass} OR id = {user_id})
        """
    )
    op.execute(
        f"""
        CREATE POLICY oauth_accounts_isolation ON oauth_accounts
        FOR ALL
        USING ({bypass} OR user_id = {user_id})
        WITH CHECK ({bypass} OR user_id = {user_id})
        """
    )
    op.execute(
        f"""
        CREATE POLICY user_sessions_isolation ON user_sessions
        FOR ALL
        USING ({bypass} OR user_id = {user_id})
        WITH CHECK ({bypass} OR user_id = {user_id})
        """
    )
    op.execute(
        f"""
        CREATE POLICY organizations_isolation ON organizations
        FOR ALL
        USING ({bypass} OR id = {org_id})
        WITH CHECK ({bypass} OR id = {org_id})
        """
    )
    op.execute(
        f"""
        CREATE POLICY workspaces_isolation ON workspaces
        FOR ALL
        USING (
            {bypass}
            OR id = {workspace_id}
            OR organization_id = {org_id}
        )
        WITH CHECK (
            {bypass}
            OR id = {workspace_id}
            OR organization_id = {org_id}
        )
        """
    )
    op.execute(
        f"""
        CREATE POLICY memberships_isolation ON memberships
        FOR ALL
        USING (
            {bypass}
            OR user_id = {user_id}
            OR (
                organization_id = {org_id}
                AND workspace_id = {workspace_id}
            )
        )
        WITH CHECK (
            {bypass}
            OR user_id = {user_id}
            OR (
                organization_id = {org_id}
                AND workspace_id = {workspace_id}
            )
        )
        """
    )
    op.execute(
        f"""
        CREATE POLICY audit_log_isolation ON audit_log
        FOR ALL
        USING (
            {bypass}
            OR organization_id IS NULL
            OR organization_id = {org_id}
        )
        WITH CHECK (
            {bypass}
            OR organization_id IS NULL
            OR organization_id = {org_id}
        )
        """
    )
    op.execute(
        """
        CREATE POLICY roles_read ON roles
        FOR SELECT
        USING (true)
        """
    )
    op.execute(
        f"""
        CREATE POLICY roles_write ON roles
        FOR INSERT
        WITH CHECK ({bypass})
        """
    )
    op.execute(
        f"""
        CREATE POLICY roles_update ON roles
        FOR UPDATE
        USING ({bypass})
        WITH CHECK ({bypass})
        """
    )


def _drop_rls_policies() -> None:
    for table in _RLS_TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

    op.execute("DROP POLICY IF EXISTS users_isolation ON users")
    op.execute("DROP POLICY IF EXISTS oauth_accounts_isolation ON oauth_accounts")
    op.execute("DROP POLICY IF EXISTS user_sessions_isolation ON user_sessions")
    op.execute("DROP POLICY IF EXISTS organizations_isolation ON organizations")
    op.execute("DROP POLICY IF EXISTS workspaces_isolation ON workspaces")
    op.execute("DROP POLICY IF EXISTS memberships_isolation ON memberships")
    op.execute("DROP POLICY IF EXISTS audit_log_isolation ON audit_log")
    op.execute("DROP POLICY IF EXISTS roles_read ON roles")
    op.execute("DROP POLICY IF EXISTS roles_write ON roles")
    op.execute("DROP POLICY IF EXISTS roles_update ON roles")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS citext")

    op.create_table(
        "roles",
        _uuid_pk(),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.text("true")),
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )

    op.create_table(
        "users",
        _uuid_pk(),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="pending_verification",
        ),
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_active_workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )

    op.create_table(
        "organizations",
        _uuid_pk(),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=255), nullable=False),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=False),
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
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )

    op.create_table(
        "workspaces",
        _uuid_pk(),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=255), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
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
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "slug", name="uq_workspace_org_slug"),
    )

    op.create_table(
        "memberships",
        _uuid_pk(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role_id", postgresql.UUID(as_uuid=True), nullable=False),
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
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "workspace_id", name="uq_membership_user_workspace"),
    )

    op.create_table(
        "oauth_accounts",
        _uuid_pk(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_user_id", sa.String(length=255), nullable=False),
        sa.Column("access_token_encrypted", sa.Text(), nullable=True),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "provider_user_id", name="uq_oauth_provider_user"),
    )

    op.create_table(
        "user_sessions",
        _uuid_pk(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("family_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("refresh_token_hash", sa.String(length=64), nullable=False),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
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
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "audit_log",
        _uuid_pk(),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=True),
        sa.Column("resource_id", sa.String(length=64), nullable=True),
        sa.Column("metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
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
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )

    _enable_rls_policies()


def downgrade() -> None:
    _drop_rls_policies()
    op.drop_table("audit_log")
    op.drop_table("user_sessions")
    op.drop_table("oauth_accounts")
    op.drop_table("memberships")
    op.drop_table("workspaces")
    op.drop_table("organizations")
    op.drop_table("users")
    op.drop_table("roles")
