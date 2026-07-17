"""EPIC-28 (STORY-077): mail_threads, mail_messages, mail_recipients,
mail_sync_state — the mailbox persistence layer.

Revision ID: 039_mailbox
Revises: 038_email_setup_pop3
Create Date: 2026-07-17

Design notes
------------
Four tables, ALL user-private RLS (mirrors ``inoutbound_email_setup`` /
``calendar_connections`` EXACTLY — see 037_email_account_setup): policy
keyed on ``owner_user_id = current_setting('app.user_id', true)::uuid``
with the standard ``app.rls_bypass`` disjunct.

``mail_threads`` / ``mail_messages`` carry ``organization_id`` +
``workspace_id`` NOT NULL (quota/billing attribution per the EPIC-28 risk
note — the mailbox is user-global but storage quota is workspace-scoped),
with real DB-level foreign keys to ``organizations`` / ``workspaces``
(ON DELETE CASCADE) — this follows the schema docs' "NOT NULL ->
organizations.id" / "-> workspaces.id" notation, which the schemas
README defines as an actual foreign-key reference (mirrors ``deals``/
``leads``/``tasks``/``activities``, not the FK-less ``calendar_events_sync``
shape). RLS itself stays user-keyed, NOT workspace-keyed — org/workspace
are attribution columns only, per STORY-077.

``mail_recipients`` and ``mail_sync_state`` carry NO ``organization_id``/
``workspace_id`` columns at all (schema docs are authoritative over the
epic's general "all four tables" phrasing in the risk note): recipients
denormalize only ``owner_user_id`` for RLS, and sync state is per-account
operational state exactly like ``inoutbound_email_setup`` itself.

``mail_messages.folder`` CHECK IN ('inbox', 'sent', 'drafts', 'scheduled')
    Important is a boolean flag (``is_important``); Bin is ``deleted_at``
    — folder values never duplicate these as strings (D2/epic acceptance
    criterion).

Partial UNIQUE ``(owner_user_id, rfc_message_id) WHERE rfc_message_id IS
NOT NULL`` on ``mail_messages``
    Ingestion idempotency — the inbound sync worker (STORY-081) relies on
    this as its ON CONFLICT / dedupe target. Drafts (no ``rfc_message_id``
    yet) are excluded by the partial predicate.

``mail_messages`` uses BOTH ``deleted_at`` AND ``purged_at`` (Bin + 30-day
purge, D4 no-hard-delete); ``mail_threads`` uses ``deleted_at`` only (set
when every message in the thread is binned) — matches the SoftDelete /
plain-``deleted_at`` split already used by ``deals`` vs. ``calendar_
connections``.

``from_email`` (mail_messages) / ``email`` (mail_recipients) are CITEXT
    Case-insensitive address matching. The ``citext`` extension already
    exists (001_initial_schema) — not recreated here.

CHECK constraints (D2, ``ck_`` naming convention)
    - ``mail_messages.direction``   IN ('inbound', 'outbound')
    - ``mail_messages.folder``      IN ('inbox', 'sent', 'drafts', 'scheduled')
    - ``mail_messages.importance``  IN ('low', 'normal', 'high') — nullable
      column with a plain (non-quoted) ``server_default="normal"``; see the
      "server_default trap" note in 030/037 — a python string server_default
      renders correctly quoted (verified against ``deals.currency``), the
      trap is only hit by manually embedding quotes in the string.
    - ``mail_recipients.kind``      IN ('to', 'cc', 'bcc', 'reply_to')
    - ``mail_sync_state.protocol``  IN ('imap', 'pop3')

Downgrade
    Drop each policy, then NO FORCE, then indexes, then tables in reverse
    FK dependency order (mail_recipients -> mail_sync_state -> mail_messages
    -> mail_threads) — mirrors 037/030 exactly. No data loss on upgrade
    (new tables only).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "039_mailbox"
down_revision: str | None = "038_email_setup_pop3"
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


def _user_policy(table: str, policy_name: str, bypass: str) -> str:
    """User-private RLS policy — mirrors inoutbound_email_setup_user_access."""
    return f"""
        CREATE POLICY {policy_name} ON {table}
            FOR ALL
            USING (
                {bypass}
                OR owner_user_id = current_setting('app.user_id', true)::uuid
            )
            WITH CHECK (
                {bypass}
                OR owner_user_id = current_setting('app.user_id', true)::uuid
            )
    """


def upgrade() -> None:
    bypass = _bypass()

    # ------------------------------------------------------------------
    # mail_threads
    # ------------------------------------------------------------------
    op.create_table(
        "mail_threads",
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
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("subject_normalized", sa.Text(), nullable=False),
        sa.Column("snippet", sa.Text(), nullable=True),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unread_count", sa.Integer(), nullable=False, server_default="0"),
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
        # Soft delete only (D4) — set when every message in the thread is
        # binned; no purged_at here, purge tracking lives on mail_messages.
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index(
        "ix_mail_threads_owner_last_message",
        "mail_threads",
        ["owner_user_id", sa.text("last_message_at DESC")],
    )
    op.create_index(
        "ix_mail_threads_owner_subject_norm",
        "mail_threads",
        ["owner_user_id", "subject_normalized"],
    )
    op.create_index("ix_mail_threads_workspace", "mail_threads", ["workspace_id"])

    op.execute("ALTER TABLE mail_threads ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mail_threads FORCE ROW LEVEL SECURITY")
    op.execute(_user_policy("mail_threads", "mail_threads_user_access", bypass))

    # ------------------------------------------------------------------
    # mail_messages
    # ------------------------------------------------------------------
    op.create_table(
        "mail_messages",
        _uuid_pk(),
        sa.Column(
            "thread_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mail_threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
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
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "email_setup_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("inoutbound_email_setup.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("folder", sa.Text(), nullable=False),
        sa.Column("rfc_message_id", sa.Text(), nullable=True),
        sa.Column("in_reply_to", sa.Text(), nullable=True),
        sa.Column("references_header", sa.Text(), nullable=True),
        sa.Column("from_name", sa.Text(), nullable=True),
        sa.Column("from_email", postgresql.CITEXT(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False, server_default=""),
        sa.Column("body_html", sa.Text(), nullable=True),
        sa.Column("body_text", sa.Text(), nullable=True),
        sa.Column("snippet", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "is_important", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "has_attachments", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "attachments_truncated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        # Nullable — see "server_default trap" note above.
        sa.Column("importance", sa.Text(), nullable=True, server_default="normal"),
        sa.Column("send_error", sa.Text(), nullable=True),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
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
        # Bin (soft delete) + purge marker (D4 — never hard-deleted).
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "direction IN ('inbound', 'outbound')",
            name="ck_mail_messages_direction",
        ),
        sa.CheckConstraint(
            "folder IN ('inbox', 'sent', 'drafts', 'scheduled')",
            name="ck_mail_messages_folder",
        ),
        sa.CheckConstraint(
            "importance IN ('low', 'normal', 'high')",
            name="ck_mail_messages_importance",
        ),
    )

    # Partial UNIQUE — ingest idempotency target (STORY-081 dedupe).
    op.create_index(
        "uq_mail_messages_owner_rfc_message_id",
        "mail_messages",
        ["owner_user_id", "rfc_message_id"],
        unique=True,
        postgresql_where=sa.text("rfc_message_id IS NOT NULL"),
    )
    op.create_index(
        "ix_mail_messages_thread_created",
        "mail_messages",
        ["thread_id", "created_at"],
    )
    op.create_index(
        "ix_mail_messages_owner_folder",
        "mail_messages",
        ["owner_user_id", "folder"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "ix_mail_messages_owner_bin",
        "mail_messages",
        ["owner_user_id"],
        postgresql_where=sa.text("deleted_at IS NOT NULL AND purged_at IS NULL"),
    )
    op.create_index(
        "ix_mail_messages_scheduled_sweep",
        "mail_messages",
        ["scheduled_at"],
        postgresql_where=sa.text("folder = 'scheduled' AND deleted_at IS NULL"),
    )

    op.execute("ALTER TABLE mail_messages ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mail_messages FORCE ROW LEVEL SECURITY")
    op.execute(_user_policy("mail_messages", "mail_messages_user_access", bypass))

    # ------------------------------------------------------------------
    # mail_recipients — NO organization_id/workspace_id (schema doc:
    # denormalizes only owner_user_id for RLS).
    # ------------------------------------------------------------------
    op.create_table(
        "mail_recipients",
        _uuid_pk(),
        sa.Column(
            "message_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mail_messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "kind IN ('to', 'cc', 'bcc', 'reply_to')",
            name="ck_mail_recipients_kind",
        ),
    )

    op.create_index(
        "ix_mail_recipients_message_kind_position",
        "mail_recipients",
        ["message_id", "kind", "position"],
    )
    op.create_index(
        "ix_mail_recipients_owner_email",
        "mail_recipients",
        ["owner_user_id", "email"],
    )

    op.execute("ALTER TABLE mail_recipients ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mail_recipients FORCE ROW LEVEL SECURITY")
    op.execute(_user_policy("mail_recipients", "mail_recipients_user_access", bypass))

    # ------------------------------------------------------------------
    # mail_sync_state — NO organization_id/workspace_id (operational state
    # tied to a user-global email account, like inoutbound_email_setup).
    # ------------------------------------------------------------------
    op.create_table(
        "mail_sync_state",
        _uuid_pk(),
        sa.Column(
            "email_setup_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("inoutbound_email_setup.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("protocol", sa.Text(), nullable=False),
        sa.Column("imap_uidvalidity", sa.BigInteger(), nullable=True),
        sa.Column("imap_last_uid", sa.BigInteger(), nullable=True),
        sa.Column("pop3_seen_uidls", postgresql.JSONB(), nullable=True),
        sa.Column("last_sync_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_error", sa.Text(), nullable=True),
        sa.Column(
            "consecutive_failures", sa.Integer(), nullable=False, server_default="0"
        ),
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
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "protocol IN ('imap', 'pop3')",
            name="ck_mail_sync_state_protocol",
        ),
    )

    # One state row per account — ON CONFLICT target for the sync worker.
    op.create_index(
        "uq_mail_sync_state_email_setup_id",
        "mail_sync_state",
        ["email_setup_id"],
        unique=True,
    )
    op.create_index("ix_mail_sync_state_owner", "mail_sync_state", ["owner_user_id"])

    op.execute("ALTER TABLE mail_sync_state ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mail_sync_state FORCE ROW LEVEL SECURITY")
    op.execute(_user_policy("mail_sync_state", "mail_sync_state_user_access", bypass))


def downgrade() -> None:
    # --- mail_sync_state -------------------------------------------------
    op.execute("DROP POLICY IF EXISTS mail_sync_state_user_access ON mail_sync_state")
    op.execute("ALTER TABLE mail_sync_state NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_mail_sync_state_owner", table_name="mail_sync_state")
    op.drop_index("uq_mail_sync_state_email_setup_id", table_name="mail_sync_state")
    op.drop_table("mail_sync_state")

    # --- mail_recipients ---------------------------------------------------
    op.execute("DROP POLICY IF EXISTS mail_recipients_user_access ON mail_recipients")
    op.execute("ALTER TABLE mail_recipients NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_mail_recipients_owner_email", table_name="mail_recipients")
    op.drop_index(
        "ix_mail_recipients_message_kind_position", table_name="mail_recipients"
    )
    op.drop_table("mail_recipients")

    # --- mail_messages -------------------------------------------------
    op.execute("DROP POLICY IF EXISTS mail_messages_user_access ON mail_messages")
    op.execute("ALTER TABLE mail_messages NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_mail_messages_scheduled_sweep", table_name="mail_messages")
    op.drop_index("ix_mail_messages_owner_bin", table_name="mail_messages")
    op.drop_index("ix_mail_messages_owner_folder", table_name="mail_messages")
    op.drop_index("ix_mail_messages_thread_created", table_name="mail_messages")
    op.drop_index(
        "uq_mail_messages_owner_rfc_message_id", table_name="mail_messages"
    )
    op.drop_table("mail_messages")

    # --- mail_threads ----------------------------------------------------
    op.execute("DROP POLICY IF EXISTS mail_threads_user_access ON mail_threads")
    op.execute("ALTER TABLE mail_threads NO FORCE ROW LEVEL SECURITY")
    op.drop_index("ix_mail_threads_workspace", table_name="mail_threads")
    op.drop_index("ix_mail_threads_owner_subject_norm", table_name="mail_threads")
    op.drop_index("ix_mail_threads_owner_last_message", table_name="mail_threads")
    op.drop_table("mail_threads")
