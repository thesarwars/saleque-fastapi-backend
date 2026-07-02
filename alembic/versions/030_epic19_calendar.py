"""EPIC-19 (STORY-072): calendar_connections + calendar_events_sync tables.

Revision ID: 030_epic19_calendar
Revises: 029_epic19_task_recurrence
Create Date: 2026-07-02

Design notes
------------
Two tables, TWO DIFFERENT RLS scopes (sign-off addendum R1 — this is the
critical distinction of this revision; do not collapse them into one shape).

``calendar_connections`` — USER-scoped-global
    One Google Calendar OAuth connection per user (connected from
    ``/settings/profile``, which is a user-level setting, not a workspace
    one).  NO ``organization_id`` / ``workspace_id`` columns.  Mirrors
    ``web_push_subscriptions`` (025_epic26_web_push_subscriptions.py)
    EXACTLY for the RLS shape: ``user_id`` FK -> ``users.id`` ON DELETE
    CASCADE + an index on ``user_id``, RLS policy keyed on
    ``app.user_id`` with the ``app.rls_bypass`` disjunct.

    A partial UNIQUE index on ``(user_id, provider) WHERE deleted_at IS
    NULL`` (R3) is the ON CONFLICT target the T8 callback handler upserts
    against — at most one *active* connection per (user, provider).

    Disconnect is a soft-delete: ``status`` + null tokens, never a row
    delete (D4) — the partial unique index frees the slot for reconnect.

``calendar_events_sync`` — WORKSPACE-scoped
    Maps a workspace task to the Google Calendar event created for it (on
    the assignee's calendar).  Includes ``organization_id`` +
    ``workspace_id`` + ``user_id`` (assignee), RLS policy keyed on
    ``app.workspace_id`` — mirrors ``workspace_integrations``
    (028_epic24_workspace_integrations.py lines ~135-149) EXACTLY for the
    RLS shape.  ``user_id``/``task_id`` are explicit DB-level FKs but the
    ORM models (models.py) do NOT declare relationship()s to the task
    module's ORM classes — modular-monolith boundary; cross-module data
    access happens through the task module's service layer, not ORM joins.

    A partial UNIQUE index on ``(task_id, user_id) WHERE deleted_at IS
    NULL`` is the idempotency / upsert target: unmapping is a soft-delete
    (D4), which frees the slot for re-mapping.

CHECK constraints (D2, ``ck_`` naming convention mirrors 028)
    - ``calendar_connections.status``   IN ('connected', 'disconnected', 'error')
    - ``calendar_events_sync.status``   IN ('pending', 'synced', 'error')

server_default trap (Round 1 finding)
    028 has a live bug where ``server_default="'disconnected'"`` renders as
    ``DEFAULT '''disconnected'''`` (over-quoted — the literal value stored
    is the 3-quote string, not the intended one).  Both ``status`` columns
    here deliberately carry NO ``server_default`` at all; the repository/
    service layer always supplies ``status`` explicitly on INSERT.  This
    sidesteps the trap rather than trying to get the quoting right.

Downgrade
    Drop each policy, then NO FORCE, then the indexes, then the table —
    mirrors 025/028 exactly.  No data loss on upgrade (new tables only).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "030_epic19_calendar"
down_revision: str | None = "029_epic19_task_recurrence"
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
    # calendar_connections — USER-scoped-global (mirrors web_push_subscriptions)
    # ------------------------------------------------------------------
    op.create_table(
        "calendar_connections",
        _uuid_pk(),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=True),
        sa.Column("access_token_encrypted", sa.Text(), nullable=True),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sync_token", sa.Text(), nullable=True),
        sa.Column("channel_id", sa.Text(), nullable=True),
        sa.Column("channel_expiration", sa.DateTime(timezone=True), nullable=True),
        # No server_default — see "server_default trap" note above. The
        # repository/service layer always supplies status explicitly.
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # Soft-delete only (D4) — no purged_at; connections are user-global
        # settings, not trash-listed records.
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "status IN ('connected', 'disconnected', 'error')",
            name="ck_calendar_connections_status",
        ),
    )

    op.create_index(
        "ix_calendar_connections_user_id",
        "calendar_connections",
        ["user_id"],
    )

    # R3 — partial UNIQUE: at most one *active* connection per (user, provider).
    # This is the ON CONFLICT target for the T8 callback upsert.
    op.create_index(
        "uq_calendar_connections_user_provider_active",
        "calendar_connections",
        ["user_id", "provider"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    # RLS — mirrors 025_epic26_web_push_subscriptions.py EXACTLY. Per-user
    # scoping, NOT the workspace policy shape used below for the other table.
    op.execute("ALTER TABLE calendar_connections ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE calendar_connections FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY calendar_connections_user_access ON calendar_connections
            FOR ALL
            USING (
                {bypass}
                OR user_id = current_setting('app.user_id', true)::uuid
            )
            WITH CHECK (
                {bypass}
                OR user_id = current_setting('app.user_id', true)::uuid
            )
        """
    )

    # ------------------------------------------------------------------
    # calendar_events_sync — WORKSPACE-scoped (mirrors workspace_integrations)
    # ------------------------------------------------------------------
    op.create_table(
        "calendar_events_sync",
        _uuid_pk(),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("google_event_id", sa.Text(), nullable=True),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_synced_hash", sa.Text(), nullable=True),
        # No server_default — see "server_default trap" note above.
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # Soft-delete only (D4) — unmapping never row-deletes.
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "status IN ('pending', 'synced', 'error')",
            name="ck_calendar_events_sync_status",
        ),
    )

    # Plain index for the common query pattern (workspace_id, user_id) — T9/T10
    # sweep "all mappings for this assignee in this workspace".
    op.create_index(
        "ix_calendar_events_sync_ws_user",
        "calendar_events_sync",
        ["workspace_id", "user_id"],
    )

    # D4/idempotency — partial UNIQUE: at most one *active* mapping per
    # (task_id, user_id). ON CONFLICT target for the outbound sync upsert.
    op.create_index(
        "uq_calendar_events_sync_task_user_active",
        "calendar_events_sync",
        ["task_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    # RLS — mirrors 028_epic24_workspace_integrations.py lines ~135-149 EXACTLY.
    # Workspace scoping, NOT the per-user policy shape used above.
    op.execute("ALTER TABLE calendar_events_sync ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE calendar_events_sync FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY calendar_events_sync_workspace_access ON calendar_events_sync
            USING (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
            WITH CHECK (
                {bypass}
                OR workspace_id = current_setting('app.workspace_id', true)::uuid
            )
        """
    )


def downgrade() -> None:
    # ------------------------------------------------------------------
    # calendar_events_sync
    # ------------------------------------------------------------------
    op.execute(
        "DROP POLICY IF EXISTS calendar_events_sync_workspace_access"
        " ON calendar_events_sync"
    )
    op.execute("ALTER TABLE calendar_events_sync NO FORCE ROW LEVEL SECURITY")
    op.drop_index(
        "uq_calendar_events_sync_task_user_active",
        table_name="calendar_events_sync",
    )
    op.drop_index(
        "ix_calendar_events_sync_ws_user",
        table_name="calendar_events_sync",
    )
    op.drop_table("calendar_events_sync")

    # ------------------------------------------------------------------
    # calendar_connections
    # ------------------------------------------------------------------
    op.execute(
        "DROP POLICY IF EXISTS calendar_connections_user_access"
        " ON calendar_connections"
    )
    op.execute("ALTER TABLE calendar_connections NO FORCE ROW LEVEL SECURITY")
    op.drop_index(
        "uq_calendar_connections_user_provider_active",
        table_name="calendar_connections",
    )
    op.drop_index(
        "ix_calendar_connections_user_id",
        table_name="calendar_connections",
    )
    op.drop_table("calendar_connections")
