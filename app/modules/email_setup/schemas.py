"""Pydantic schemas for the email-setup module.

All schemas use Pydantic v2 style (``ConfigDict``). Password columns
(``smtp_password_encrypted`` / ``imap_password_encrypted`` /
``pop3_password_encrypted``) are deliberately NEVER exposed on any response
schema here — only non-secret ``has_*_password`` booleans are ever
serialised back to the client (mirrors the calendar module's rule for its
own token columns).

SMTP, IMAP and POP3 are INDEPENDENTLY OPTIONAL (change request; POP3 added
by migration 038): every ``smtp_*`` / ``imap_*`` / ``pop3_*`` field is
optional on both the request (``EmailSetupUpsert``) and response
(``EmailSetupRead``) schemas — a user may configure any non-empty
combination of sections. "At least one section configured" is enforced in
``EmailSetupService.upsert``, not here.
"""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ALLOWED_SECURITY = {"ssl", "starttls", "none"}


class EmailSetupRead(BaseModel):
    """Public representation of an ``inoutbound_email_setup`` row.

    Never includes ``smtp_password_encrypted`` / ``imap_password_encrypted``
    / ``pop3_password_encrypted`` — those are decrypted in-memory only, on
    the service layer's send/test/fetch paths, and never serialised to a
    client response.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email_address: str
    display_name: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_username: str | None = None
    smtp_security: str | None = None
    imap_host: str | None = None
    imap_port: int | None = None
    imap_username: str | None = None
    imap_security: str | None = None
    pop3_host: str | None = None
    pop3_port: int | None = None
    pop3_username: str | None = None
    pop3_security: str | None = None
    is_enabled: bool
    # Defaulted (never sourced from the ORM row itself, which has no such
    # attribute) — the service layer always overrides these after
    # ``model_validate`` (mirrors ``AttachmentOut.url`` in
    # ``app.modules.attachment.service``).
    has_smtp_password: bool = False
    has_imap_password: bool = False
    has_pop3_password: bool = False
    last_tested_at: datetime.datetime | None = None
    last_test_status: str | None = None
    last_test_error: str | None = None
    last_synced_at: datetime.datetime | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime


class EmailSetupUpsert(BaseModel):
    """Request body for ``PUT /api/internal/email-setup``.

    SMTP, IMAP and POP3 are each INDEPENDENTLY OPTIONAL — a caller may
    supply any non-empty combination of the ``smtp_*`` / ``imap_*`` /
    ``pop3_*`` field groups. A section is considered "configured" by
    ``EmailSetupService.upsert`` when its ``*_host`` is non-blank; at least
    one section must be configured (422 otherwise). ``smtp_password`` /
    ``imap_password`` / ``pop3_password`` are additionally optional even
    within a configured section so an update can leave a previously-saved
    password untouched — see ``EmailSetupService.upsert`` for the full
    "preserve on omit, required on first-time section configuration" rule.
    """

    email_address: str
    display_name: str | None = None

    smtp_host: str | None = None
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_security: str | None = None

    imap_host: str | None = None
    imap_port: int | None = Field(default=None, ge=1, le=65535)
    imap_username: str | None = None
    imap_password: str | None = None
    imap_security: str | None = None

    pop3_host: str | None = None
    pop3_port: int | None = Field(default=None, ge=1, le=65535)
    pop3_username: str | None = None
    pop3_password: str | None = None
    pop3_security: str | None = None

    is_enabled: bool = True

    @field_validator("smtp_security", "imap_security", "pop3_security")
    @classmethod
    def _validate_security(cls, value: str | None) -> str | None:
        if value is not None and value not in _ALLOWED_SECURITY:
            raise ValueError(f"must be one of {sorted(_ALLOWED_SECURITY)}")
        return value


class EmailSetupEnabledPatch(BaseModel):
    """Request body for ``PATCH /api/internal/email-setup``."""

    is_enabled: bool


class EmailSetupTestResult(BaseModel):
    """Response for ``POST /api/internal/email-setup/test``.

    ``smtp_tested`` / ``imap_tested`` / ``pop3_tested`` report whether that
    section was configured on the request at all (SMTP/IMAP/POP3 are
    independently optional — an unconfigured section is skipped entirely:
    its ``*_tested`` is False and its ``*_ok`` is False with a ``None``
    error, since there was nothing to test). ``ok`` is True only when at
    least one section was tested and every TESTED section succeeded.
    """

    ok: bool
    smtp_tested: bool
    smtp_ok: bool
    smtp_error: str | None = None
    imap_tested: bool
    imap_ok: bool
    imap_error: str | None = None
    pop3_tested: bool
    pop3_ok: bool
    pop3_error: str | None = None
