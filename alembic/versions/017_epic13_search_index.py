"""EPIC-13: search_index table for global full-text search.

Revision ID: 017_epic13_search_index
Revises: 016_epic11_notifications
Create Date: 2026-06-22

Design notes
------------
Primary-key choice
    The search row ``id`` is intentionally set to equal the source ``record_id``
    (the UUID of the originating lead/account/deal/task/activity row).  This
    means ON CONFLICT(id) can be used for upserts, keeping indexer code simple.
    The ``(workspace_id, record_kind, record_id)`` UNIQUE constraint reinforces
    the natural key and lets callers upsert by either path.

``tsv`` column — INTENTIONAL generated column (not dead column)
    Unlike the dead ``fts_vector`` column that was dropped from ``deals`` in
    migration ``012_drop_deals_fts_vector_column.py``, the ``tsv`` column here
    is a *PostgreSQL GENERATED ALWAYS AS … STORED* column.  The DB computes and
    persists it automatically on every INSERT/UPDATE.  The indexer/application
    layer NEVER writes to ``tsv`` — writing to a generated column raises a
    PostgreSQL error.  The GIN index on ``tsv`` powers websearch_to_tsquery()
    lookups.

RLS policy
    Uses the bypass-disjunct form (mirrored from 016_epic11_notifications.py
    lines 85–94) so that the background indexer worker (which calls
    ``set_rls_bypass(True)``) can INSERT/UPDATE rows, while normal sessions see
    only their own workspace's records.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "017_epic13_search_index"
down_revision: str | None = "016_epic11_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID7 = sa.text("uuidv7()")


def _bypass() -> str:
    return "current_setting('app.rls_bypass', true) = 'true'"


def upgrade() -> None:
    bypass = _bypass()

    # ------------------------------------------------------------------
    # search_index
    # ------------------------------------------------------------------
    op.create_table(
        "search_index",
        # id == record_id (source row UUID); see design notes above.
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("record_kind", sa.Text(), nullable=False),
        # record_id is stored explicitly too so queries can reference it by name.
        sa.Column("record_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("subtitle", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "tags",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "workspace_id",
            "record_kind",
            "record_id",
            name="uq_search_index_ws_kind_record",
        ),
    )

    # Composite index for workspace + kind lookups (first filter in every query).
    op.create_index(
        "ix_search_index_ws_kind",
        "search_index",
        ["workspace_id", "record_kind"],
    )

    # ``tsv`` — GENERATED ALWAYS AS STORED column (NOT NULL).
    # Cannot be expressed via op.add_column because SQLAlchemy's Column does not
    # support DDL-level GENERATED expressions portably; raw SQL is correct here.
    op.execute(
        """
        ALTER TABLE search_index
            ADD COLUMN tsv tsvector
                GENERATED ALWAYS AS (
                    to_tsvector(
                        'english',
                        title
                        || ' ' || coalesce(subtitle, '')
                        || ' ' || coalesce(body, '')
                    )
                ) STORED
        """
    )

    # GIN index on the generated tsvector column for fast FTS.
    op.execute("CREATE INDEX ix_search_index_tsv ON search_index USING GIN (tsv)")

    # RLS — bypass disjunct allows the indexer worker to write rows;
    # regular sessions see only rows whose workspace_id matches the
    # session-local app.workspace_id setting.
    # FORCE ROW LEVEL SECURITY enforces the policy even for table owners
    # and superusers (defence-in-depth; consistent with initial schema
    # pattern for core tables).
    op.execute("ALTER TABLE search_index ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE search_index FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY search_index_workspace_access ON search_index
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS search_index_workspace_access ON search_index"
    )
    op.execute("ALTER TABLE search_index NO FORCE ROW LEVEL SECURITY")
    op.execute("DROP INDEX IF EXISTS ix_search_index_tsv")
    op.drop_index("ix_search_index_ws_kind", table_name="search_index")
    op.drop_table("search_index")
