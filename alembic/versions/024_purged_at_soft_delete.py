"""Add purged_at column to all soft-deletable entity tables.

Revision ID: 024_purged_at_soft_delete
Revises: 023_epic18_csv_jobs
Create Date: 2026-06-25

Design notes
------------
purged_at is a second soft-delete timestamp.  When set it means the record
has been "emptied from trash" by the user (or the 30-day auto-purge fired),
but the row is NEVER physically deleted from the database.  Only a future
super-admin confirmation flow will issue the actual DELETE SQL.

Lifecycle
---------
  active      : deleted_at IS NULL  and  purged_at IS NULL
  in-trash    : deleted_at IS NOT NULL  and  purged_at IS NULL
  purged      : deleted_at IS NOT NULL  and  purged_at IS NOT NULL
               (invisible everywhere; only super-admin can see/restore)
"""

from alembic import op
import sqlalchemy as sa

revision = "024_purged_at_soft_delete"
down_revision = "023_epic18_csv_jobs"
branch_labels = None
depends_on = None

_TABLES = ["leads", "accounts", "deals", "tasks", "activities"]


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
