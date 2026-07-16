"""ORM model for the per-user email-account-setup module.

``InOutBoundEmailSetup`` (``inoutbound_email_setup``) is USER-scoped-global,
mirroring ``CalendarConnection`` (``app.modules.calendar.models``) and, one
level further back, ``web_push_subscriptions`` — a user's personal
SMTP/IMAP/POP3 mailbox credentials span every workspace/organization they
belong to, so there is no ``organization_id`` / ``workspace_id`` column here.

RLS itself is NOT declared here (SQLAlchemy has no first-class RLS
construct) — it lives entirely in migration 037_email_account_setup, keyed
on ``app.user_id`` with the standard ``app.rls_bypass`` disjunct (see
``calendar_connections_user_access`` / ``web_push_subscriptions_user_access``
for the exact policy shape this mirrors).
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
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
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import UUIDPrimaryKey


class InOutBoundEmailSetup(Base, UUIDPrimaryKey):
    """A user's personal SMTP (outbound) + IMAP/POP3 (inbound) mailbox configuration.

    Columns
    -------
    id                          uuid7 PK (via UUIDPrimaryKey mixin)
    user_id                     owning user (FK users.id ON DELETE CASCADE)
    email_address               the mailbox address this setup sends/receives as
    display_name                optional "From" display name (nullable)
    smtp_host / smtp_port       outbound SMTP server (nullable — SMTP is an
                                independently optional section; see below)
    smtp_username                SMTP auth username (nullable)
    smtp_password_encrypted     Fernet ciphertext of the SMTP password — NEVER
                                decrypted outside the service layer, NEVER
                                returned on any response schema (nullable)
    smtp_security               'ssl' | 'starttls' | 'none' (nullable)
    imap_host / imap_port       inbound IMAP server (nullable — IMAP is an
                                independently optional section; see below)
    imap_username                IMAP auth username (nullable)
    imap_password_encrypted     Fernet ciphertext of the IMAP password — same
                                secrecy rules as smtp_password_encrypted
                                (nullable)
    imap_security               'ssl' | 'starttls' | 'none' (nullable)
    pop3_host / pop3_port       inbound POP3 server (nullable — POP3 is an
                                independently optional section, added by
                                migration 038; see below)
    pop3_username                POP3 auth username (nullable)
    pop3_password_encrypted     Fernet ciphertext of the POP3 password — same
                                secrecy rules as smtp_password_encrypted
                                (nullable)
    pop3_security               'ssl' | 'starttls' | 'none' (nullable)
    is_enabled                  toggles whether this setup is used for
                                send/fetch without discarding the saved
                                credentials
    last_tested_at              timestamp of the most recent test_connection call
    last_test_status            'success' | 'failure' (nullable — never tested yet)
    last_test_error             last test failure message (nullable)
    last_synced_at              last successful inbound IMAP fetch (nullable;
                                reserved for the IMAP poll worker follow-up)
    created_at / updated_at     plain timestamptz columns (NOT the Timestamped
                                mixin — see note below)
    deleted_at                  soft-delete timestamp (D4); no purged_at — this
                                is a user-global setting row, not a
                                trash-listed record

    Note on mixins: this table does NOT use the ``Timestamped`` / ``SoftDelete``
    mixins because those pull in ``purged_at`` (trash-listing semantics) which
    does not apply here — only ``deleted_at`` is needed. ``created_at`` /
    ``updated_at`` are declared explicitly instead, matching the exact
    migration 037 column set (mirrors ``CalendarConnection``).

    SMTP, IMAP and POP3 are INDEPENDENTLY OPTIONAL (change request; POP3
    added by migration 038): a user may save any non-empty combination of
    sections — every ``smtp_*`` / ``imap_*`` / ``pop3_*`` column is nullable.
    "At least one section configured" is enforced by
    ``EmailSetupService.upsert``, not a DB CHECK constraint.
    """

    __tablename__ = "inoutbound_email_setup"
    __table_args__ = (
        CheckConstraint(
            "smtp_security IN ('ssl', 'starttls', 'none')",
            name="ck_inoutbound_email_setup_smtp_security",
        ),
        CheckConstraint(
            "imap_security IN ('ssl', 'starttls', 'none')",
            name="ck_inoutbound_email_setup_imap_security",
        ),
        CheckConstraint(
            "pop3_security IN ('ssl', 'starttls', 'none')",
            name="ck_inoutbound_email_setup_pop3_security",
        ),
        CheckConstraint(
            "last_test_status IN ('success', 'failure')",
            name="ck_inoutbound_email_setup_last_test_status",
        ),
        Index("ix_inoutbound_email_setup_user_id", "user_id"),
        Index(
            "uq_inoutbound_email_setup_user_active",
            "user_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    email_address: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)

    smtp_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    smtp_username: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_security: Mapped[str | None] = mapped_column(Text, nullable=True)

    imap_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    imap_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    imap_username: Mapped[str | None] = mapped_column(Text, nullable=True)
    imap_password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    imap_security: Mapped[str | None] = mapped_column(Text, nullable=True)

    pop3_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    pop3_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pop3_username: Mapped[str | None] = mapped_column(Text, nullable=True)
    pop3_password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    pop3_security: Mapped[str | None] = mapped_column(Text, nullable=True)

    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    last_tested_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_test_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_test_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
