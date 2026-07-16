"""Unit tests for EmailSetupRepository.

Session/DB operations are mocked — no actual DB required for these tests
(mirrors ``tests/unit/modules/notification/test_notification_repository.py``).
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.modules.email_setup.repository import EmailSetupRepository

pytestmark = pytest.mark.asyncio


def _row(**overrides) -> SimpleNamespace:
    now = datetime.datetime.now(datetime.UTC)
    defaults = dict(
        id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        email_address="user@example.com",
        display_name=None,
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


@pytest.fixture
def mock_session() -> AsyncMock:
    s = AsyncMock()
    s.execute = AsyncMock()
    s.flush = AsyncMock()
    return s


# ---------------------------------------------------------------------------
# get_active
# ---------------------------------------------------------------------------


class TestGetActive:
    async def test_returns_row_when_present(self, mock_session: AsyncMock) -> None:
        row = _row()
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=row)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        got = await repo.get_active(user_id=row.user_id)

        assert got is row
        mock_session.execute.assert_awaited_once()

    async def test_returns_none_when_absent(self, mock_session: AsyncMock) -> None:
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        got = await repo.get_active(user_id=uuid.uuid7())

        assert got is None


# ---------------------------------------------------------------------------
# upsert
# ---------------------------------------------------------------------------


class TestUpsert:
    async def test_upsert_builds_on_conflict_statement_and_returns_row(
        self, mock_session: AsyncMock
    ) -> None:
        user_id = uuid.uuid7()
        row = _row(user_id=user_id)
        result = MagicMock()
        result.scalar_one = MagicMock(return_value=row)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        values = {
            "email_address": "a@b.com",
            "display_name": None,
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "smtp_username": "a@b.com",
            "smtp_password_encrypted": "enc-1",
            "smtp_security": "starttls",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "imap_username": "a@b.com",
            "imap_password_encrypted": "enc-2",
            "imap_security": "ssl",
            "is_enabled": True,
        }
        got = await repo.upsert(user_id=user_id, values=values)

        assert got is row
        mock_session.execute.assert_awaited_once()
        mock_session.flush.assert_awaited_once()


# ---------------------------------------------------------------------------
# patch_enabled
# ---------------------------------------------------------------------------


class TestPatchEnabled:
    async def test_toggles_is_enabled_on_live_row(self, mock_session: AsyncMock) -> None:
        row = _row(is_enabled=True)
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=row)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        got = await repo.patch_enabled(user_id=row.user_id, is_enabled=False)

        assert got is row
        assert row.is_enabled is False
        mock_session.flush.assert_awaited_once()

    async def test_returns_none_when_no_row(self, mock_session: AsyncMock) -> None:
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        got = await repo.patch_enabled(user_id=uuid.uuid7(), is_enabled=False)

        assert got is None
        mock_session.flush.assert_not_awaited()


# ---------------------------------------------------------------------------
# update_test_result
# ---------------------------------------------------------------------------


class TestUpdateTestResult:
    async def test_persists_success(self, mock_session: AsyncMock) -> None:
        row = _row()
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=row)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        got = await repo.update_test_result(user_id=row.user_id, status="success", error=None)

        assert got is row
        assert row.last_test_status == "success"
        assert row.last_test_error is None
        assert row.last_tested_at is not None

    async def test_persists_failure_with_error(self, mock_session: AsyncMock) -> None:
        row = _row()
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=row)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        await repo.update_test_result(
            user_id=row.user_id, status="failure", error="connection refused"
        )

        assert row.last_test_status == "failure"
        assert row.last_test_error == "connection refused"

    async def test_returns_none_when_no_row(self, mock_session: AsyncMock) -> None:
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        got = await repo.update_test_result(user_id=uuid.uuid7(), status="success", error=None)

        assert got is None


# ---------------------------------------------------------------------------
# soft_delete
# ---------------------------------------------------------------------------


class TestSoftDelete:
    async def test_sets_deleted_at_on_live_row(self, mock_session: AsyncMock) -> None:
        row = _row(deleted_at=None)
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=row)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        await repo.soft_delete(user_id=row.user_id)

        assert row.deleted_at is not None
        mock_session.flush.assert_awaited_once()

    async def test_noop_when_no_row(self, mock_session: AsyncMock) -> None:
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute.return_value = result

        repo = EmailSetupRepository(mock_session)
        await repo.soft_delete(user_id=uuid.uuid7())

        mock_session.flush.assert_not_awaited()
