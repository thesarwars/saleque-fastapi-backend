"""Add purged_at to the remaining soft-deletable tables.

Revision ID: 026_purged_at_remaining_tables
Revises: 025_epic26_web_push_subscriptions
Create Date: 2026-06-28

Migration 024 added ``purged_at`` to leads/accounts/deals/tasks/activities, but
the ``SoftDelete`` mixin is also applied to the Tag, Pipeline, PipelineStage and
CustomField models.  Their tables were left without the column, so any query
that loads those entities (e.g. listing leads, which eager-loads tags) failed
with ``column tags.purged_at does not exist``.  This migration brings those
tables in line with the mixin.

See 024_purged_at_soft_delete for the soft-delete lifecycle notes.
"""

from alembic import op
import sqlalchemy as sa

revision = "026_purged_at_remaining_tables"
down_revision = "025_epic26_web_push_subscriptions"
branch_labels = None
depends_on = None

_TABLES = ["tags", "pipelines", "pipeline_stages", "custom_fields"]


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            f"ix_{table}_purged_at",
            table,
            ["workspace_id", "purged_at"],
        )


def downgrade() -> None:
    for table in _TABLES:
        op.drop_index(f"ix_{table}_purged_at", table_name=table)
        op.drop_column(table, "purged_at")
