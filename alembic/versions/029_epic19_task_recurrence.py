"""EPIC-19 (STORY-073): task recurrence columns + FORCE RLS retrofit.

Revision ID: 029_epic19_task_recurrence
Revises: 028_epic24_workspace_integrations
Create Date: 2026-07-02

Design notes
------------
Recurrence columns (on ``tasks``)
    ``tasks.recurring_rule`` (RRULE string) already exists from
    013_epic07_tasks and is NOT touched here. This migration adds the
    idempotency/off-switch scaffolding around it:

    - ``recurrence_parent_id`` — self-referential FK to ``tasks.id``.
      NULL on the series root; set to the root task's id on every spawned
      instance. ``ON DELETE SET NULL`` mirrors the other optional FKs on
      this table (e.g. ``assignee_user_id``) — a hard delete of the root
      (which should never happen under the no-hard-delete rule) must not
      cascade-delete spawned children.
    - ``occurrence_idx`` — 0 on the root, 1..N on spawned instances.
    - ``recurrence_enabled`` — off switch; defaults to true so existing
      rows (and new tasks that set a ``recurring_rule``) keep recurring
      until explicitly disabled.
    - ``recurrence_spawn_on`` — 'completed_at' (default) or 'due_at',
      gated by a CHECK constraint mirroring the ``ck_`` naming pattern
      used in 028_epic24_workspace_integrations.

Idempotency index
    Partial UNIQUE index on (workspace_id, recurrence_parent_id,
    occurrence_idx) WHERE recurrence_parent_id IS NOT NULL. This is the
    ON CONFLICT target for the spawn worker (D1/D5 in the EPIC-19
    sign-off): a replayed spawn for the same (parent, occurrence_idx) is
    a no-op instead of creating a duplicate instance.

R2 — FORCE ROW LEVEL SECURITY retrofit (real live gap)
    013_epic07_tasks.py enabled RLS on ``tasks`` and ``task_time_entries``
    but never added FORCE. 020_force_rls_leads_deals.py retrofitted FORCE
    for leads/deals but missed tasks. Because the app connects as the
    table-owner role (``saleque``), RLS was NOT actually enforced for
    these two tables. This migration closes that gap, mirroring
    020_force_rls_leads_deals.py exactly.

Downgrade
    Exact reverse, no data loss on upgrade: NO FORCE ROW LEVEL SECURITY
    on both tables, then drop the partial unique index, the CHECK
    constraint, the FK constraint, and finally the four columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "029_epic19_task_recurrence"
down_revision: str | None = "028_epic24_workspace_integrations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # Recurrence columns on tasks
    # ------------------------------------------------------------------
    op.add_column(
        "tasks",
        sa.Column(
            "recurrence_parent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "tasks",
        sa.Column("occurrence_idx", sa.Integer(), nullable=True),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "recurrence_enabled",
            sa.Boolean(),
            nullable=False,
            server_default="true",
        ),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "recurrence_spawn_on",
            sa.Text(),
            nullable=False,
            server_default="completed_at",
        ),
    )
    op.create_check_constraint(
        "ck_tasks_recurrence_spawn_on",
        "tasks",
        "recurrence_spawn_on IN ('completed_at', 'due_at')",
    )

    # Partial UNIQUE — idempotency target for the spawn worker: a replayed
    # spawn for the same (parent, occurrence_idx) in the same workspace
    # is a no-op (ON CONFLICT DO NOTHING) instead of a duplicate instance.
    op.create_index(
        "uq_tasks_recurrence_parent_occurrence",
        "tasks",
        ["workspace_id", "recurrence_parent_id", "occurrence_idx"],
        unique=True,
        postgresql_where=sa.text("recurrence_parent_id IS NOT NULL"),
    )

    # ------------------------------------------------------------------
    # R2 — FORCE ROW LEVEL SECURITY retrofit (mirrors 020_force_rls_leads_deals)
    # ------------------------------------------------------------------
    op.execute("ALTER TABLE tasks FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE task_time_entries FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE task_time_entries NO FORCE ROW LEVEL SECURITY")

    op.drop_index("uq_tasks_recurrence_parent_occurrence", table_name="tasks")
    op.drop_constraint("ck_tasks_recurrence_spawn_on", "tasks", type_="check")
    op.drop_constraint("tasks_recurrence_parent_id_fkey", "tasks", type_="foreignkey")

    op.drop_column("tasks", "recurrence_spawn_on")
    op.drop_column("tasks", "recurrence_enabled")
    op.drop_column("tasks", "occurrence_idx")
    op.drop_column("tasks", "recurrence_parent_id")
