"""EPIC-07: Tasks module (tasks + task_time_entries).

Revision ID: 013_epic07_tasks
Revises: 012_drop_deals_fts_vector_column
Create Date: 2026-06-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "013_epic07_tasks"
down_revision: str | None = "012_drop_deals_fts_vector_column"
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
        "tasks",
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
            "assignee_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "parent_kind",
            sa.Text(),
            sa.CheckConstraint(
                "parent_kind IS NULL OR parent_kind IN ('lead', 'account', 'deal')",
                name="ck_tasks_parent_kind",
            ),
            nullable=True,
        ),
        sa.Column("parent_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("priority", sa.Text(), nullable=False, server_default="Medium"),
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
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("estimate_seconds", sa.BigInteger(), nullable=True),
        sa.Column("spent_seconds", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recurring_rule", sa.Text(), nullable=True),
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

    op.create_index("ix_tasks_ws_deleted", "tasks", ["workspace_id", "deleted_at"])
    op.create_index(
        "ix_tasks_ws_assignee_due", "tasks", ["workspace_id", "assignee_user_id", "due_at"]
    )
    op.create_index("ix_tasks_ws_stage", "tasks", ["workspace_id", "stage_id"])
    op.create_index(
        "ix_tasks_ws_parent", "tasks", ["workspace_id", "parent_kind", "parent_id"]
    )

    op.create_table(
        "task_time_entries",
        _uuid_pk(),
        sa.Column(
            "task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seconds", sa.BigInteger(), nullable=True),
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
    )

    op.create_index(
        "ix_task_time_entries_task_started",
        "task_time_entries",
        ["task_id", "started_at"],
    )
    # Partial UNIQUE: at most one running timer per user (ended_at IS NULL).
    op.create_index(
        "ix_task_time_entries_running",
        "task_time_entries",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )

    # RLS policies — MUST use the codebase bypass form.
    op.execute("ALTER TABLE tasks ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY tasks_workspace_isolation ON tasks
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )
    op.execute("ALTER TABLE task_time_entries ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY task_time_entries_workspace_isolation ON task_time_entries
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS task_time_entries_workspace_isolation ON task_time_entries"
    )
    op.drop_index("ix_task_time_entries_running", table_name="task_time_entries")
    op.drop_index("ix_task_time_entries_task_started", table_name="task_time_entries")
    op.drop_table("task_time_entries")

    op.execute("DROP POLICY IF EXISTS tasks_workspace_isolation ON tasks")
    op.drop_index("ix_tasks_ws_parent", table_name="tasks")
    op.drop_index("ix_tasks_ws_stage", table_name="tasks")
    op.drop_index("ix_tasks_ws_assignee_due", table_name="tasks")
    op.drop_index("ix_tasks_ws_deleted", table_name="tasks")
    op.drop_table("tasks")
