"""Endpoint tests for the email-setup API.

Approach: dependency_overrides replace auth/DB; EmailSetupService is patched
at the route module level to avoid any real DB/network calls (mirrors
``tests/api/calendar/test_calendar_api.py``). UUIDs are always ``uuid.uuid7()``.

Test inventory
---------------
 1. All five routes are registered in the app route table.
 2. GET    "" — 401 without auth.
 3. GET    "" — 200 + null body when the user has no setup.
 4. GET    "" — 200 + EmailSetupRead shape (no password fields) when present.
 5. PUT    "" — 401 without auth.
 6. PUT    "" — 200 + EmailSetupRead body; service.upsert awaited with the
    caller's user_id + parsed payload.
 7. PUT    "" — 422 propagates when the service reports a validation error
    (e.g. missing password on first create).
 7b. PUT   "" — an SMTP-only body (IMAP fields all omitted/null) is accepted
    by the schema and forwarded to the service — SMTP/IMAP are independently
    optional at the request-validation layer too.
 7c. PUT   "" — a POP3-only body (SMTP + IMAP fields all omitted/null) is
    accepted by the schema and forwarded to the service — POP3 is a third
    independently optional section (migration 038).
 8. PATCH  "" — 401 without auth.
 9. PATCH  "" — 200 + EmailSetupRead body; service.set_enabled awaited.
10. POST   "/test" — 401 without auth.
11. POST   "/test" — 200 + EmailSetupTestResult body (both sections tested).
11b. POST  "/test" — SMTP-only body -> result reports imap_tested=False.
12. DELETE "" — 401 without auth.
13. DELETE "" — 204 + empty body; service.delete awaited with the caller's
    user_id.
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
from app.modules.email_setup.schemas import (
    EmailSetupRead,
    EmailSetupTestResult,
)
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

_USER_ID = uuid.uuid7()
_BASE_URL = "/api/internal/email-setup"
_SVC_PATH = "app.modules.email_setup.api.internal.EmailSetupService"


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


def _make_read(**overrides: Any) -> EmailSetupRead:
    now = datetime.datetime.now(datetime.UTC)
    defaults: dict[str, Any] = dict(
        id=uuid.uuid7(),
        email_address="user@example.com",
        display_name="User",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="user@example.com",
        smtp_security="starttls",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="user@example.com",
        imap_security="ssl",
        pop3_host=None,
        pop3_port=None,
        pop3_username=None,
        pop3_security=None,
        is_enabled=True,
        has_smtp_password=True,
        has_imap_password=True,
        has_pop3_password=False,
        last_tested_at=None,
        last_test_status=None,
        last_test_error=None,
        last_synced_at=None,
        created_at=now,
        updated_at=now,
    )
    defaults.update(overrides)
    return EmailSetupRead(**defaults)


def _upsert_body(**overrides: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = dict(
        email_address="user@example.com",
        display_name="User",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="user@example.com",
        smtp_password="smtp-secret",
        smtp_security="starttls",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="user@example.com",
        imap_password="imap-secret",
        imap_security="ssl",
        is_enabled=True,
    )
    defaults.update(overrides)
    return defaults


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_email_setup_routes_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    expected = [
        (_BASE_URL, frozenset({"GET"})),
        (_BASE_URL, frozenset({"PUT"})),
        (_BASE_URL, frozenset({"PATCH"})),
        (f"{_BASE_URL}/test", frozenset({"POST"})),
        (_BASE_URL, frozenset({"DELETE"})),
    ]
    for path, methods in expected:
        assert (path, methods) in route_set, f"Route {list(methods)[0]} {path!r} not registered"


# ---------------------------------------------------------------------------
# 2-4. GET
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_BASE_URL)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_returns_null_when_no_setup() -> None:
    app = _make_app()
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get = AsyncMock(return_value=None)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_BASE_URL)

    assert response.status_code == 200
    assert response.json() is None
    svc_instance.get.assert_awaited_once_with(user_id=_USER_ID)


@pytest.mark.asyncio
async def test_get_returns_setup_without_password_fields() -> None:
    app = _make_app()
    read = _make_read()
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get = AsyncMock(return_value=read)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_BASE_URL)

    assert response.status_code == 200
    data = response.json()
    assert data["email_address"] == "user@example.com"
    assert data["has_smtp_password"] is True
    assert data["has_imap_password"] is True
    assert data["has_pop3_password"] is False
    assert "smtp_password" not in data
    assert "imap_password" not in data
    assert "pop3_password" not in data
    assert "smtp_password_encrypted" not in data
    assert "imap_password_encrypted" not in data
    assert "pop3_password_encrypted" not in data


# ---------------------------------------------------------------------------
# 5-7. PUT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_put_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put(_BASE_URL, json=_upsert_body())
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_put_upserts_and_returns_200() -> None:
    app = _make_app()
    read = _make_read()
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.upsert = AsyncMock(return_value=read)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(_BASE_URL, json=_upsert_body())

    assert response.status_code == 200
    data = response.json()
    assert data["email_address"] == "user@example.com"

    svc_instance.upsert.assert_awaited_once()
    _, call_kwargs = svc_instance.upsert.call_args
    assert call_kwargs["user_id"] == _USER_ID
    assert call_kwargs["payload"].email_address == "user@example.com"


@pytest.mark.asyncio
async def test_put_smtp_only_body_is_forwarded_to_service() -> None:
    """An SMTP-only request (all IMAP fields omitted) is valid at the schema
    layer and reaches the service — SMTP/IMAP are independently optional."""
    app = _make_app()
    read = _make_read(
        imap_host=None,
        imap_port=None,
        imap_username=None,
        imap_security=None,
        has_imap_password=False,
    )
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.upsert = AsyncMock(return_value=read)
        MockSvc.return_value = svc_instance

        body = _upsert_body(
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password=None,
            imap_security=None,
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(_BASE_URL, json=body)

    assert response.status_code == 200
    data = response.json()
    assert data["imap_host"] is None
    assert data["has_imap_password"] is False

    svc_instance.upsert.assert_awaited_once()
    _, call_kwargs = svc_instance.upsert.call_args
    assert call_kwargs["payload"].imap_host is None
    assert call_kwargs["payload"].smtp_host == "smtp.example.com"


@pytest.mark.asyncio
async def test_put_pop3_only_body_is_forwarded_to_service() -> None:
    """A POP3-only request (all SMTP + IMAP fields omitted) is valid at the
    schema layer and reaches the service — POP3 is a third independently
    optional section (migration 038)."""
    app = _make_app()
    read = _make_read(
        smtp_host=None,
        smtp_port=None,
        smtp_username=None,
        smtp_security=None,
        has_smtp_password=False,
        imap_host=None,
        imap_port=None,
        imap_username=None,
        imap_security=None,
        has_imap_password=False,
        pop3_host="pop.example.com",
        pop3_port=995,
        pop3_username="user@example.com",
        pop3_security="ssl",
        has_pop3_password=True,
    )
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.upsert = AsyncMock(return_value=read)
        MockSvc.return_value = svc_instance

        body = _upsert_body(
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
            pop3_password="pop3-secret",
            pop3_security="ssl",
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(_BASE_URL, json=body)

    assert response.status_code == 200
    data = response.json()
    assert data["pop3_host"] == "pop.example.com"
    assert data["has_pop3_password"] is True
    assert data["smtp_host"] is None
    assert data["imap_host"] is None
    assert "pop3_password" not in data

    svc_instance.upsert.assert_awaited_once()
    _, call_kwargs = svc_instance.upsert.call_args
    assert call_kwargs["payload"].pop3_host == "pop.example.com"
    assert call_kwargs["payload"].smtp_host is None
    assert call_kwargs["payload"].imap_host is None


@pytest.mark.asyncio
async def test_put_422_when_password_missing_on_create() -> None:
    app = _make_app()
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.upsert = AsyncMock(
            side_effect=AppError(
                "E_VALIDATION",
                "smtp_password is required when configuring SMTP for the first time",
                status_code=422,
            )
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(_BASE_URL, json=_upsert_body(smtp_password=None))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_VALIDATION"


# ---------------------------------------------------------------------------
# 8-9. PATCH
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(_BASE_URL, json={"is_enabled": False})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_patch_toggles_enabled_and_returns_200() -> None:
    app = _make_app()
    read = _make_read(is_enabled=False)
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.set_enabled = AsyncMock(return_value=read)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(_BASE_URL, json={"is_enabled": False})

    assert response.status_code == 200
    assert response.json()["is_enabled"] is False
    svc_instance.set_enabled.assert_awaited_once_with(user_id=_USER_ID, is_enabled=False)


# ---------------------------------------------------------------------------
# 10-11. POST /test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_connection_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"{_BASE_URL}/test", json=_upsert_body())
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_test_connection_returns_result_200() -> None:
    app = _make_app()
    test_result = EmailSetupTestResult(
        ok=True,
        smtp_tested=True,
        smtp_ok=True,
        smtp_error=None,
        imap_tested=True,
        imap_ok=True,
        imap_error=None,
        pop3_tested=False,
        pop3_ok=False,
        pop3_error=None,
    )
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.test_connection = AsyncMock(return_value=test_result)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/test", json=_upsert_body())

    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["smtp_tested"] is True
    assert data["smtp_ok"] is True
    assert data["imap_tested"] is True
    assert data["imap_ok"] is True
    assert data["pop3_tested"] is False
    svc_instance.test_connection.assert_awaited_once()
    _, call_kwargs = svc_instance.test_connection.call_args
    assert call_kwargs["user_id"] == _USER_ID


@pytest.mark.asyncio
async def test_test_connection_smtp_only_result_shape() -> None:
    """SMTP/IMAP are independently optional — an SMTP-only test result reports
    ``imap_tested=False`` and ``ok`` mirrors ``smtp_ok`` alone."""
    app = _make_app()
    test_result = EmailSetupTestResult(
        ok=True,
        smtp_tested=True,
        smtp_ok=True,
        smtp_error=None,
        imap_tested=False,
        imap_ok=False,
        imap_error=None,
        pop3_tested=False,
        pop3_ok=False,
        pop3_error=None,
    )
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.test_connection = AsyncMock(return_value=test_result)
        MockSvc.return_value = svc_instance

        body = _upsert_body(
            imap_host=None,
            imap_port=None,
            imap_username=None,
            imap_password=None,
            imap_security=None,
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/test", json=body)

    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["smtp_tested"] is True
    assert data["imap_tested"] is False
    assert data["imap_error"] is None


# ---------------------------------------------------------------------------
# 12-13. DELETE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(_BASE_URL)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_delete_returns_204() -> None:
    app = _make_app()
    with patch(_SVC_PATH) as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.delete = AsyncMock(return_value=None)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(_BASE_URL)

    assert response.status_code == 204
    assert response.content == b""
    svc_instance.delete.assert_awaited_once_with(user_id=_USER_ID)
