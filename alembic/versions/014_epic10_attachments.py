"""EPIC-10: Attachments module (attachments + attachment_links).

Revision ID: 014_epic10_attachments
Revises: 013_epic07_tasks
Create Date: 2026-06-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "014_epic10_attachments"
down_revision: str | None = "013_epic07_tasks"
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

    # ------------------------------------------------------------------
    # attachments
    # ------------------------------------------------------------------
    op.create_table(
        "attachments",
        _uuid_pk(),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "uploaded_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("mime_type", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("storage_backend", sa.Text(), nullable=False, server_default="local"),
        sa.Column("source", sa.Text(), nullable=False, server_default="user_upload"),
        sa.Column("is_temporary", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("attached_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint("storage_key", name="uq_attachments_storage_key"),
    )

    op.create_index("ix_attachments_ws_deleted", "attachments", ["workspace_id", "deleted_at"])
    op.create_index(
        "ix_attachments_tmp_created", "attachments", ["is_temporary", "created_at"]
    )

    # RLS
    op.execute("ALTER TABLE attachments ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY attachments_workspace_isolation ON attachments
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )

    # ------------------------------------------------------------------
    # attachment_links
    # ------------------------------------------------------------------
    op.create_table(
        "attachment_links",
        _uuid_pk(),
        sa.Column(
            "attachment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("attachments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_kind",
            sa.Text(),
            sa.CheckConstraint(
                "parent_kind IN ('lead', 'account', 'deal', 'task', 'activity')",
                name="ck_attachment_links_parent_kind",
            ),
            nullable=False,
        ),
        sa.Column("parent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("usage", sa.Text(), nullable=False, server_default="''"),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "attachment_id",
            "parent_kind",
            "parent_id",
            "usage",
            name="uq_attachment_links_attach_parent_usage",
        ),
    )

    op.create_index(
        "ix_attachment_links_ws_parent",
        "attachment_links",
        ["workspace_id", "parent_kind", "parent_id"],
    )

    # RLS
    op.execute("ALTER TABLE attachment_links ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY attachment_links_workspace_isolation ON attachment_links
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS attachment_links_workspace_isolation ON attachment_links"
    )
    op.drop_index("ix_attachment_links_ws_parent", table_name="attachment_links")
    op.drop_table("attachment_links")

    op.execute(
        "DROP POLICY IF EXISTS attachments_workspace_isolation ON attachments"
    )
    op.drop_index("ix_attachments_tmp_created", table_name="attachments")
    op.drop_index("ix_attachments_ws_deleted", table_name="attachments")
    op.drop_table("attachments")
