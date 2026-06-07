"""EPIC-03: RBAC — role_permissions table and role schema update.

Revision ID: 003_epic03_rbac
Revises: 002_epic02_orgs_workspaces_invites
Create Date: 2026-06-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "003_epic03_rbac"
down_revision: str | None = "002_epic02_orgs_workspaces_invites"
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


def upgrade() -> None:
    bypass = _bypass()

    # ── roles: add new columns ───────────────────────────────────────────
    op.add_column(
        "roles",
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.add_column(
        "roles",
        sa.Column("display_name", sa.Text(), nullable=True),
    )
    op.add_column(
        "roles",
        sa.Column("scope_kind", sa.String(32), nullable=False, server_default="organization"),
    )
    op.add_column(
        "roles",
        sa.Column("is_built_in", sa.Boolean(), nullable=False, server_default="true"),
    )

    # Populate display_name from name
    op.execute("UPDATE roles SET display_name = initcap(name)")

    # Make display_name non-nullable now that it has values
    op.alter_column("roles", "display_name", nullable=False)

    # Drop old is_system column (renamed to is_built_in)
    op.drop_column("roles", "is_system")

    # Drop old global unique constraint on name
    op.drop_index("ix_roles_name", table_name="roles", if_exists=True)
    op.drop_constraint("roles_name_key", table_name="roles", type_="unique")

    # Partial unique index for built-in roles (organization_id IS NULL)
    op.execute(
        "CREATE UNIQUE INDEX uq_roles_builtin_name ON roles (name) WHERE organization_id IS NULL"
    )
    # Unique index for org-custom roles
    op.execute(
        "CREATE UNIQUE INDEX uq_roles_org_name ON roles (organization_id, name) WHERE organization_id IS NOT NULL"
    )

    # ── role_permissions table ───────────────────────────────────────────
    op.create_table(
        "role_permissions",
        _uuid_pk(),
        sa.Column("role_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("permission", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("role_id", "permission", name="uq_role_permissions_role_perm"),
    )
    op.create_index("ix_role_permissions_role", "role_permissions", ["role_id"])

    # ── RLS for role_permissions ─────────────────────────────────────────
    op.execute("ALTER TABLE role_permissions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE role_permissions FORCE ROW LEVEL SECURITY")

    op.execute(
        f"""
        CREATE POLICY role_permissions_read ON role_permissions
          FOR SELECT USING (true)
        """
    )
    op.execute(
        f"""
        CREATE POLICY role_permissions_write ON role_permissions
          FOR INSERT WITH CHECK ({bypass})
        """
    )
    op.execute(
        f"""
        CREATE POLICY role_permissions_delete ON role_permissions
          FOR DELETE USING ({bypass})
        """
    )


def downgrade() -> None:
    # Drop role_permissions table
    op.execute("DROP TABLE IF EXISTS role_permissions CASCADE")

    # Restore roles table
    op.drop_index("uq_roles_builtin_name", table_name="roles", if_exists=True)
    op.drop_index("uq_roles_org_name", table_name="roles", if_exists=True)
    op.drop_column("roles", "is_built_in")
    op.drop_column("roles", "scope_kind")
    op.drop_column("roles", "display_name")
    op.drop_column("roles", "organization_id")

    op.add_column(
        "roles",
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default="true"),
    )
    op.create_unique_constraint("roles_name_key", "roles", ["name"])
