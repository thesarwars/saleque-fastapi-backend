"""Unit tests for EmailSetupService.

All DB/network calls are mocked — no real DB, no real SMTP/IMAP server
(mirrors ``tests/unit/modules/calendar/test_service_oauth.py``).
``EmailSetupRepository`` methods are monkeypatched directly on the service
instance's ``_repo`` attribute. All ids use ``uuid.uuid7()`` per project
convention.

SMTP and IMAP are INDEPENDENTLY OPTIONAL (change request): a user may save
only SMTP, only IMAP, or both — at least one section must be configured. A
section is "configured" when its ``*_host`` is non-blank.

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
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.integrations.token_crypto import TokenCrypto
from app.modules.email_setup.schemas import EmailSetupUpsert
from app.modules.email_setup.service import EmailSetupService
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


# ===========================================================================
# send_email / fetch_recent guards
# ===========================================================================


class TestSendEmailGuard:
    async def test_raises_when_no_row(self, mock_session: AsyncMock, settings: Settings) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.send_email(
                user_id=uuid.uuid7(), to="a@b.com", subject="s", html_body="<p>hi</p>"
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
                user_id=uuid.uuid7(), to="a@b.com", subject="s", html_body="<p>hi</p>"
            )
        assert exc_info.value.status_code == 422


class TestFetchRecentGuard:
    async def test_raises_when_no_row(self, mock_session: AsyncMock, settings: Settings) -> None:
        svc = _make_service(mock_session, settings)
        svc._repo.get_active = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.fetch_recent(user_id=uuid.uuid7())
        assert exc_info.value.status_code == 422
        assert "IMAP" in exc_info.value.message

    async def test_raises_when_imap_not_configured(
        self, mock_session: AsyncMock, settings: Settings
    ) -> None:
        """SMTP-only row (imap_host is None) -> fetch_recent must still 422."""
        svc = _make_service(mock_session, settings)
        row = _row(imap_host=None, is_enabled=True)
        svc._repo.get_active = AsyncMock(return_value=row)

        with pytest.raises(AppError) as exc_info:
            await svc.fetch_recent(user_id=uuid.uuid7())
        assert exc_info.value.status_code == 422
