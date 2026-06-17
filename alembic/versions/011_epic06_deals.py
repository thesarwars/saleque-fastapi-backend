"""EPIC-06: Deals module.

Revision ID: 011_epic06_deals
Revises: 010_user_soft_delete
Create Date: 2026-06-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "011_epic06_deals"
down_revision: str | None = "010_user_soft_delete"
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
        "deals",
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
            "account_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "linked_lead_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("leads.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("currency", sa.Text(), nullable=False, server_default="USD"),
        sa.Column(
            "pipeline_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pipelines.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "stage_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pipeline_stages.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("priority", sa.Text(), nullable=False, server_default="Medium"),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("contact_name", sa.Text(), nullable=True),
        sa.Column("contact_email", sa.Text(), nullable=True),
        sa.Column("close_date", sa.Date(), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("close_reason", sa.Text(), nullable=True),
        sa.Column(
            "win_probability",
            sa.SmallInteger(),
            sa.CheckConstraint(
                "win_probability IS NULL OR (win_probability >= 0 AND win_probability <= 100)",
                name="ck_deals_win_probability",
            ),
            nullable=True,
        ),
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
        sa.Column(
            "fts_vector",
            postgresql.TSVECTOR(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    # Standard indexes
    op.create_index("ix_deals_ws_deleted", "deals", ["workspace_id", "deleted_at"])
    op.create_index(
        "ix_deals_ws_pipeline_stage", "deals", ["workspace_id", "pipeline_id", "stage_id"]
    )
    op.create_index("ix_deals_ws_owner", "deals", ["workspace_id", "owner_user_id"])
    op.create_index("ix_deals_ws_close_date", "deals", ["workspace_id", "close_date"])

    # GIN FTS index on generated tsvector from (name || ' ' || coalesce(contact_name, ''))
    op.create_index(
        "ix_deals_fts",
        "deals",
        [sa.text("to_tsvector('english', name || ' ' || coalesce(contact_name, ''))")],
        postgresql_using="gin",
    )

    # RLS policy — MUST use the codebase bypass form
    op.execute("ALTER TABLE deals ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY deals_workspace_isolation ON deals
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS deals_workspace_isolation ON deals")
    op.drop_index("ix_deals_fts", table_name="deals")
    op.drop_index("ix_deals_ws_close_date", table_name="deals")
    op.drop_index("ix_deals_ws_owner", table_name="deals")
    op.drop_index("ix_deals_ws_pipeline_stage", table_name="deals")
    op.drop_index("ix_deals_ws_deleted", table_name="deals")
    op.drop_table("deals")
