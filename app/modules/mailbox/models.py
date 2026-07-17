"""ORM models for the mailbox module — EPIC-28, STORY-077.

Four tables, ALL user-private RLS (mirrors ``inoutbound_email_setup`` /
``calendar_connections`` EXACTLY — see migration 039_mailbox): policy keyed
on ``owner_user_id = current_setting('app.user_id')::uuid`` with the
standard ``app.rls_bypass`` disjunct.

``mail_threads`` / ``mail_messages`` carry ``organization_id`` +
``workspace_id`` NOT NULL for quota/billing attribution (the mailbox is
user-global but storage quota is workspace-scoped — see the EPIC-28 risk
note); RLS itself stays user-keyed, not workspace-keyed.

``mail_recipients`` and ``mail_sync_state`` carry NO ``organization_id`` /
``workspace_id`` columns — schema docs are authoritative here.

Modular-monolith boundary: no ORM ``relationship()`` to another module's
model (``organizations``, ``workspaces``, ``users``,
``inoutbound_email_setup``) — plain FK columns only, resolved at the
migration level. RLS itself is NOT declared here (SQLAlchemy has no
first-class RLS construct) — it lives entirely in migration 039_mailbox.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDelete, Timestamped, UUIDPrimaryKey


class MailThread(Base, UUIDPrimaryKey, Timestamped):
    """One mailbox conversation — groups ``mail_messages``.

    Carries the denormalized fields (``snippet``, ``last_message_at``,
    ``message_count``, ``unread_count``) folder lists render from; updated
    transactionally with every ``mail_messages`` write (see
    ``MailboxRepository.insert_message``).

    Soft delete only (``deleted_at``, no ``purged_at``) — set when every
    message in the thread is binned; purge tracking lives on
    ``mail_messages``.
    """

    __tablename__ = "mail_threads"
    __table_args__ = (
        # DESC matches migration 039 / the schema doc exactly — Postgres
        # index column ordering is physical metadata, not just a hint.
        Index(
            "ix_mail_threads_owner_last_message",
            "owner_user_id",
            text("last_message_at DESC"),
        ),
        Index("ix_mail_threads_owner_subject_norm", "owner_user_id", "subject_normalized"),
        Index("ix_mail_threads_workspace", "workspace_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    subject_normalized: Mapped[str] = mapped_column(Text, nullable=False)
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_message_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unread_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class MailMessage(Base, UUIDPrimaryKey, Timestamped, SoftDelete):
    """A single email (inbound or outbound), full RFC-shaped structure.

    Uses BOTH ``deleted_at`` (Bin) AND ``purged_at`` (30-day purge, D4 no
    hard-delete) via the ``SoftDelete`` mixin — unlike ``MailThread``, which
    only ever soft-deletes (no purge tracking of its own).
    """

    __tablename__ = "mail_messages"
    __table_args__ = (
        Index(
            "uq_mail_messages_owner_rfc_message_id",
            "owner_user_id",
            "rfc_message_id",
            unique=True,
            postgresql_where=text("rfc_message_id IS NOT NULL"),
        ),
        Index("ix_mail_messages_thread_created", "thread_id", "created_at"),
        Index(
            "ix_mail_messages_owner_folder",
            "owner_user_id",
            "folder",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_mail_messages_owner_bin",
            "owner_user_id",
            postgresql_where=text("deleted_at IS NOT NULL AND purged_at IS NULL"),
        ),
        Index(
            "ix_mail_messages_scheduled_sweep",
            "scheduled_at",
            postgresql_where=text("folder = 'scheduled' AND deleted_at IS NULL"),
        ),
        CheckConstraint(
            "direction IN ('inbound', 'outbound')",
            name="ck_mail_messages_direction",
        ),
        CheckConstraint(
            "folder IN ('inbox', 'sent', 'drafts', 'scheduled')",
            name="ck_mail_messages_folder",
        ),
        CheckConstraint(
            "importance IN ('low', 'normal', 'high')",
            name="ck_mail_messages_importance",
        ),
    )

    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mail_threads.id", ondelete="CASCADE"),
        nullable=False,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    email_setup_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inoutbound_email_setup.id", ondelete="SET NULL"),
        nullable=True,
    )
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    folder: Mapped[str] = mapped_column(Text, nullable=False)
    rfc_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    references_header: Mapped[str | None] = mapped_column(Text, nullable=True)
    from_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    from_email: Mapped[str] = mapped_column(CITEXT, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    snippet: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_important: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    has_attachments: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    attachments_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    importance: Mapped[str | None] = mapped_column(Text, nullable=True, default="normal")
    send_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    scheduled_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    received_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class MailRecipient(Base, UUIDPrimaryKey):
    """A ``to``/``cc``/``bcc``/``reply_to`` row for a ``mail_messages`` row.

    No ``organization_id``/``workspace_id`` (schema doc). No soft delete —
    rows live and die with their message (CASCADE); message-level
    ``deleted_at``/``purged_at`` governs visibility. Only ``created_at``
    (no ``updated_at``) — declared explicitly rather than via the
    ``Timestamped`` mixin, which requires both.
    """

    __tablename__ = "mail_recipients"
    __table_args__ = (
        Index("ix_mail_recipients_message_kind_position", "message_id", "kind", "position"),
        Index("ix_mail_recipients_owner_email", "owner_user_id", "email"),
        CheckConstraint(
            "kind IN ('to', 'cc', 'bcc', 'reply_to')",
            name="ck_mail_recipients_kind",
        ),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mail_messages.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str] = mapped_column(CITEXT, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class MailSyncState(Base, UUIDPrimaryKey, Timestamped):
    """Per-account inbound-sync watermark (IMAP UID / POP3 UIDL set).

    No ``organization_id``/``workspace_id`` — operational state tied to a
    user-global email account, like ``inoutbound_email_setup`` itself. No
    soft delete; the row follows its account (CASCADE).
    """

    __tablename__ = "mail_sync_state"
    __table_args__ = (
        Index("uq_mail_sync_state_email_setup_id", "email_setup_id", unique=True),
        Index("ix_mail_sync_state_owner", "owner_user_id"),
        CheckConstraint(
            "protocol IN ('imap', 'pop3')",
            name="ck_mail_sync_state_protocol",
        ),
    )

    email_setup_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inoutbound_email_setup.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    protocol: Mapped[str] = mapped_column(Text, nullable=False)
    imap_uidvalidity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    imap_last_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pop3_seen_uidls: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    last_sync_started_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sync_completed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
