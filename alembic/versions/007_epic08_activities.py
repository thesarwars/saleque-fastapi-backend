"""EPIC-08: Activity timeline.

Revision ID: 007_epic08_activities
Revises: 006_epic09_tags_custom_fields_pipelines
Create Date: 2026-06-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "007_epic08_activities"
down_revision: str | None = "006_epic09_tags_custom_fields_pipelines"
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
        "activities",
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
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("parent_kind", sa.String(32), nullable=False),
        sa.Column("parent_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("direction", sa.String(16), nullable=True),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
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

    op.create_index(
        "ix_activities_ws_parent",
        "activities",
        ["workspace_id", "parent_kind", "parent_id", "occurred_at"],
        postgresql_ops={"occurred_at": "DESC"},
    )
    op.create_index(
        "ix_activities_ws_kind",
        "activities",
        ["workspace_id", "kind", "occurred_at"],
        postgresql_ops={"occurred_at": "DESC"},
    )
    op.create_index(
        "ix_activities_payload_gin",
        "activities",
        ["payload"],
        postgresql_using="gin",
    )

    op.execute("ALTER TABLE activities ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY activities_workspace_isolation ON activities
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS activities_workspace_isolation ON activities")
    op.drop_index("ix_activities_payload_gin", table_name="activities")
    op.drop_index("ix_activities_ws_kind", table_name="activities")
    op.drop_index("ix_activities_ws_parent", table_name="activities")
    op.drop_table("activities")
