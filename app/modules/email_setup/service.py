"""EmailSetupService — per-user SMTP (outbound) + IMAP (inbound) mailbox setup.

Owns the CRUD surface for a user's ``inoutbound_email_setup`` row, the
SMTP/IMAP connection test, and the send/fetch primitives that a follow-up
story wires into the Mailbox composer / an IMAP poll worker.

Fernet encryption
------------------
``TokenCrypto`` is built once per service instance from
``settings.token_encryption_key`` (mirrors ``CalendarService._token_crypto``).
Passwords are ALWAYS encrypted before they reach the repository and ALWAYS
decrypted in-memory only, right before use on a blocking smtplib/imaplib
call — never logged, never returned on a response schema.

Blocking I/O
-------------
``smtplib`` / ``imaplib`` are synchronous stdlib clients (mirrors
``app/integrations/email.py``'s ``_send_via_smtp``). Every network call in
this module runs via ``asyncio.to_thread(...)`` so it never blocks the
event loop.

SMTP and IMAP are INDEPENDENTLY OPTIONAL (change request)
------------------------------------------------------------
A user may save only SMTP, only IMAP, or both — at least one section must
be configured. A section is "configured" when its ``*_host`` is non-blank
(see :func:`_normalized`). ``upsert`` enforces this per-section (including
clearing a section's columns back to ``None`` when it is omitted on a
re-save) and ``test_connection`` skips whichever section was not supplied
on the request entirely, rather than treating it as a failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.message
import imaplib
import smtplib
import uuid
from email.header import decode_header
from email.message import EmailMessage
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


def _to_read(row: InOutBoundEmailSetup) -> EmailSetupRead:
    """Map an ORM row to its public schema — NEVER includes password ciphertext."""
    out = EmailSetupRead.model_validate(row)
    out.has_smtp_password = bool(row.smtp_password_encrypted)
    out.has_imap_password = bool(row.imap_password_encrypted)
    return out


def _normalized(value: str | None) -> str | None:
    """Blank/whitespace-only strings are treated as "not provided".

    A section (SMTP or IMAP) is "configured" exactly when its ``*_host`` is
    non-blank after this normalization — see the module docstring's
    "INDEPENDENTLY OPTIONAL" note.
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

        SMTP and IMAP are each INDEPENDENTLY OPTIONAL — a section is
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
        smtp_provided = smtp_host is not None
        imap_provided = imap_host is not None

        if not smtp_provided and not imap_provided:
            raise AppError(
                "E_VALIDATION", "Configure at least SMTP or IMAP", status_code=422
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
        """Test whichever of SMTP / IMAP is configured on *payload*.

        SMTP and IMAP are each INDEPENDENTLY OPTIONAL: a section is "tested"
        exactly when its ``*_host`` is non-blank — an unconfigured section is
        skipped entirely (``*_tested=False``, ``*_ok=False``,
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
        smtp_tested = smtp_host is not None
        imap_tested = imap_host is not None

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

        ok = (
            (smtp_tested or imap_tested)
            and (not smtp_tested or smtp_ok)
            and (not imap_tested or imap_ok)
        )

        result = EmailSetupTestResult(
            ok=ok,
            smtp_tested=smtp_tested,
            smtp_ok=smtp_ok,
            smtp_error=smtp_error,
            imap_tested=imap_tested,
            imap_ok=imap_ok,
            imap_error=imap_error,
        )

        if existing is not None:
            status = "success" if result.ok else "failure"
            tested_errors = [
                e
                for tested, e in ((smtp_tested, smtp_error), (imap_tested, imap_error))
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

    # ------------------------------------------------------------------
    # Outbound send — wired into the Mailbox composer in a follow-up.
    # ------------------------------------------------------------------

    async def send_email(
        self,
        *,
        user_id: uuid.UUID,
        to: str,
        subject: str,
        html_body: str,
        text_body: str | None = None,
    ) -> None:
        """Send an email via the caller's saved, enabled, SMTP-configured setup.

        Raises ``E_VALIDATION`` (422) when there is no active/enabled setup
        or its SMTP section is not configured (SMTP/IMAP are independently
        optional). This is the outbound service; no endpoint calls it yet —
        it is wired into the Mailbox composer in a follow-up story.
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
        await asyncio.to_thread(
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
        to: str,
        subject: str,
        html_body: str,
        text_body: str | None,
    ) -> None:
        msg = EmailMessage()
        msg["From"] = f"{display_name} <{from_address}>" if display_name else from_address
        msg["To"] = to
        msg["Subject"] = subject
        if text_body:
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")
        else:
            msg.set_content(html_body, subtype="html")

        if security == "ssl":
            with smtplib.SMTP_SSL(host, port, timeout=_SEND_TIMEOUT_SECONDS) as smtp:
                smtp.login(username, password)
                smtp.send_message(msg)
        elif security == "starttls":
            with smtplib.SMTP(host, port, timeout=_SEND_TIMEOUT_SECONDS) as smtp:
                smtp.starttls()
                smtp.login(username, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=_SEND_TIMEOUT_SECONDS) as smtp:
                smtp.login(username, password)
                smtp.send_message(msg)

    # ------------------------------------------------------------------
    # Inbound fetch — wired into the IMAP poll worker / Mailbox in a follow-up.
    # ------------------------------------------------------------------

    async def fetch_recent(
        self, *, user_id: uuid.UUID, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Fetch the most recent INBOX messages via the caller's saved IMAP setup.

        Raises ``E_VALIDATION`` (422) when there is no active/enabled setup
        or its IMAP section is not configured (SMTP/IMAP are independently
        optional). This is the inbound service; no endpoint calls it yet —
        it is wired into the IMAP poll worker / Mailbox in a follow-up
        story.
        """
        row = await self._repo.get_active(user_id=user_id)
        imap_host = row.imap_host if row is not None else None
        if row is None or not row.is_enabled or not imap_host:
            raise AppError(
                "E_VALIDATION", "No active IMAP setup is configured", status_code=422
            )
        # Invariant from upsert(): a configured section always has every one
        # of its columns populated together — assert (not re-validate) so
        # mypy narrows these from `str | None` to `str` below.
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
