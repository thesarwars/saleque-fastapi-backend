"""EmailSetupService — per-user SMTP (outbound) + IMAP/POP3 (inbound) mailbox setup.

Owns the CRUD surface for a user's ``inoutbound_email_setup`` row, the
SMTP/IMAP/POP3 connection test, and the send/fetch primitives that a
follow-up story wires into the Mailbox composer / an inbound poll worker.

Fernet encryption
------------------
``TokenCrypto`` is built once per service instance from
``settings.token_encryption_key`` (mirrors ``CalendarService._token_crypto``).
Passwords are ALWAYS encrypted before they reach the repository and ALWAYS
decrypted in-memory only, right before use on a blocking smtplib/imaplib
call — never logged, never returned on a response schema.

Blocking I/O
-------------
``smtplib`` / ``imaplib`` / ``poplib`` are synchronous stdlib clients
(mirrors ``app/integrations/email.py``'s ``_send_via_smtp``). Every network
call in this module runs via ``asyncio.to_thread(...)`` so it never blocks
the event loop.

SMTP, IMAP and POP3 are INDEPENDENTLY OPTIONAL (change request)
------------------------------------------------------------------
A user may save any non-empty combination of sections — at least one must
be configured (POP3 was added by migration 038 as a second, independently
optional inbound protocol alongside IMAP). A section is "configured" when
its ``*_host`` is non-blank (see :func:`_normalized`). ``upsert`` enforces
this per-section (including clearing a section's columns back to ``None``
when it is omitted on a re-save) and ``test_connection`` skips whichever
section was not supplied on the request entirely, rather than treating it
as a failure. ``fetch_recent`` prefers IMAP and falls back to POP3 when
only POP3 is configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.message
import imaplib
import poplib
import smtplib
import uuid
from dataclasses import dataclass
from email.header import decode_header
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.integrations.token_crypto import get_token_crypto
from app.modules.email_setup.models import InOutBoundEmailSetup
from app.modules.email_setup.repository import EmailSetupRepository
from app.modules.email_setup.schemas import (
    EmailSetupRead,
    EmailSetupTestResult,
    EmailSetupUpsert,
)

_SOCKET_TIMEOUT_SECONDS = 15
_SEND_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class ImapWatermark:
    """IMAP incremental-fetch watermark — mirrors ``mail_sync_state``'s
    ``imap_uidvalidity`` / ``imap_last_uid`` columns (STORY-081, T11 persists
    it; this dataclass is just the value the worker passes in).

    ``uid_validity=None`` means "no prior watermark" (first sync): every
    message in INBOX is fetched, starting at UID 1.
    """

    uid_validity: int | None = None
    last_uid: int = 0


@dataclass(frozen=True)
class Pop3Watermark:
    """POP3 incremental-fetch watermark — mirrors ``mail_sync_state``'s
    ``pop3_seen_uidls`` column (bounded set of previously-seen UIDL ids)."""

    seen_uidls: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ImapFetchSinceResult:
    """Raw UID-based IMAP fetch result — RFC822 bytes are parsed downstream
    by ``MailboxService.ingest_inbound`` (T11), not here.

    ``uid_validity_changed`` is True when the mailbox's current UIDVALIDITY
    differs from the watermark's — the worker must treat this as a
    controlled re-scan (relying on ``(owner_user_id, rfc_message_id)``
    dedupe) rather than silently dropping messages; ``messages`` already
    covers the full mailbox in that case (fetched from UID 1).
    """

    uid_validity: int
    uid_validity_changed: bool
    messages: list[tuple[int, bytes]]  # (uid, raw_rfc822_bytes), ascending by UID


@dataclass(frozen=True)
class Pop3FetchSinceResult:
    """Raw UIDL-diffed POP3 fetch result (RETR only — DELE is never issued)."""

    messages: list[tuple[str, bytes]]  # (uidl, raw_rfc822_bytes)


def _to_read(row: InOutBoundEmailSetup) -> EmailSetupRead:
    """Map an ORM row to its public schema — NEVER includes password ciphertext."""
    out = EmailSetupRead.model_validate(row)
    out.has_smtp_password = bool(row.smtp_password_encrypted)
    out.has_imap_password = bool(row.imap_password_encrypted)
    out.has_pop3_password = bool(row.pop3_password_encrypted)
    return out


def _normalized(value: str | None) -> str | None:
    """Blank/whitespace-only strings are treated as "not provided".

    A section (SMTP, IMAP or POP3) is "configured" exactly when its
    ``*_host`` is non-blank after this normalization — see the module
    docstring's "INDEPENDENTLY OPTIONAL" note.
    """
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _decode_header_value(value: str | None) -> str:
    if not value:
        return ""
    decoded = ""
    for part, encoding in decode_header(value):
        if isinstance(part, bytes):
            decoded += part.decode(encoding or "utf-8", errors="replace")
        else:
            decoded += part
    return decoded


def _extract_snippet(message: email.message.Message, *, max_len: int = 200) -> str:
    body = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    charset = part.get_content_charset() or "utf-8"
                    body = payload.decode(charset, errors="replace")
                    break
    else:
        payload = message.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = message.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="replace")
    return " ".join(body.split())[:max_len]


class EmailSetupService:
    def __init__(self, session: AsyncSession, settings: Settings | None = None) -> None:
        self._session = session
        self._settings: Settings = settings or get_settings()
        self._repo = EmailSetupRepository(session)
        self._crypto = get_token_crypto(self._settings.token_encryption_key)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get(self, *, user_id: uuid.UUID) -> EmailSetupRead | None:
        row = await self._repo.get_active(user_id=user_id)
        if row is None:
            return None
        return _to_read(row)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def upsert(
        self, *, user_id: uuid.UUID, payload: EmailSetupUpsert
    ) -> EmailSetupRead:
        """Create or update the caller's single email setup row.

        SMTP, IMAP and POP3 are each INDEPENDENTLY OPTIONAL — a section is
        "configured" when its ``*_host`` is non-blank. At least one section
        must be configured (``E_VALIDATION`` 422 otherwise). Within a
        configured section, ``*_port`` / ``*_username`` / ``*_security`` are
        all required; the password is optional so an update can leave a
        previously-saved (already-encrypted) password untouched — but on the
        FIRST time a section is configured there is no previous password to
        fall back to, so it is required then (``E_VALIDATION`` 422).
        Omitting a previously-configured section on a re-save CLEARS it
        (every one of its columns is set back to ``None``).
        """
        existing = await self._repo.get_active(user_id=user_id)

        smtp_host = _normalized(payload.smtp_host)
        imap_host = _normalized(payload.imap_host)
        pop3_host = _normalized(payload.pop3_host)
        smtp_provided = smtp_host is not None
        imap_provided = imap_host is not None
        pop3_provided = pop3_host is not None

        if not smtp_provided and not imap_provided and not pop3_provided:
            raise AppError(
                "E_VALIDATION", "Configure at least SMTP, IMAP or POP3", status_code=422
            )

        values: dict[str, Any] = {
            "email_address": payload.email_address,
            "display_name": payload.display_name,
            "is_enabled": payload.is_enabled,
        }

        if smtp_provided:
            if payload.smtp_port is None:
                raise AppError(
                    "E_VALIDATION",
                    "smtp_port is required when configuring SMTP",
                    status_code=422,
                )
            smtp_username = _normalized(payload.smtp_username)
            if smtp_username is None:
                raise AppError(
                    "E_VALIDATION",
                    "smtp_username is required when configuring SMTP",
                    status_code=422,
                )
            if payload.smtp_security is None:
                raise AppError(
                    "E_VALIDATION",
                    "smtp_security is required when configuring SMTP",
                    status_code=422,
                )
            if payload.smtp_password is not None:
                smtp_password_encrypted: str | None = self._crypto.encrypt(
                    payload.smtp_password
                )
            elif existing is not None and existing.smtp_password_encrypted:
                smtp_password_encrypted = existing.smtp_password_encrypted
            else:
                raise AppError(
                    "E_VALIDATION",
                    "smtp_password is required when configuring SMTP for the first time",
                    status_code=422,
                )
            values.update(
                {
                    "smtp_host": smtp_host,
                    "smtp_port": payload.smtp_port,
                    "smtp_username": smtp_username,
                    "smtp_password_encrypted": smtp_password_encrypted,
                    "smtp_security": payload.smtp_security,
                }
            )
        else:
            values.update(
                {
                    "smtp_host": None,
                    "smtp_port": None,
                    "smtp_username": None,
                    "smtp_password_encrypted": None,
                    "smtp_security": None,
                }
            )

        if imap_provided:
            if payload.imap_port is None:
                raise AppError(
                    "E_VALIDATION",
                    "imap_port is required when configuring IMAP",
                    status_code=422,
                )
            imap_username = _normalized(payload.imap_username)
            if imap_username is None:
                raise AppError(
                    "E_VALIDATION",
                    "imap_username is required when configuring IMAP",
                    status_code=422,
                )
            if payload.imap_security is None:
                raise AppError(
                    "E_VALIDATION",
                    "imap_security is required when configuring IMAP",
                    status_code=422,
                )
            if payload.imap_password is not None:
                imap_password_encrypted: str | None = self._crypto.encrypt(
                    payload.imap_password
                )
            elif existing is not None and existing.imap_password_encrypted:
                imap_password_encrypted = existing.imap_password_encrypted
            else:
                raise AppError(
                    "E_VALIDATION",
                    "imap_password is required when configuring IMAP for the first time",
                    status_code=422,
                )
            values.update(
                {
                    "imap_host": imap_host,
                    "imap_port": payload.imap_port,
                    "imap_username": imap_username,
                    "imap_password_encrypted": imap_password_encrypted,
                    "imap_security": payload.imap_security,
                }
            )
        else:
            values.update(
                {
                    "imap_host": None,
                    "imap_port": None,
                    "imap_username": None,
                    "imap_password_encrypted": None,
                    "imap_security": None,
                }
            )

        if pop3_provided:
            if payload.pop3_port is None:
                raise AppError(
                    "E_VALIDATION",
                    "pop3_port is required when configuring POP3",
                    status_code=422,
                )
            pop3_username = _normalized(payload.pop3_username)
            if pop3_username is None:
                raise AppError(
                    "E_VALIDATION",
                    "pop3_username is required when configuring POP3",
                    status_code=422,
                )
            if payload.pop3_security is None:
                raise AppError(
                    "E_VALIDATION",
                    "pop3_security is required when configuring POP3",
                    status_code=422,
                )
            if payload.pop3_password is not None:
                pop3_password_encrypted: str | None = self._crypto.encrypt(
                    payload.pop3_password
                )
            elif existing is not None and existing.pop3_password_encrypted:
                pop3_password_encrypted = existing.pop3_password_encrypted
            else:
                raise AppError(
                    "E_VALIDATION",
                    "pop3_password is required when configuring POP3 for the first time",
                    status_code=422,
                )
            values.update(
                {
                    "pop3_host": pop3_host,
                    "pop3_port": payload.pop3_port,
                    "pop3_username": pop3_username,
                    "pop3_password_encrypted": pop3_password_encrypted,
                    "pop3_security": payload.pop3_security,
                }
            )
        else:
            values.update(
                {
                    "pop3_host": None,
                    "pop3_port": None,
                    "pop3_username": None,
                    "pop3_password_encrypted": None,
                    "pop3_security": None,
                }
            )

        row = await self._repo.upsert(user_id=user_id, values=values)
        return _to_read(row)

    async def set_enabled(
        self, *, user_id: uuid.UUID, is_enabled: bool
    ) -> EmailSetupRead:
        row = await self._repo.patch_enabled(user_id=user_id, is_enabled=is_enabled)
        if row is None:
            raise AppError("E_NOT_FOUND", "No email setup found", status_code=404)
        return _to_read(row)

    async def delete(self, *, user_id: uuid.UUID) -> None:
        await self._repo.soft_delete(user_id=user_id)

    # ------------------------------------------------------------------
    # Test connection
    # ------------------------------------------------------------------

    async def test_connection(
        self, *, user_id: uuid.UUID, payload: EmailSetupUpsert
    ) -> EmailSetupTestResult:
        """Test whichever of SMTP / IMAP / POP3 is configured on *payload*.

        SMTP, IMAP and POP3 are each INDEPENDENTLY OPTIONAL: a section is
        "tested" exactly when its ``*_host`` is non-blank — an unconfigured
        section is skipped entirely (``*_tested=False``, ``*_ok=False``,
        ``*_error=None``), never treated as a failure. For a TESTED section,
        credentials are resolved the same way :meth:`upsert` does — a
        password supplied on the payload wins, otherwise the previously
        saved (decrypted) password is used. Never raises on a connection
        failure; every outcome (including "no password available at all")
        is reported via the returned result's ``*_ok`` / ``*_error`` fields.
        ``ok`` is True only when at least one section was tested and every
        TESTED section succeeded. When a saved row already exists, the
        outcome is also persisted via
        :meth:`EmailSetupRepository.update_test_result` (combining only the
        TESTED sections' error strings).
        """
        existing = await self._repo.get_active(user_id=user_id)

        smtp_host = _normalized(payload.smtp_host)
        imap_host = _normalized(payload.imap_host)
        pop3_host = _normalized(payload.pop3_host)
        smtp_tested = smtp_host is not None
        imap_tested = imap_host is not None
        pop3_tested = pop3_host is not None

        smtp_ok = False
        smtp_error: str | None = None
        if smtp_host is not None:
            if payload.smtp_password is not None:
                smtp_password: str | None = payload.smtp_password
            elif existing is not None and existing.smtp_password_encrypted:
                smtp_password = self._crypto.decrypt(existing.smtp_password_encrypted)
            else:
                smtp_password = None

            if smtp_password is None:
                smtp_error = "No SMTP password provided and none is saved"
            else:
                smtp_ok, smtp_error = await asyncio.to_thread(
                    self._test_smtp,
                    host=smtp_host,
                    port=payload.smtp_port,
                    username=payload.smtp_username,
                    password=smtp_password,
                    security=payload.smtp_security,
                )

        imap_ok = False
        imap_error: str | None = None
        if imap_host is not None:
            if payload.imap_password is not None:
                imap_password: str | None = payload.imap_password
            elif existing is not None and existing.imap_password_encrypted:
                imap_password = self._crypto.decrypt(existing.imap_password_encrypted)
            else:
                imap_password = None

            if imap_password is None:
                imap_error = "No IMAP password provided and none is saved"
            else:
                imap_ok, imap_error = await asyncio.to_thread(
                    self._test_imap,
                    host=imap_host,
                    port=payload.imap_port,
                    username=payload.imap_username,
                    password=imap_password,
                    security=payload.imap_security,
                )

        pop3_ok = False
        pop3_error: str | None = None
        if pop3_host is not None:
            if payload.pop3_password is not None:
                pop3_password: str | None = payload.pop3_password
            elif existing is not None and existing.pop3_password_encrypted:
                pop3_password = self._crypto.decrypt(existing.pop3_password_encrypted)
            else:
                pop3_password = None

            if pop3_password is None:
                pop3_error = "No POP3 password provided and none is saved"
            else:
                pop3_ok, pop3_error = await asyncio.to_thread(
                    self._test_pop3,
                    host=pop3_host,
                    port=payload.pop3_port,
                    username=payload.pop3_username,
                    password=pop3_password,
                    security=payload.pop3_security,
                )

        ok = (
            (smtp_tested or imap_tested or pop3_tested)
            and (not smtp_tested or smtp_ok)
            and (not imap_tested or imap_ok)
            and (not pop3_tested or pop3_ok)
        )

        result = EmailSetupTestResult(
            ok=ok,
            smtp_tested=smtp_tested,
            smtp_ok=smtp_ok,
            smtp_error=smtp_error,
            imap_tested=imap_tested,
            imap_ok=imap_ok,
            imap_error=imap_error,
            pop3_tested=pop3_tested,
            pop3_ok=pop3_ok,
            pop3_error=pop3_error,
        )

        if existing is not None:
            status = "success" if result.ok else "failure"
            tested_errors = [
                e
                for tested, e in (
                    (smtp_tested, smtp_error),
                    (imap_tested, imap_error),
                    (pop3_tested, pop3_error),
                )
                if tested and e
            ]
            error = "; ".join(tested_errors) or None
            await self._repo.update_test_result(
                user_id=user_id, status=status, error=None if status == "success" else error
            )

        return result

    @staticmethod
    def _test_smtp(
        *,
        host: str,
        port: int | None,
        username: str | None,
        password: str,
        security: str | None,
    ) -> tuple[bool, str | None]:
        if port is None or not username or not security:
            return False, "smtp_port, smtp_username and smtp_security are required to test SMTP"
        try:
            if security == "ssl":
                with smtplib.SMTP_SSL(host, port, timeout=_SOCKET_TIMEOUT_SECONDS) as smtp:
                    smtp.login(username, password)
                    smtp.noop()
            elif security == "starttls":
                with smtplib.SMTP(host, port, timeout=_SOCKET_TIMEOUT_SECONDS) as smtp:
                    smtp.starttls()
                    smtp.login(username, password)
                    smtp.noop()
            else:
                with smtplib.SMTP(host, port, timeout=_SOCKET_TIMEOUT_SECONDS) as smtp:
                    smtp.login(username, password)
                    smtp.noop()
            return True, None
        except Exception as exc:  # noqa: BLE001 — surfaced as a test-result string, never raised
            return False, str(exc)

    @staticmethod
    def _test_imap(
        *,
        host: str,
        port: int | None,
        username: str | None,
        password: str,
        security: str | None,
    ) -> tuple[bool, str | None]:
        if port is None or not username or not security:
            return False, "imap_port, imap_username and imap_security are required to test IMAP"
        try:
            conn = EmailSetupService._open_imap(host=host, port=port, security=security)
            try:
                conn.login(username, password)
                conn.select("INBOX")
            finally:
                with contextlib.suppress(Exception):
                    conn.logout()
            return True, None
        except Exception as exc:  # noqa: BLE001 — surfaced as a test-result string, never raised
            return False, str(exc)

    @staticmethod
    def _open_imap(*, host: str, port: int, security: str) -> imaplib.IMAP4:
        if security == "ssl":
            return imaplib.IMAP4_SSL(host, port, timeout=_SOCKET_TIMEOUT_SECONDS)
        conn = imaplib.IMAP4(host, port, timeout=_SOCKET_TIMEOUT_SECONDS)
        if security == "starttls":
            conn.starttls()
        return conn

    @staticmethod
    def _test_pop3(
        *,
        host: str,
        port: int | None,
        username: str | None,
        password: str,
        security: str | None,
    ) -> tuple[bool, str | None]:
        if port is None or not username or not security:
            return False, "pop3_port, pop3_username and pop3_security are required to test POP3"
        try:
            conn = EmailSetupService._open_pop3(host=host, port=port, security=security)
            try:
                conn.user(username)
                conn.pass_(password)
                conn.stat()
            finally:
                with contextlib.suppress(Exception):
                    conn.quit()
            return True, None
        except Exception as exc:  # noqa: BLE001 — surfaced as a test-result string, never raised
            return False, str(exc)

    @staticmethod
    def _open_pop3(*, host: str, port: int, security: str) -> poplib.POP3:
        if security == "ssl":
            return poplib.POP3_SSL(host, port, timeout=_SOCKET_TIMEOUT_SECONDS)
        conn = poplib.POP3(host, port, timeout=_SOCKET_TIMEOUT_SECONDS)
        if security == "starttls":
            conn.stls()
        return conn

    # ------------------------------------------------------------------
    # Outbound send — wired into the Mailbox composer in a follow-up.
    # ------------------------------------------------------------------

    async def send_email(
        self,
        *,
        user_id: uuid.UUID,
        to: list[str],
        subject: str,
        html_body: str,
        text_body: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        in_reply_to: str | None = None,
        references: list[str] | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
    ) -> str:
        """Send an email via the caller's saved, enabled, SMTP-configured setup.

        Returns the generated RFC 5322 ``Message-ID``. Raises
        ``E_VALIDATION`` (422) when there is no active/enabled setup or its
        SMTP section is not configured (SMTP/IMAP/POP3 are independently
        optional). ``bcc`` recipients are included in the SMTP envelope but
        never serialized into the sent message's headers. ``attachments`` is
        a list of ``(filename, mime_type, content_bytes)`` tuples. This is
        the outbound service; no endpoint calls it yet — it is wired into
        the Mailbox composer in a follow-up story.
        """
        row = await self._repo.get_active(user_id=user_id)
        smtp_host = row.smtp_host if row is not None else None
        if row is None or not row.is_enabled or not smtp_host:
            raise AppError(
                "E_VALIDATION", "No active SMTP setup is configured", status_code=422
            )
        # Invariant from upsert(): a configured section always has every one
        # of its columns populated together — assert (not re-validate) so
        # mypy narrows these from `str | None` to `str` below.
        assert row.smtp_port is not None
        assert row.smtp_username is not None
        assert row.smtp_security is not None
        assert row.smtp_password_encrypted is not None

        password = self._crypto.decrypt(row.smtp_password_encrypted)
        return await asyncio.to_thread(
            self._send_smtp,
            host=smtp_host,
            port=row.smtp_port,
            username=row.smtp_username,
            password=password,
            security=row.smtp_security,
            from_address=row.email_address,
            display_name=row.display_name,
            to=to,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            cc=cc,
            bcc=bcc,
            in_reply_to=in_reply_to,
            references=references,
            attachments=attachments,
        )

    @staticmethod
    def _send_smtp(
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        security: str,
        from_address: str,
        display_name: str | None,
        to: list[str],
        subject: str,
        html_body: str,
        text_body: str | None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        in_reply_to: str | None = None,
        references: list[str] | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
    ) -> str:
        msg = EmailMessage()
        msg["From"] = f"{display_name} <{from_address}>" if display_name else from_address
        msg["To"] = ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        domain = from_address.rsplit("@", 1)[-1] if "@" in from_address else "localhost"
        message_id = make_msgid(domain=domain)
        msg["Message-ID"] = message_id
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = " ".join(references)

        if text_body:
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")
        else:
            msg.set_content(html_body, subtype="html")

        for filename, mime_type, content in attachments or []:
            maintype, _, subtype = mime_type.partition("/")
            if not subtype:
                maintype, subtype = "application", "octet-stream"
            msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)

        # BCC recipients ride the SMTP envelope only — never a message header.
        envelope_recipients = [*to, *(cc or []), *(bcc or [])]

        if security == "ssl":
            with smtplib.SMTP_SSL(host, port, timeout=_SEND_TIMEOUT_SECONDS) as smtp:
                smtp.login(username, password)
                smtp.send_message(msg, to_addrs=envelope_recipients)
        elif security == "starttls":
            with smtplib.SMTP(host, port, timeout=_SEND_TIMEOUT_SECONDS) as smtp:
                smtp.starttls()
                smtp.login(username, password)
                smtp.send_message(msg, to_addrs=envelope_recipients)
        else:
            with smtplib.SMTP(host, port, timeout=_SEND_TIMEOUT_SECONDS) as smtp:
                smtp.login(username, password)
                smtp.send_message(msg, to_addrs=envelope_recipients)

        return message_id

    # ------------------------------------------------------------------
    # Inbound fetch — wired into the inbound poll worker / Mailbox in a follow-up.
    # ------------------------------------------------------------------

    async def fetch_recent(
        self, *, user_id: uuid.UUID, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Fetch the most recent inbox messages via the caller's saved inbound setup.

        IMAP is preferred when both inbound sections are configured; POP3 is
        the fallback (IMAP is non-destructive and folder-aware, POP3 is
        neither). Raises ``E_VALIDATION`` (422) when there is no
        active/enabled setup or neither inbound section is configured
        (SMTP/IMAP/POP3 are independently optional). This is the inbound
        service; no endpoint calls it yet — it is wired into the inbound
        poll worker / Mailbox in a follow-up story.
        """
        row = await self._repo.get_active(user_id=user_id)
        imap_host = row.imap_host if row is not None else None
        pop3_host = row.pop3_host if row is not None else None
        if row is None or not row.is_enabled or not (imap_host or pop3_host):
            raise AppError(
                "E_VALIDATION",
                "No active IMAP or POP3 setup is configured",
                status_code=422,
            )
        # Invariant from upsert(): a configured section always has every one
        # of its columns populated together — assert (not re-validate) so
        # mypy narrows these from `str | None` to `str` below.
        if imap_host:
            assert row.imap_port is not None
            assert row.imap_username is not None
            assert row.imap_security is not None
            assert row.imap_password_encrypted is not None

            password = self._crypto.decrypt(row.imap_password_encrypted)
            return await asyncio.to_thread(
                self._fetch_imap,
                host=imap_host,
                port=row.imap_port,
                username=row.imap_username,
                password=password,
                security=row.imap_security,
                limit=limit,
            )

        assert pop3_host is not None
        assert row.pop3_port is not None
        assert row.pop3_username is not None
        assert row.pop3_security is not None
        assert row.pop3_password_encrypted is not None

        password = self._crypto.decrypt(row.pop3_password_encrypted)
        return await asyncio.to_thread(
            self._fetch_pop3,
            host=pop3_host,
            port=row.pop3_port,
            username=row.pop3_username,
            password=password,
            security=row.pop3_security,
            limit=limit,
        )

    async def fetch_since(
        self, *, user_id: uuid.UUID, watermark: ImapWatermark | Pop3Watermark
    ) -> ImapFetchSinceResult | Pop3FetchSinceResult:
        """Fetch messages newer than *watermark*, as raw RFC822 bytes + their
        protocol ids (not display dicts) — the primitive the inbound poll
        worker (STORY-081, T11) builds on; ``fetch_recent`` is unaffected and
        keeps returning display dicts for the Mailbox composer preview.

        IMAP is preferred when both inbound sections are configured (mirrors
        ``fetch_recent``), in which case *watermark* must be an
        :class:`ImapWatermark` (and a :class:`Pop3Watermark` when only POP3
        is configured) — a mismatched watermark type raises
        ``E_VALIDATION`` (422), same as no active/enabled setup or neither
        inbound section being configured.
        """
        row = await self._repo.get_active(user_id=user_id)
        imap_host = row.imap_host if row is not None else None
        pop3_host = row.pop3_host if row is not None else None
        if row is None or not row.is_enabled or not (imap_host or pop3_host):
            raise AppError(
                "E_VALIDATION",
                "No active IMAP or POP3 setup is configured",
                status_code=422,
            )

        if imap_host:
            if not isinstance(watermark, ImapWatermark):
                raise AppError(
                    "E_VALIDATION",
                    "An ImapWatermark is required for an IMAP-configured setup",
                    status_code=422,
                )
            # Invariant from upsert(): a configured section always has every
            # one of its columns populated together — assert (not
            # re-validate) so mypy narrows these from `str | None` to `str`.
            assert row.imap_port is not None
            assert row.imap_username is not None
            assert row.imap_security is not None
            assert row.imap_password_encrypted is not None

            password = self._crypto.decrypt(row.imap_password_encrypted)
            return await asyncio.to_thread(
                self._fetch_imap_since,
                host=imap_host,
                port=row.imap_port,
                username=row.imap_username,
                password=password,
                security=row.imap_security,
                watermark=watermark,
            )

        assert pop3_host is not None
        if not isinstance(watermark, Pop3Watermark):
            raise AppError(
                "E_VALIDATION",
                "A Pop3Watermark is required for a POP3-only setup",
                status_code=422,
            )
        assert row.pop3_port is not None
        assert row.pop3_username is not None
        assert row.pop3_security is not None
        assert row.pop3_password_encrypted is not None

        password = self._crypto.decrypt(row.pop3_password_encrypted)
        return await asyncio.to_thread(
            self._fetch_pop3_since,
            host=pop3_host,
            port=row.pop3_port,
            username=row.pop3_username,
            password=password,
            security=row.pop3_security,
            watermark=watermark,
        )

    @staticmethod
    def _fetch_imap(
        *, host: str, port: int, username: str, password: str, security: str, limit: int
    ) -> list[dict[str, Any]]:
        conn = EmailSetupService._open_imap(host=host, port=port, security=security)
        messages: list[dict[str, Any]] = []
        try:
            conn.login(username, password)
            conn.select("INBOX")
            status, data = conn.search(None, "ALL")
            if status != "OK" or not data or not data[0]:
                return messages

            message_nums = data[0].split()
            recent_nums = message_nums[-limit:] if limit > 0 else []
            for num in reversed(recent_nums):
                fetch_status, msg_data = conn.fetch(num, "(RFC822)")
                if fetch_status != "OK" or not msg_data or not msg_data[0]:
                    continue
                item = msg_data[0]
                if not isinstance(item, tuple):
                    continue  # defensive — imaplib's stub allows a bare bytes/int entry too
                raw = item[1]
                parsed = email.message_from_bytes(raw)
                messages.append(
                    {
                        "from": _decode_header_value(parsed.get("From")),
                        "subject": _decode_header_value(parsed.get("Subject")),
                        "date": parsed.get("Date"),
                        "snippet": _extract_snippet(parsed),
                    }
                )
        finally:
            with contextlib.suppress(Exception):
                conn.logout()
        return messages

    @staticmethod
    def _fetch_pop3(
        *, host: str, port: int, username: str, password: str, security: str, limit: int
    ) -> list[dict[str, Any]]:
        """Fetch the most recent messages via POP3 (newest first, mirrors _fetch_imap).

        POP3 message numbers run 1..count with count = newest. RETR only —
        DELE is never issued, so messages are left on the server (POP3's
        destructive delete-on-download mode is deliberately not used).
        """
        conn = EmailSetupService._open_pop3(host=host, port=port, security=security)
        messages: list[dict[str, Any]] = []
        try:
            conn.user(username)
            conn.pass_(password)
            count, _octets = conn.stat()
            if count <= 0 or limit <= 0:
                return messages

            first = max(1, count - limit + 1)
            for num in range(count, first - 1, -1):
                _resp, lines, _size = conn.retr(num)
                parsed = email.message_from_bytes(b"\r\n".join(lines))
                messages.append(
                    {
                        "from": _decode_header_value(parsed.get("From")),
                        "subject": _decode_header_value(parsed.get("Subject")),
                        "date": parsed.get("Date"),
                        "snippet": _extract_snippet(parsed),
                    }
                )
        finally:
            with contextlib.suppress(Exception):
                conn.quit()
        return messages

    @staticmethod
    def _read_uidvalidity(conn: imaplib.IMAP4) -> int:
        """Read INBOX's UIDVALIDITY from the untagged responses ``select()``
        flushed into ``conn`` — imaplib does not return it directly (see
        ``IMAP4.select``'s docstring: obtain non-mandated-return responses
        via ``response()``)."""
        _typ, data = conn.response("UIDVALIDITY")
        if not data or data[0] is None:
            return 0
        return int(data[0])

    @staticmethod
    def _fetch_imap_since(
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        security: str,
        watermark: ImapWatermark,
    ) -> ImapFetchSinceResult:
        """UID-based incremental fetch (UID SEARCH / UID FETCH — never
        sequence numbers, which shift as the mailbox changes).

        A UIDVALIDITY change relative to *watermark* is surfaced via
        ``uid_validity_changed`` rather than acted on here — every message
        is re-fetched (search starts at UID 1) so the worker can rely on its
        own ``(owner_user_id, rfc_message_id)`` dedupe instead of this
        primitive silently dropping anything.
        """
        conn = EmailSetupService._open_imap(host=host, port=port, security=security)
        try:
            conn.login(username, password)
            conn.select("INBOX")
            uid_validity = EmailSetupService._read_uidvalidity(conn)
            uid_validity_changed = (
                watermark.uid_validity is not None and watermark.uid_validity != uid_validity
            )
            start = (
                1
                if (watermark.uid_validity is None or uid_validity_changed)
                else (watermark.last_uid + 1)
            )

            search_status, search_data = conn.uid("search", None, f"UID {start}:*")
            if search_status != "OK" or not search_data or not search_data[0]:
                return ImapFetchSinceResult(
                    uid_validity=uid_validity,
                    uid_validity_changed=uid_validity_changed,
                    messages=[],
                )

            # "UID start:*" quirk: some servers fall back to returning the
            # single highest existing UID when nothing matches the range —
            # filter client-side so only genuinely-new UIDs are ever kept.
            candidate_uids = sorted({int(raw_uid) for raw_uid in search_data[0].split()})
            new_uids = [uid for uid in candidate_uids if uid >= start]

            messages: list[tuple[int, bytes]] = []
            for uid in new_uids:
                fetch_status, msg_data = conn.uid("fetch", str(uid), "(RFC822)")
                if fetch_status != "OK" or not msg_data or not msg_data[0]:
                    continue
                item = msg_data[0]
                if not isinstance(item, tuple):
                    continue  # defensive — imaplib's stub allows a bare bytes/int entry too
                messages.append((uid, item[1]))

            return ImapFetchSinceResult(
                uid_validity=uid_validity,
                uid_validity_changed=uid_validity_changed,
                messages=messages,
            )
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    @staticmethod
    def _fetch_pop3_since(
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        security: str,
        watermark: Pop3Watermark,
    ) -> Pop3FetchSinceResult:
        """UIDL set-diff incremental fetch. RETR only — DELE is never
        issued, so messages are left on the server (mirrors ``_fetch_pop3``).
        """
        conn = EmailSetupService._open_pop3(host=host, port=port, security=security)
        try:
            conn.user(username)
            conn.pass_(password)
            _resp, listing, _octets = conn.uidl()

            uidl_by_num: dict[str, int] = {}
            for line in listing:
                text = line.decode() if isinstance(line, bytes) else line
                num_str, _sep, uidl = text.partition(" ")
                uidl_by_num[uidl] = int(num_str)

            new_uidls = sorted(
                (uidl for uidl in uidl_by_num if uidl not in watermark.seen_uidls),
                key=lambda uidl: uidl_by_num[uidl],
            )

            messages: list[tuple[str, bytes]] = []
            for uidl in new_uidls:
                _resp, lines, _size = conn.retr(uidl_by_num[uidl])
                messages.append((uidl, b"\r\n".join(lines)))
            return Pop3FetchSinceResult(messages=messages)
        finally:
            with contextlib.suppress(Exception):
                conn.quit()
