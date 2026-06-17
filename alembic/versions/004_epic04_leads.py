"""EPIC-04: Leads module — leads table.

Revision ID: 004_epic04_leads
Revises: 003_epic03_rbac
Create Date: 2026-06-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "004_epic04_leads"
down_revision: str | None = "003_epic03_rbac"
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
        "leads",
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
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column("company_name", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("linkedin_url", sa.Text(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="Natural"),
        sa.Column("source", sa.String(64), nullable=True),
        sa.Column("deal_potential_cents", sa.BigInteger(), nullable=True),
        sa.Column("currency", sa.String(8), nullable=False, server_default="USD"),
        sa.Column("next_action", sa.Text(), nullable=True),
        sa.Column("image_url", sa.Text(), nullable=True),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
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

    # Indexes
    op.create_index("ix_leads_ws_deleted", "leads", ["workspace_id", "deleted_at"])
    op.create_index("ix_leads_ws_status", "leads", ["workspace_id", "status"])
    op.create_index("ix_leads_ws_owner", "leads", ["workspace_id", "owner_user_id"])
    op.create_index(
        "ix_leads_ws_activity",
        "leads",
        ["workspace_id", "last_activity_at"],
    )

    # Row-level security
    op.execute("ALTER TABLE leads ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY leads_workspace_isolation ON leads
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS leads_workspace_isolation ON leads")
    op.drop_index("ix_leads_ws_activity", table_name="leads")
    op.drop_index("ix_leads_ws_owner", table_name="leads")
    op.drop_index("ix_leads_ws_status", table_name="leads")
    op.drop_index("ix_leads_ws_deleted", table_name="leads")
    op.drop_table("leads")
