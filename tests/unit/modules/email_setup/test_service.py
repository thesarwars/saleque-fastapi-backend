"""Unit tests for EmailSetupService.

All DB/network calls are mocked — no real DB, no real SMTP/IMAP server
(mirrors ``tests/unit/modules/calendar/test_service_oauth.py``).
``EmailSetupRepository`` methods are monkeypatched directly on the service
instance's ``_repo`` attribute. All ids use ``uuid.uuid7()`` per project
convention.

SMTP, IMAP and POP3 are INDEPENDENTLY OPTIONAL (change request; POP3 added
by migration 038): a user may save any non-empty combination of sections —
at least one must be configured. A section is "configured" when its
``*_host`` is non-blank.

Test inventory
---------------
Upsert
 1. Providing NEITHER SMTP nor IMAP -> 422 E_VALIDATION.
 2. SMTP-only create succeeds: imap_* columns are all set to None and the
    returned schema reports has_imap_password=False.
 3. IMAP-only create succeeds symmetrically (smtp_* all None).
 4. Both sections create happy path: both passwords Fernet-encrypted at rest
    (ciphertext differs from plaintext, decrypts back via TokenCrypto).
 5. Configuring SMTP (host given) with no password and no existing saved
    password -> 422 E_VALIDATION ("...for the first time").
 6. Configuring SMTP with a host but missing smtp_port/username/security ->
    422 E_VALIDATION.
 7. Update: password omitted on both fields -> existing encrypted
    ciphertext is preserved untouched (never re-encrypted, never nulled).
 8. Update: a NEW password supplied is freshly encrypted (differs from the
    previously-saved ciphertext).
 9. Re-save that CLEARS a previously-configured section (its host sent
    blank) nulls every one of that section's columns on the existing row.
 9b. POP3-only create succeeds (smtp_*/imap_* all None, password encrypted);
    POP3 without a password on first configure -> 422; a previously-saved
    POP3 section omitted on re-save is cleared (mirrors #2/#5/#9 for the
    third section).

Get
10. No active row -> returns None.
11. Never leaks ``smtp_password_encrypted`` / ``imap_password_encrypted`` on
    the returned schema; reports has_smtp_password / has_imap_password.

set_enabled / delete
12. Toggles is_enabled via the repository.
13. 404 when no row exists to toggle.
14. delete() delegates to repository.soft_delete with the caller's user_id.

test_connection (smtplib/imaplib fully mocked — no real network)
15. Happy path (both sections configured + ok) persists status='success'
    onto an existing saved row.
16. Both legs failing persists status='failure' with a combined error
    message.
17. No password anywhere (no payload password, no saved row) -> ok=False for
    both legs, with an explanatory error string, and no repo write attempted
    (no existing row to update).
18. 'ssl' security uses SMTP_SSL / IMAP4_SSL; 'starttls' calls starttls()
    before login on both legs.
19. SMTP-only payload (IMAP host blank) -> imap_tested=False, imap_ok=False,
    imap_error=None, and ok mirrors smtp_ok alone; only the SMTP leg is
    exercised (imaplib is never called).
20. POP3-only payload -> only the POP3 leg is exercised ('ssl' uses
    POP3_SSL; smtplib/imaplib never called) and ok mirrors pop3_ok alone.

fetch_recent
21. Falls back to POP3 (newest-first via poplib) when only POP3 is
    configured; still 422 when NO inbound section is configured.

fetch_since (STORY-081 T9 — raw RFC822 + UID/UIDL primitives, not display
dicts; fetch_recent above is untouched)
21b. IMAP: only UIDs greater than the watermark's last_uid are fetched (UID
    SEARCH/UID FETCH, not sequence numbers); the mailbox's current
    UIDVALIDITY is always surfaced on the result.
21c. IMAP: a UIDVALIDITY change relative to the watermark is signalled via
    uid_validity_changed=True and re-fetches from UID 1 (never silently
    dropped).
21d. POP3: UIDL set-diff returns only messages whose uidl is NOT already in
    the watermark's seen_uidls; DELE is never called on the mock.
21e. A watermark of the wrong type for the configured protocol -> 422.

send_email (smtplib fully mocked — no real network)
22. cc is on the message headers, bcc is NOT, and the SMTP envelope
    (to_addrs) includes to+cc+bcc; a Message-ID is generated and returned,
    matching the header on the sent message.
23. in_reply_to/references are set as In-Reply-To/References headers when
    provided.
24. attachments produce a multipart message with an attachment part
    carrying the given filename/mime type/bytes.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.integrations.token_crypto import TokenCrypto
from app.modules.email_setup.schemas import EmailSetupUpsert
from app.modules.email_setup.service import (
    EmailSetupService,
    ImapWatermark,
    Pop3Watermark,
)
from cryptography.fernet import Fernet

pytestmark = pytest.mark.asyncio

_SERVICE_MODULE = "app.modules.email_setup.service"


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def settings(fernet_key: str) -> Settings:
    # NOTE: Settings (pydantic-settings) only honours the env ALIAS as a
    # constructor kwarg — mirrors tests/unit/modules/calendar/test_service_oauth.py.
    return Settings(TOKEN_ENCRYPTION_KEY=fernet_key)


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


def _make_service(session: AsyncMock, settings: Settings) -> EmailSetupService:
    return EmailSetupService(session, settings=settings)


def _row(**overrides) -> SimpleNamespace:
    now = datetime.datetime.now(datetime.UTC)
    defaults = dict(
        id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        email_address="user@example.com",
        display_name="User",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="user@example.com",
        smtp_password_encrypted="enc-smtp",
        smtp_security="starttls",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="user@example.com",
        imap_password_encrypted="enc-imap",
        imap_security="ssl",
        # POP3 is unconfigured by default — the pre-038 "both sections" shape.
        pop3_host=None,
        pop3_port=None,
        pop3_username=None,
        pop3_password_encrypted=None,
        pop3_security=None,
        is_enabled=True,
        last_tested_at=None,
        last_test_status=None,
        last_test_error=None,
        last_synced_at=None,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _upsert_payload(**overrides) -> EmailSetupUpsert:
    defaults = dict(
        email_address="user@example.com",
        display_name="User",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="user@example.com",
        smtp_password="SMTP-PLAINTEXT",
        smtp_security="starttls",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="user@example.com",
        imap_password="IMAP-PLAINTEXT",
        imap_security="ssl",
        is_enabled=True,
    )
    defaults.update(overrides)
    return EmailSetupUpsert(**defaults)


def _smtp_only_payload(**overrides) -> EmailSetupUpsert:
    defaults = dict(
        imap_host=None,
        imap_port=None,
        imap_username=None,
        imap_password=None,
        imap_security=None,
    )
    defaults.update(overrides)
    return _upsert_payload(**defaults)


def _imap_only_payload(**overrides) -> EmailSetupUpsert:
    defaults = dict(
        smtp_host=None,
        smtp_port=None,
        smtp_username=None,
        smtp_password=None,
        smtp_security=None,
    )
    defaults.update(overrides)
    return _upsert_payload(**defaults)


def _pop3_only_payload(**overrides) -> EmailSetupUpsert:
    defaults = dict(
        smtp_host=None,
        smtp_port=None,
        smtp_username=None,
        smtp_password=None,
        smtp_security=None,
        imap_host=None,
        imap_port=None,
        imap_username=None,
        imap_password=None,
        imap_security=None,
        pop3_host="pop.example.com",
        pop3_port=995,
        pop3_username="user@example.com",
        pop3_password="POP3-PLAINTEXT",
        pop3_security="ssl",
    )
    defaults.update(overrides)
    return _upsert_payload(**defaults)


# ===========================================================================
# upsert
# ===========================================================================


class TestUpsert:
    async def test_neither_section_raises_422(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        payload = _upsert_payload(
            smtp_host=None,
            smtp_port=None,
            smtp_username=None,
            smtp_password=None,
            smtp_security=None,
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password=None,
            imap_security=None,
        )
        with pytest.raises(AppError) as exc_info:
            await svc.upsert(user_id=uuid.uuid7(), payload=payload)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_VALIDATION"

    async def test_blank_host_string_counts_as_not_provided(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """A whitespace-only host is normalized to "not provided", same as None."""
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        payload = _upsert_payload(
            smtp_host="   ",
            smtp_port=None,
            smtp_username=None,
            smtp_password=None,
            smtp_security=None,
            imap_host="  ",
            imap_port=None,
            imap_username=None,
            imap_password=None,
            imap_security=None,
        )
        with pytest.raises(AppError) as exc_info:
            await svc.upsert(user_id=uuid.uuid7(), payload=payload)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_VALIDATION"

    async def test_smtp_only_create_leaves_imap_columns_null(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)
        created_row = _row(
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password_encrypted=None,
            imap_security=None,
        )
        svc._repo.upsert = AsyncMock(return_value=created_row)

        result = await svc.upsert(user_id=created_row.user_id, payload=_smtp_only_payload())

        svc._repo.upsert.assert_awaited_once()
        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]

        assert values["smtp_host"] == "smtp.example.com"
        assert values["imap_host"] is None
        assert values["imap_port"] is None
        assert values["imap_username"] is None
        assert values["imap_password_encrypted"] is None
        assert values["imap_security"] is None

        assert result.has_smtp_password is True
        assert result.has_imap_password is False

    async def test_imap_only_create_leaves_smtp_columns_null(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)
        created_row = _row(
            smtp_host=None,
            smtp_port=None,
            smtp_username=None,
            smtp_password_encrypted=None,
            smtp_security=None,
        )
        svc._repo.upsert = AsyncMock(return_value=created_row)

        result = await svc.upsert(user_id=created_row.user_id, payload=_imap_only_payload())

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]

        assert values["imap_host"] == "imap.example.com"
        assert values["smtp_host"] is None
        assert values["smtp_port"] is None
        assert values["smtp_username"] is None
        assert values["smtp_password_encrypted"] is None
        assert values["smtp_security"] is None

        assert result.has_imap_password is True
        assert result.has_smtp_password is False

    async def test_both_sections_create_happy_path_encrypts_both_passwords(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)
        created_row = _row()
        svc._repo.upsert = AsyncMock(return_value=created_row)

        result = await svc.upsert(user_id=created_row.user_id, payload=_upsert_payload())

        svc._repo.upsert.assert_awaited_once()
        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]

        crypto = TokenCrypto(settings.token_encryption_key)
        assert values["smtp_password_encrypted"] != "SMTP-PLAINTEXT"
        assert values["imap_password_encrypted"] != "IMAP-PLAINTEXT"
        assert crypto.decrypt(values["smtp_password_encrypted"]) == "SMTP-PLAINTEXT"
        assert crypto.decrypt(values["imap_password_encrypted"]) == "IMAP-PLAINTEXT"

        # Never leaks either password on the returned schema.
        assert result.has_smtp_password is True
        assert result.has_imap_password is True
        assert "smtp_password" not in result.model_dump()
        assert "imap_password" not in result.model_dump()

    async def test_smtp_configured_without_password_and_none_saved_raises_422(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        payload = _smtp_only_payload(smtp_password=None)
        with pytest.raises(AppError) as exc_info:
            await svc.upsert(user_id=uuid.uuid7(), payload=payload)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_VALIDATION"
        assert "first time" in exc_info.value.message

    async def test_smtp_configured_missing_required_field_raises_422(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        payload = _smtp_only_payload(smtp_security=None)
        with pytest.raises(AppError) as exc_info:
            await svc.upsert(user_id=uuid.uuid7(), payload=payload)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_VALIDATION"

    async def test_update_preserves_existing_password_when_omitted(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        existing = _row(
            smtp_password_encrypted="OLD-ENCRYPTED-SMTP",
            imap_password_encrypted="OLD-ENCRYPTED-IMAP",
        )
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.upsert = AsyncMock(return_value=existing)

        payload = _upsert_payload(smtp_password=None, imap_password=None)
        await svc.upsert(user_id=existing.user_id, payload=payload)

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]
        assert values["smtp_password_encrypted"] == "OLD-ENCRYPTED-SMTP"
        assert values["imap_password_encrypted"] == "OLD-ENCRYPTED-IMAP"

    async def test_update_with_new_password_re_encrypts(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        existing = _row(smtp_password_encrypted="OLD-ENCRYPTED-SMTP")
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.upsert = AsyncMock(return_value=existing)

        payload = _upsert_payload(smtp_password="NEW-SMTP-PASSWORD")
        await svc.upsert(user_id=existing.user_id, payload=payload)

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]
        assert values["smtp_password_encrypted"] != "OLD-ENCRYPTED-SMTP"
        crypto = TokenCrypto(settings.token_encryption_key)
        assert crypto.decrypt(values["smtp_password_encrypted"]) == "NEW-SMTP-PASSWORD"

    async def test_resave_clearing_imap_section_nulls_its_columns(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """A previously-configured IMAP section omitted (blank host) on a
        re-save is CLEARED — every imap_* column goes to None."""
        svc = _make_service(mock_session, settings)
        existing = _row()  # both sections configured
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.upsert = AsyncMock(return_value=existing)

        payload = _smtp_only_payload()  # imap_host omitted -> clears IMAP
        await svc.upsert(user_id=existing.user_id, payload=payload)

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]
        assert values["imap_host"] is None
        assert values["imap_port"] is None
        assert values["imap_username"] is None
        assert values["imap_password_encrypted"] is None
        assert values["imap_security"] is None
        # SMTP untouched.
        assert values["smtp_host"] == "smtp.example.com"

    async def test_resave_clearing_smtp_section_nulls_its_columns(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        existing = _row()  # both sections configured
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.upsert = AsyncMock(return_value=existing)

        payload = _imap_only_payload()  # smtp_host omitted -> clears SMTP
        await svc.upsert(user_id=existing.user_id, payload=payload)

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]
        assert values["smtp_host"] is None
        assert values["smtp_port"] is None
        assert values["smtp_username"] is None
        assert values["smtp_password_encrypted"] is None
        assert values["smtp_security"] is None
        assert values["imap_host"] == "imap.example.com"

    async def test_pop3_only_create_leaves_other_sections_null(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)
        created_row = _row(
            smtp_host=None,
            smtp_port=None,
            smtp_username=None,
            smtp_password_encrypted=None,
            smtp_security=None,
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password_encrypted=None,
            imap_security=None,
            pop3_host="pop.example.com",
            pop3_port=995,
            pop3_username="user@example.com",
            pop3_password_encrypted="enc-pop3",
            pop3_security="ssl",
        )
        svc._repo.upsert = AsyncMock(return_value=created_row)

        result = await svc.upsert(user_id=created_row.user_id, payload=_pop3_only_payload())

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]

        assert values["pop3_host"] == "pop.example.com"
        assert values["smtp_host"] is None
        assert values["imap_host"] is None

        crypto = TokenCrypto(settings.token_encryption_key)
        assert values["pop3_password_encrypted"] != "POP3-PLAINTEXT"
        assert crypto.decrypt(values["pop3_password_encrypted"]) == "POP3-PLAINTEXT"

        assert result.has_pop3_password is True
        assert result.has_smtp_password is False
        assert result.has_imap_password is False

    async def test_pop3_configured_without_password_and_none_saved_raises_422(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        payload = _pop3_only_payload(pop3_password=None)
        with pytest.raises(AppError) as exc_info:
            await svc.upsert(user_id=uuid.uuid7(), payload=payload)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_VALIDATION"
        assert "first time" in exc_info.value.message

    async def test_resave_clearing_pop3_section_nulls_its_columns(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """A previously-configured POP3 section omitted (blank host) on a
        re-save is CLEARED — every pop3_* column goes to None."""
        svc = _make_service(mock_session, settings)
        existing = _row(
            pop3_host="pop.example.com",
            pop3_port=995,
            pop3_username="user@example.com",
            pop3_password_encrypted="enc-pop3",
            pop3_security="ssl",
        )  # all three sections configured
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.upsert = AsyncMock(return_value=existing)

        payload = _upsert_payload()  # pop3_host omitted -> clears POP3
        await svc.upsert(user_id=existing.user_id, payload=payload)

        _, call_kwargs = svc._repo.upsert.call_args
        values = call_kwargs["values"]
        assert values["pop3_host"] is None
        assert values["pop3_port"] is None
        assert values["pop3_username"] is None
        assert values["pop3_password_encrypted"] is None
        assert values["pop3_security"] is None
        # SMTP + IMAP untouched.
        assert values["smtp_host"] == "smtp.example.com"
        assert values["imap_host"] == "imap.example.com"


# ===========================================================================
# get
# ===========================================================================


class TestGet:
    async def test_returns_none_when_no_active_row(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        assert await svc.get(user_id=uuid.uuid7()) is None

    async def test_never_leaks_passwords_and_reports_flags(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row(smtp_password_encrypted="enc-1", imap_password_encrypted="enc-2")
        svc._repo.get_active = AsyncMock(return_value=row)

        result = await svc.get(user_id=row.user_id)

        assert result is not None
        assert result.has_smtp_password is True
        assert result.has_imap_password is True
        dumped = result.model_dump()
        assert "smtp_password_encrypted" not in dumped
        assert "imap_password_encrypted" not in dumped
        assert "enc-1" not in str(dumped)
        assert "enc-2" not in str(dumped)

    async def test_has_password_false_when_encrypted_column_empty(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row(smtp_password_encrypted=None, imap_password_encrypted=None)
        svc._repo.get_active = AsyncMock(return_value=row)

        result = await svc.get(user_id=row.user_id)

        assert result.has_smtp_password is False
        assert result.has_imap_password is False


# ===========================================================================
# set_enabled / delete
# ===========================================================================


class TestSetEnabled:
    async def test_toggles_via_repository(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row(is_enabled=False)
        svc._repo.patch_enabled = AsyncMock(return_value=row)

        result = await svc.set_enabled(user_id=row.user_id, is_enabled=False)

        assert result.is_enabled is False
        svc._repo.patch_enabled.assert_awaited_once_with(
            user_id=row.user_id, is_enabled=False
        )

    async def test_404_when_no_row(self, mock_session: AsyncMock, settings: Settings) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.patch_enabled = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.set_enabled(user_id=uuid.uuid7(), is_enabled=True)
        assert exc_info.value.status_code == 404


class TestDelete:
    async def test_delegates_to_repository_soft_delete(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.soft_delete = AsyncMock()
        user_id = uuid.uuid7()

        await svc.delete(user_id=user_id)

        svc._repo.soft_delete.assert_awaited_once_with(user_id=user_id)


# ===========================================================================
# test_connection
# ===========================================================================


def _mock_smtp_context() -> MagicMock:
    smtp = MagicMock()
    smtp.__enter__ = MagicMock(return_value=smtp)
    smtp.__exit__ = MagicMock(return_value=False)
    return smtp


def _row_with_real_ciphertext(settings: Settings, **overrides) -> SimpleNamespace:
    """Build a row whose password columns are REAL Fernet ciphertext.

    ``test_connection`` decrypts the saved password when the payload omits
    one — a plain string like ``"enc-smtp"`` is not valid Fernet ciphertext
    and would raise ``ValueError`` from ``TokenCrypto.decrypt``.
    """
    crypto = TokenCrypto(settings.token_encryption_key)
    defaults = dict(
        smtp_password_encrypted=crypto.encrypt("SAVED-SMTP-PASSWORD"),
        imap_password_encrypted=crypto.encrypt("SAVED-IMAP-PASSWORD"),
    )
    defaults.update(overrides)
    return _row(**defaults)


class TestTestConnection:
    async def test_happy_path_persists_success(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        existing = _row_with_real_ciphertext(settings)
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.update_test_result = AsyncMock(return_value=existing)

        mock_smtp = _mock_smtp_context()
        mock_imap = MagicMock()

        with (
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP", return_value=mock_smtp),
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL", return_value=mock_imap),
        ):
            payload = _upsert_payload(
                smtp_password=None,
                imap_password=None,
                smtp_security="starttls",
                imap_security="ssl",
            )
            result = await svc.test_connection(user_id=existing.user_id, payload=payload)

        assert result.ok is True
        assert result.smtp_tested is True
        assert result.smtp_ok is True
        assert result.smtp_error is None
        assert result.imap_tested is True
        assert result.imap_ok is True
        assert result.imap_error is None

        mock_smtp.starttls.assert_called_once()
        mock_smtp.login.assert_called_once()
        mock_imap.login.assert_called_once()
        mock_imap.select.assert_called_once_with("INBOX")

        svc._repo.update_test_result.assert_awaited_once()
        _, kwargs = svc._repo.update_test_result.call_args
        assert kwargs["status"] == "success"
        assert kwargs["error"] is None

    async def test_both_legs_failing_persists_failure_with_combined_error(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        existing = _row_with_real_ciphertext(settings)
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.update_test_result = AsyncMock(return_value=existing)

        with (
            patch(
                f"{_SERVICE_MODULE}.smtplib.SMTP_SSL",
                side_effect=OSError("smtp connection refused"),
            ),
            patch(
                f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL",
                side_effect=OSError("imap connection refused"),
            ),
        ):
            payload = _upsert_payload(
                smtp_password=None, imap_password=None, smtp_security="ssl", imap_security="ssl"
            )
            result = await svc.test_connection(user_id=existing.user_id, payload=payload)

        assert result.ok is False
        assert result.smtp_tested is True
        assert result.smtp_ok is False
        assert "smtp connection refused" in (result.smtp_error or "")
        assert result.imap_tested is True
        assert result.imap_ok is False
        assert "imap connection refused" in (result.imap_error or "")

        svc._repo.update_test_result.assert_awaited_once()
        _, kwargs = svc._repo.update_test_result.call_args
        assert kwargs["status"] == "failure"
        assert "smtp connection refused" in kwargs["error"]
        assert "imap connection refused" in kwargs["error"]

    async def test_no_password_anywhere_reports_error_without_repo_write(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)  # nothing saved yet
        svc._repo.update_test_result = AsyncMock()

        payload = _upsert_payload(smtp_password=None, imap_password=None)
        result = await svc.test_connection(user_id=uuid.uuid7(), payload=payload)

        assert result.ok is False
        assert result.smtp_tested is True
        assert result.smtp_ok is False
        assert result.smtp_error is not None
        assert result.imap_tested is True
        assert result.imap_ok is False
        assert result.imap_error is not None
        # No existing row -> nothing to persist the outcome onto.
        svc._repo.update_test_result.assert_not_awaited()

    async def test_ssl_security_uses_ssl_clients(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        mock_smtp = _mock_smtp_context()
        mock_imap = MagicMock()

        with (
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP_SSL", return_value=mock_smtp) as smtp_ssl_cls,
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL", return_value=mock_imap) as imap_ssl_cls,
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP") as smtp_plain_cls,
        ):
            payload = _upsert_payload(smtp_security="ssl", imap_security="ssl")
            result = await svc.test_connection(user_id=uuid.uuid7(), payload=payload)

        assert result.smtp_ok is True
        assert result.imap_ok is True
        smtp_ssl_cls.assert_called_once()
        imap_ssl_cls.assert_called_once()
        smtp_plain_cls.assert_not_called()
        mock_smtp.starttls.assert_not_called()

    async def test_smtp_only_payload_skips_imap_entirely(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        mock_smtp = _mock_smtp_context()

        with (
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP_SSL", return_value=mock_smtp),
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL") as imap_ssl_cls,
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4") as imap_plain_cls,
        ):
            payload = _smtp_only_payload(smtp_security="ssl")
            result = await svc.test_connection(user_id=uuid.uuid7(), payload=payload)

        assert result.smtp_tested is True
        assert result.smtp_ok is True
        assert result.imap_tested is False
        assert result.imap_ok is False
        assert result.imap_error is None
        assert result.ok == result.smtp_ok

        imap_ssl_cls.assert_not_called()
        imap_plain_cls.assert_not_called()

    async def test_imap_only_payload_skips_smtp_entirely(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        mock_imap = MagicMock()

        with (
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL", return_value=mock_imap),
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP_SSL") as smtp_ssl_cls,
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP") as smtp_plain_cls,
        ):
            payload = _imap_only_payload(imap_security="ssl")
            result = await svc.test_connection(user_id=uuid.uuid7(), payload=payload)

        assert result.imap_tested is True
        assert result.imap_ok is True
        assert result.smtp_tested is False
        assert result.smtp_ok is False
        assert result.smtp_error is None
        assert result.ok == result.imap_ok

        smtp_ssl_cls.assert_not_called()
        smtp_plain_cls.assert_not_called()

    async def test_pop3_only_payload_skips_other_sections_entirely(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """POP3-only payload -> only the POP3 leg runs ('ssl' uses POP3_SSL);
        smtplib/imaplib are never touched and ok mirrors pop3_ok alone."""
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        mock_pop3 = MagicMock()
        mock_pop3.stat.return_value = (0, 0)

        with (
            patch(f"{_SERVICE_MODULE}.poplib.POP3_SSL", return_value=mock_pop3) as pop3_ssl_cls,
            patch(f"{_SERVICE_MODULE}.poplib.POP3") as pop3_plain_cls,
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP_SSL") as smtp_ssl_cls,
            patch(f"{_SERVICE_MODULE}.smtplib.SMTP") as smtp_plain_cls,
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL") as imap_ssl_cls,
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4") as imap_plain_cls,
        ):
            payload = _pop3_only_payload()
            result = await svc.test_connection(user_id=uuid.uuid7(), payload=payload)

        assert result.pop3_tested is True
        assert result.pop3_ok is True
        assert result.pop3_error is None
        assert result.smtp_tested is False
        assert result.imap_tested is False
        assert result.ok == result.pop3_ok

        pop3_ssl_cls.assert_called_once()
        mock_pop3.user.assert_called_once_with("user@example.com")
        mock_pop3.pass_.assert_called_once_with("POP3-PLAINTEXT")
        mock_pop3.stat.assert_called_once()
        pop3_plain_cls.assert_not_called()
        smtp_ssl_cls.assert_not_called()
        smtp_plain_cls.assert_not_called()
        imap_ssl_cls.assert_not_called()
        imap_plain_cls.assert_not_called()

    async def test_pop3_failure_reports_error_and_persists_failure(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        existing = _row_with_real_ciphertext(
            settings,
            pop3_host="pop.example.com",
            pop3_port=995,
            pop3_username="user@example.com",
            pop3_security="ssl",
        )
        crypto = TokenCrypto(settings.token_encryption_key)
        existing.pop3_password_encrypted = crypto.encrypt("SAVED-POP3-PASSWORD")
        svc._repo.get_active = AsyncMock(return_value=existing)
        svc._repo.update_test_result = AsyncMock(return_value=existing)

        with patch(
            f"{_SERVICE_MODULE}.poplib.POP3_SSL",
            side_effect=OSError("pop3 connection refused"),
        ):
            payload = _pop3_only_payload(pop3_password=None)
            result = await svc.test_connection(user_id=existing.user_id, payload=payload)

        assert result.ok is False
        assert result.pop3_tested is True
        assert result.pop3_ok is False
        assert "pop3 connection refused" in (result.pop3_error or "")

        svc._repo.update_test_result.assert_awaited_once()
        _, kwargs = svc._repo.update_test_result.call_args
        assert kwargs["status"] == "failure"
        assert "pop3 connection refused" in kwargs["error"]


# ===========================================================================
# send_email / fetch_recent guards
# ===========================================================================


class TestSendEmailGuard:
    async def test_raises_when_no_row(self, mock_session: AsyncMock, settings: Settings) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.send_email(
                user_id=uuid.uuid7(), to=["a@b.com"], subject="s", html_body="<p>hi</p>"
            )
        assert exc_info.value.status_code == 422
        assert "SMTP" in exc_info.value.message

    async def test_raises_when_smtp_not_configured(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """IMAP-only row (smtp_host is None) -> send_email must still 422."""
        svc = _make_service(mock_session, settings)
        row = _row(smtp_host=None, is_enabled=True)
        svc._repo.get_active = AsyncMock(return_value=row)

        with pytest.raises(AppError) as exc_info:
            await svc.send_email(
                user_id=uuid.uuid7(), to=["a@b.com"], subject="s", html_body="<p>hi</p>"
            )
        assert exc_info.value.status_code == 422


class TestSendEmail:
    async def test_send_includes_cc_excludes_bcc_header_envelope_has_bcc(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row_with_real_ciphertext(settings, is_enabled=True)
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_smtp = _mock_smtp_context()
        sent_msg: dict[str, Any] = {}

        def _capture_send_message(msg, **kwargs) -> None:
            sent_msg["msg"] = msg
            sent_msg["to_addrs"] = kwargs.get("to_addrs")

        mock_smtp.send_message = MagicMock(side_effect=_capture_send_message)

        with patch(f"{_SERVICE_MODULE}.smtplib.SMTP", return_value=mock_smtp):
            message_id = await svc.send_email(
                user_id=row.user_id,
                to=["to1@example.com", "to2@example.com"],
                cc=["cc@example.com"],
                bcc=["bcc@example.com"],
                subject="Hello",
                html_body="<p>hi</p>",
            )

        sent = sent_msg["msg"]
        assert sent["Cc"] == "cc@example.com"
        assert sent["Bcc"] is None
        assert sent_msg["to_addrs"] == [
            "to1@example.com",
            "to2@example.com",
            "cc@example.com",
            "bcc@example.com",
        ]
        assert message_id
        assert sent["Message-ID"] == message_id

    async def test_send_sets_threading_headers_when_provided(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row_with_real_ciphertext(settings, is_enabled=True)
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_smtp = _mock_smtp_context()
        sent_msg: dict[str, Any] = {}
        mock_smtp.send_message = MagicMock(
            side_effect=lambda msg, **kwargs: sent_msg.update(msg=msg)
        )

        with patch(f"{_SERVICE_MODULE}.smtplib.SMTP", return_value=mock_smtp):
            await svc.send_email(
                user_id=row.user_id,
                to=["to@example.com"],
                subject="Re: Hello",
                html_body="<p>hi</p>",
                in_reply_to="<original@example.com>",
                references=["<a@example.com>", "<original@example.com>"],
            )

        sent = sent_msg["msg"]
        assert sent["In-Reply-To"] == "<original@example.com>"
        assert sent["References"] == "<a@example.com> <original@example.com>"

    async def test_send_attaches_files(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row_with_real_ciphertext(settings, is_enabled=True)
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_smtp = _mock_smtp_context()
        sent_msg: dict[str, Any] = {}
        mock_smtp.send_message = MagicMock(
            side_effect=lambda msg, **kwargs: sent_msg.update(msg=msg)
        )

        with patch(f"{_SERVICE_MODULE}.smtplib.SMTP", return_value=mock_smtp):
            message_id = await svc.send_email(
                user_id=row.user_id,
                to=["to@example.com"],
                subject="With attachment",
                html_body="<p>hi</p>",
                attachments=[("report.pdf", "application/pdf", b"%PDF-fake-bytes")],
            )

        sent = sent_msg["msg"]
        assert sent.is_multipart()
        attachment_parts = [
            part for part in sent.walk() if part.get_content_disposition() == "attachment"
        ]
        assert len(attachment_parts) == 1
        attachment = attachment_parts[0]
        assert attachment.get_filename() == "report.pdf"
        assert attachment.get_content_type() == "application/pdf"
        assert attachment.get_payload(decode=True) == b"%PDF-fake-bytes"
        assert message_id


class TestFetchRecentGuard:
    async def test_raises_when_no_row(self, mock_session: AsyncMock, settings: Settings) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.fetch_recent(user_id=uuid.uuid7())
        assert exc_info.value.status_code == 422
        assert "IMAP" in exc_info.value.message

    async def test_raises_when_no_inbound_section_configured(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """SMTP-only row (imap_host AND pop3_host None) -> fetch_recent must still 422."""
        svc = _make_service(mock_session, settings)
        row = _row(imap_host=None, is_enabled=True)  # pop3 is None by default
        svc._repo.get_active = AsyncMock(return_value=row)

        with pytest.raises(AppError) as exc_info:
            await svc.fetch_recent(user_id=uuid.uuid7())
        assert exc_info.value.status_code == 422

    async def test_falls_back_to_pop3_when_only_pop3_configured(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """IMAP unconfigured + POP3 configured -> fetch_recent fetches via
        poplib, newest first (RETR only — no DELE), imaplib never touched."""
        svc = _make_service(mock_session, settings)
        crypto = TokenCrypto(settings.token_encryption_key)
        row = _row(
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password_encrypted=None,
            imap_security=None,
            pop3_host="pop.example.com",
            pop3_port=995,
            pop3_username="user@example.com",
            pop3_password_encrypted=crypto.encrypt("SAVED-POP3-PASSWORD"),
            pop3_security="ssl",
        )
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_pop3 = MagicMock()
        mock_pop3.stat.return_value = (2, 2048)
        mock_pop3.retr.side_effect = lambda num: (
            b"+OK",
            [
                f"From: sender{num}@example.com".encode(),
                f"Subject: Message {num}".encode(),
                b"Date: Wed, 16 Jul 2026 12:00:00 +0600",
                b"",
                f"Body of message {num}".encode(),
            ],
            100,
        )

        with (
            patch(f"{_SERVICE_MODULE}.poplib.POP3_SSL", return_value=mock_pop3),
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL") as imap_ssl_cls,
            patch(f"{_SERVICE_MODULE}.imaplib.IMAP4") as imap_plain_cls,
        ):
            messages = await svc.fetch_recent(user_id=row.user_id, limit=20)

        assert [m["subject"] for m in messages] == ["Message 2", "Message 1"]  # newest first
        assert messages[0]["from"] == "sender2@example.com"
        assert "Body of message 2" in messages[0]["snippet"]
        mock_pop3.pass_.assert_called_once_with("SAVED-POP3-PASSWORD")
        mock_pop3.dele.assert_not_called()  # never delete-on-download
        imap_ssl_cls.assert_not_called()
        imap_plain_cls.assert_not_called()


# ===========================================================================
# fetch_since (STORY-081 T9 — raw RFC822 + UID/UIDL primitives)
# ===========================================================================


def _imap_uid_side_effect(command: str, *args: Any):
    """Mimics ``imaplib.IMAP4.uid('search'|'fetch', ...)`` for a mailbox
    with UIDs 5, 6, 7 present. Server "UID start:*" range quirk included:
    the search always echoes back UID 5 alongside anything >= start, so
    fetch_since's client-side ``uid >= start`` filter is actually exercised.
    """
    if command == "search":
        return "OK", [b"5 6 7"]
    if command == "fetch":
        uid = args[0]
        return "OK", [(f"{uid} (RFC822 {{10}}".encode(), f"raw-bytes-{uid}".encode())]
    raise AssertionError(f"unexpected uid command {command!r}")


class TestFetchSince:
    async def test_imap_only_fetches_uids_greater_than_watermark(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        crypto = TokenCrypto(settings.token_encryption_key)
        row = _row(imap_password_encrypted=crypto.encrypt("SAVED-IMAP-PASSWORD"))
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_imap = MagicMock()
        mock_imap.response.return_value = ("UIDVALIDITY", [b"1000"])
        mock_imap.uid = MagicMock(side_effect=_imap_uid_side_effect)

        with patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL", return_value=mock_imap):
            result = await svc.fetch_since(
                user_id=row.user_id, watermark=ImapWatermark(uid_validity=1000, last_uid=5)
            )

        assert result.uid_validity == 1000
        assert result.uid_validity_changed is False
        assert [uid for uid, _raw in result.messages] == [6, 7]
        assert dict(result.messages)[6] == b"raw-bytes-6"
        mock_imap.login.assert_called_once_with("user@example.com", "SAVED-IMAP-PASSWORD")
        # UID SEARCH starts strictly after the watermark, never sequence numbers.
        mock_imap.uid.assert_any_call("search", None, "UID 6:*")

    async def test_imap_uidvalidity_change_is_signalled_and_rescans_from_uid_1(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        crypto = TokenCrypto(settings.token_encryption_key)
        row = _row(imap_password_encrypted=crypto.encrypt("SAVED-IMAP-PASSWORD"))
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_imap = MagicMock()
        mock_imap.response.return_value = ("UIDVALIDITY", [b"2000"])  # server reset -> new value
        mock_imap.uid = MagicMock(side_effect=_imap_uid_side_effect)

        with patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL", return_value=mock_imap):
            result = await svc.fetch_since(
                user_id=row.user_id, watermark=ImapWatermark(uid_validity=1000, last_uid=5)
            )

        assert result.uid_validity == 2000
        assert result.uid_validity_changed is True
        # Re-scans the whole mailbox rather than silently dropping anything.
        assert [uid for uid, _raw in result.messages] == [5, 6, 7]
        mock_imap.uid.assert_any_call("search", None, "UID 1:*")

    async def test_imap_first_sync_no_prior_watermark_is_not_flagged_as_a_change(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        crypto = TokenCrypto(settings.token_encryption_key)
        row = _row(imap_password_encrypted=crypto.encrypt("SAVED-IMAP-PASSWORD"))
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_imap = MagicMock()
        mock_imap.response.return_value = ("UIDVALIDITY", [b"1000"])
        mock_imap.uid = MagicMock(side_effect=_imap_uid_side_effect)

        with patch(f"{_SERVICE_MODULE}.imaplib.IMAP4_SSL", return_value=mock_imap):
            result = await svc.fetch_since(user_id=row.user_id, watermark=ImapWatermark())

        assert result.uid_validity == 1000
        assert result.uid_validity_changed is False
        assert [uid for uid, _raw in result.messages] == [5, 6, 7]
        mock_imap.uid.assert_any_call("search", None, "UID 1:*")

    async def test_pop3_only_fetches_uidls_not_in_watermark_and_never_deletes(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        crypto = TokenCrypto(settings.token_encryption_key)
        row = _row(
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password_encrypted=None,
            imap_security=None,
            pop3_host="pop.example.com",
            pop3_port=995,
            pop3_username="user@example.com",
            pop3_password_encrypted=crypto.encrypt("SAVED-POP3-PASSWORD"),
            pop3_security="ssl",
        )
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_pop3 = MagicMock()
        mock_pop3.uidl.return_value = (
            "+OK",
            [b"1 uidl-A", b"2 uidl-B", b"3 uidl-C"],
            100,
        )
        mock_pop3.retr.side_effect = lambda num: (
            "+OK",
            [f"Subject: msg {num}".encode(), b"", f"Body {num}".encode()],
            50,
        )

        with patch(f"{_SERVICE_MODULE}.poplib.POP3_SSL", return_value=mock_pop3):
            result = await svc.fetch_since(
                user_id=row.user_id, watermark=Pop3Watermark(seen_uidls=frozenset({"uidl-A"}))
            )

        assert [uidl for uidl, _raw in result.messages] == ["uidl-B", "uidl-C"]
        assert b"Body 2" in dict(result.messages)["uidl-B"]
        mock_pop3.pass_.assert_called_once_with("SAVED-POP3-PASSWORD")
        mock_pop3.dele.assert_not_called()  # leave-on-server, never delete

    async def test_pop3_watermark_covering_everything_returns_no_messages(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        crypto = TokenCrypto(settings.token_encryption_key)
        row = _row(
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password_encrypted=None,
            imap_security=None,
            pop3_host="pop.example.com",
            pop3_port=995,
            pop3_username="user@example.com",
            pop3_password_encrypted=crypto.encrypt("SAVED-POP3-PASSWORD"),
            pop3_security="ssl",
        )
        svc._repo.get_active = AsyncMock(return_value=row)

        mock_pop3 = MagicMock()
        mock_pop3.uidl.return_value = ("+OK", [b"1 uidl-A"], 20)

        with patch(f"{_SERVICE_MODULE}.poplib.POP3_SSL", return_value=mock_pop3):
            result = await svc.fetch_since(
                user_id=row.user_id, watermark=Pop3Watermark(seen_uidls=frozenset({"uidl-A"}))
            )

        assert result.messages == []
        mock_pop3.retr.assert_not_called()
        mock_pop3.dele.assert_not_called()

    async def test_mismatched_watermark_type_raises_422(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """An IMAP-configured setup with a Pop3Watermark (wrong type) -> 422."""
        svc = _make_service(mock_session, settings)
        row = _row()  # both IMAP and SMTP configured -> fetch_since prefers IMAP
        svc._repo.get_active = AsyncMock(return_value=row)

        with pytest.raises(AppError) as exc_info:
            await svc.fetch_since(user_id=row.user_id, watermark=Pop3Watermark())
        assert exc_info.value.status_code == 422

    async def test_raises_when_no_inbound_section_configured(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        svc = _make_service(mock_session, settings)
        row = _row(imap_host=None, is_enabled=True)  # pop3 is None by default
        svc._repo.get_active = AsyncMock(return_value=row)

        with pytest.raises(AppError) as exc_info:
            await svc.fetch_since(user_id=row.user_id, watermark=ImapWatermark())
        assert exc_info.value.status_code == 422
