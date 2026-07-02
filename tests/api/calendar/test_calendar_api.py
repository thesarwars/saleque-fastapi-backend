"""Endpoint tests for the calendar API — EPIC-19, STORY-072 (T8).

Approach: dependency_overrides replace auth/DB; CalendarService is patched at
the route module level to avoid any real DB/Redis/network calls (mirrors
``tests/api/integrations/test_integration_api.py`` and
``tests/api/auth/test_oauth.py``). UUIDs are always ``uuid.uuid7()``.

Test inventory
---------------
 1. All four T8 routes are registered in the app route table.
 2. POST /google/connect — 401 without auth.
 3. POST /google/connect — 200 + CalendarConnectStartResponse shape.
 4. POST /google/connect — 422 propagates when the service reports the gate
    is closed (AppError from CalendarService.connect_start).
 5. GET  /google/callback — success redirects (302) to the URL the service
    returns; no auth guard required (route has none).
 6. GET  /google/callback — service failure (AppError) redirects (302) to
    the generic ?google=error URL, never leaking the AppError detail.
 7. POST /google/disconnect — 401 without auth.
 8. POST /google/disconnect — 204 + empty body happy path.
 9. GET  /status — 401 without auth.
10. GET  /status — 200 + CalendarStatusResponse shape (connected + not
    connected variants).
11. GET  /status — 422 propagates when the service reports the gate is
    closed.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.models import User
from app.modules.calendar.schemas import CalendarConnectStartResponse, CalendarStatusResponse
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

_USER_ID = uuid.uuid7()
_BASE_URL = "/api/internal/calendar"
_SVC_PATH = "app.modules.calendar.api.internal.CalendarService"


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


async def _mock_get_db() -> Any:
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app() -> FastAPI:
    from app.core.dependencies import get_current_user

    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: _make_user()
    return app


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_calendar_routes_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    expected = [
        (f"{_BASE_URL}/google/connect", frozenset({"POST"})),
        (f"{_BASE_URL}/google/callback", frozenset({"GET"})),
        (f"{_BASE_URL}/google/disconnect", frozenset({"POST"})),
        (f"{_BASE_URL}/status", frozenset({"GET"})),
    ]
    for path, methods in expected:
        assert (path, methods) in route_set, f"Route {list(methods)[0]} {path!r} not registered"


# ---------------------------------------------------------------------------
# 2-4. Connect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"{_BASE_URL}/google/connect")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_connect_returns_auth_url_200() -> None:
    app = _make_app()
    connect_response = CalendarConnectStartResponse(
        auth_url="https://accounts.google.com/o/oauth2/v2/auth?state=abc"
    )

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.connect_start = AsyncMock(return_value=connect_response)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/google/connect")

    assert response.status_code == 200
    data = response.json()
    assert data["auth_url"] == connect_response.auth_url
    svc_instance.connect_start.assert_awaited_once_with(user_id=_USER_ID)


@pytest.mark.asyncio
async def test_connect_422_when_disabled() -> None:
    app = _make_app()

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.connect_start = AsyncMock(
            side_effect=AppError(
                "E_NOT_AVAILABLE", "Google Calendar sync is not configured.", status_code=422
            )
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/google/connect")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_NOT_AVAILABLE"


# ---------------------------------------------------------------------------
# 5-6. Callback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_success_redirect() -> None:
    app = _make_app()
    redirect_url = "http://localhost:3000/settings/profile?google=connected"

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.handle_callback = AsyncMock(return_value=redirect_url)
        MockSvc.return_value = svc_instance

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
        ) as client:
            response = await client.get(
                f"{_BASE_URL}/google/callback", params={"code": "abc", "state": "xyz"}
            )

    assert response.status_code == 302
    assert response.headers["location"] == redirect_url


@pytest.mark.asyncio
async def test_callback_failure_redirect_never_leaks_details() -> None:
    app = _make_app()

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.handle_callback = AsyncMock(
            side_effect=AppError("E_OAUTH_STATE_INVALID", "Invalid OAuth state", status_code=400)
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
        ) as client:
            response = await client.get(
                f"{_BASE_URL}/google/callback",
                params={"code": "bad", "state": "forged"},
            )

    assert response.status_code == 302
    location = response.headers.get("location", "")
    assert location == "http://localhost:3000/settings/profile?google=error"
    # The AppError's code/message must never leak into the redirect target.
    assert "E_OAUTH_STATE_INVALID" not in location
    assert "Invalid OAuth state" not in location


# ---------------------------------------------------------------------------
# 7-8. Disconnect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnect_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"{_BASE_URL}/google/disconnect")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_disconnect_returns_204() -> None:
    app = _make_app()

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.disconnect = AsyncMock(return_value=None)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/google/disconnect")

    assert response.status_code == 204
    assert response.content == b""
    svc_instance.disconnect.assert_awaited_once_with(user_id=_USER_ID)


# ---------------------------------------------------------------------------
# 9-11. Status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{_BASE_URL}/status")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_status_connected_200() -> None:
    app = _make_app()
    status_response = CalendarStatusResponse(
        connected=True,
        provider="google_calendar",
        status="connected",
        last_synced_at=datetime.datetime.now(datetime.UTC),
        last_error=None,
    )

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_status = AsyncMock(return_value=status_response)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/status")

    assert response.status_code == 200
    data = response.json()
    assert data["connected"] is True
    assert data["provider"] == "google_calendar"


@pytest.mark.asyncio
async def test_status_not_connected_200() -> None:
    app = _make_app()

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_status = AsyncMock(return_value=CalendarStatusResponse(connected=False))
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/status")

    assert response.status_code == 200
    assert response.json()["connected"] is False


@pytest.mark.asyncio
async def test_status_422_when_disabled() -> None:
    app = _make_app()

    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_status = AsyncMock(
            side_effect=AppError(
                "E_NOT_AVAILABLE", "Google Calendar sync is not configured.", status_code=422
            )
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/status")

    assert response.status_code == 422
