"""EPIC-05: Accounts module + leads.account_id FK.

Revision ID: 008_epic05_accounts_and_lead_account_id
Revises: 007_epic08_activities
Create Date: 2026-06-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "008_epic05_accounts_and_lead_account_id"
down_revision: str | None = "007_epic08_activities"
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

    op.create_table(
        "accounts",
        _uuid_pk(),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=False,
        ),
        sa.Column(
            "manager_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("industry", sa.Text(), nullable=True),
        sa.Column("segment", sa.Text(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="Seed"),
        sa.Column("size_employees", sa.Integer(), nullable=True),
        sa.Column("revenue_cents", sa.BigInteger(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("website", sa.Text(), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("image_url", sa.Text(), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index("ix_accounts_ws_deleted", "accounts", ["workspace_id", "deleted_at"])
    op.create_index("ix_accounts_ws_status", "accounts", ["workspace_id", "status"])
    op.create_index("ix_accounts_ws_owner", "accounts", ["workspace_id", "owner_user_id"])
    op.create_index("ix_accounts_ws_activity", "accounts", ["workspace_id", "last_activity_at"])
    op.create_index("ix_accounts_ws_name", "accounts", ["workspace_id", "name"])

    op.execute("ALTER TABLE accounts ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY accounts_workspace_isolation ON accounts
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )

    # Add account_id to leads
    op.add_column(
        "leads",
        sa.Column(
            "account_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_leads_account",
        "leads",
        ["account_id"],
        postgresql_where=sa.text("account_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_leads_account", table_name="leads")
    op.drop_column("leads", "account_id")
    op.execute("DROP POLICY IF EXISTS accounts_workspace_isolation ON accounts")
    op.drop_index("ix_accounts_ws_name", table_name="accounts")
    op.drop_index("ix_accounts_ws_activity", table_name="accounts")
    op.drop_index("ix_accounts_ws_owner", table_name="accounts")
    op.drop_index("ix_accounts_ws_status", table_name="accounts")
    op.drop_index("ix_accounts_ws_deleted", table_name="accounts")
    op.drop_table("accounts")
