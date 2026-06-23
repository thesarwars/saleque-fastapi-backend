"""Unit tests for WorkspaceService.get_workspace_timezone_currency (STORY-054 / T5).

All repo calls are mocked — no DB connection required.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.modules.workspace.service import WorkspaceService

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_workspace(
    *,
    timezone: str | None = "UTC",
    currency: str | None = "USD",
) -> SimpleNamespace:
    """Minimal workspace-like object for mocking the repo return value."""
    return SimpleNamespace(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        name="Test WS",
        slug="test-ws",
        timezone=timezone,
        currency=currency,
        deleted_at=None,
    )


def _wire(svc: WorkspaceService, workspace: SimpleNamespace | None) -> None:
    """Mock the repo to return the given workspace (or None)."""
    svc._repo = AsyncMock()
    svc._repo.get_workspace = AsyncMock(return_value=workspace)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestGetWorkspaceTimezoneCurrency:
    @pytest.mark.asyncio
    async def test_returns_stored_timezone_and_currency(self) -> None:
        """Returns the stored timezone and currency when both are set."""
        svc = WorkspaceService(AsyncMock())
        ws = _make_workspace(timezone="America/New_York", currency="EUR")
        _wire(svc, ws)

        result = await svc.get_workspace_timezone_currency(ws.id)

        assert result == ("America/New_York", "EUR")

    @pytest.mark.asyncio
    async def test_returns_utc_usd_when_workspace_not_found(self) -> None:
        """Returns ("UTC", "USD") when the workspace row does not exist."""
        svc = WorkspaceService(AsyncMock())
        ws_id = uuid.uuid7()
        _wire(svc, None)

        result = await svc.get_workspace_timezone_currency(ws_id)

        assert result == ("UTC", "USD")

    @pytest.mark.asyncio
    async def test_returns_utc_default_when_timezone_is_none(self) -> None:
        """Falls back to "UTC" when the timezone column is NULL/falsy."""
        svc = WorkspaceService(AsyncMock())
        ws = _make_workspace(timezone=None, currency="GBP")
        _wire(svc, ws)

        result = await svc.get_workspace_timezone_currency(ws.id)

        assert result == ("UTC", "GBP")

    @pytest.mark.asyncio
    async def test_returns_usd_default_when_currency_is_none(self) -> None:
        """Falls back to "USD" when the currency column is NULL/falsy."""
        svc = WorkspaceService(AsyncMock())
        ws = _make_workspace(timezone="Asia/Tokyo", currency=None)
        _wire(svc, ws)

        result = await svc.get_workspace_timezone_currency(ws.id)

        assert result == ("Asia/Tokyo", "USD")

    @pytest.mark.asyncio
    async def test_returns_both_defaults_when_both_columns_none(self) -> None:
        """Falls back to ("UTC", "USD") when both columns are NULL."""
        svc = WorkspaceService(AsyncMock())
        ws = _make_workspace(timezone=None, currency=None)
        _wire(svc, ws)

        result = await svc.get_workspace_timezone_currency(ws.id)

        assert result == ("UTC", "USD")

    @pytest.mark.asyncio
    async def test_returns_tuple_type(self) -> None:
        """Result must be a tuple of exactly two strings."""
        svc = WorkspaceService(AsyncMock())
        ws = _make_workspace(timezone="Europe/London", currency="GBP")
        _wire(svc, ws)

        result = await svc.get_workspace_timezone_currency(ws.id)

        assert isinstance(result, tuple)
        assert len(result) == 2
        assert all(isinstance(v, str) for v in result)

    @pytest.mark.asyncio
    async def test_repo_called_with_correct_workspace_id(self) -> None:
        """The correct workspace_id must be passed to the repository."""
        svc = WorkspaceService(AsyncMock())
        ws_id = uuid.uuid7()
        ws = _make_workspace()
        ws.id = ws_id
        _wire(svc, ws)

        await svc.get_workspace_timezone_currency(ws_id)

        svc._repo.get_workspace.assert_awaited_once_with(ws_id)
