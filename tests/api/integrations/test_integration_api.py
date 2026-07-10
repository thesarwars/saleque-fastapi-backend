"""Endpoint tests for the integration API — EPIC-24, STORY-075 (T7 + T8).

Test inventory
--------------
 1.  test_all_integration_routes_registered       — all 6 routes are in the app route table.
 2.  test_list_integrations_200                   — GET returns 200 + IntegrationListResponse shape.
 3.  test_list_integrations_401_no_auth           — unauthenticated → 401.
 4.  test_list_integrations_403_no_role           — roles=[] → 403.
 5.  test_viewer_can_get_list                     — viewer (read:integration:workspace) → 200.
 6.  test_viewer_cannot_connect                   — viewer lacks manage:integration:workspace → 403.
 7.  test_viewer_cannot_disconnect                — viewer lacks manage:integration:workspace → 403.
 8.  test_viewer_cannot_patch_config              — viewer lacks manage:integration:workspace → 403.
 9.  test_member_can_read_list                    — member has read:integration:workspace → 200.
10.  test_member_cannot_connect                   — member lacks manage:integration:workspace → 403.
11.  test_connect_returns_auth_url_200            — POST connect returns 200 + ConnectResponse.
12.  test_connect_404_unknown_kind                — POST connect with unknown kind → 404.
13.  test_disconnect_returns_204                  — POST disconnect returns 204 (no body).
14.  test_disconnect_404_not_connected            — POST disconnect when not connected → 404.
15.  test_get_config_returns_200                  — GET config returns 200 + ConfigResponse.
16.  test_get_config_404_unknown_kind             — GET config unknown kind → 404.
17.  test_patch_config_returns_200                — PATCH config returns 200 + ConfigResponse.
18.  test_patch_config_404_not_connected          — PATCH config when not connected → 404.
19.  test_viewer_can_get_config                   — viewer role can read config → 200.
20.  test_slack_callback_success_redirect         — GET /slack/callback on success → 302 to FE.
21.  test_slack_callback_failure_redirect         — GET /slack/callback on error → 302 to error URL.

Approach: dependency_overrides replace auth/DB; IntegrationService patched to avoid
any real DB or Redis calls.  UUIDs are always uuid.uuid7() per project convention.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.integration.schemas import (
    ConfigResponse,
    ConnectResponse,
    IntegrationCard,
    IntegrationListResponse,
)
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# Shared UUIDs (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()

_BASE_URL = "/api/internal/integrations"


# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(roles: list[str] | None = None) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["admin"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db() -> Any:
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app(roles: list[str] | None = None) -> FastAPI:
    """Build a test FastAPI app with auth / DB overridden."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles=roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _make_card(kind: str = "slack", status: str = "disconnected") -> IntegrationCard:
    return IntegrationCard(
        kind=kind,
        display_name=kind.title(),
        description=f"{kind} integration",
        category="messaging",
        status=status,
        connectable=True,
        degraded=False,
        external_account_name=None,
    )


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_all_integration_routes_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    expected = [
        ("/api/internal/integrations", frozenset({"GET"})),
        ("/api/internal/integrations/{kind}/connect", frozenset({"POST"})),
        ("/api/internal/integrations/{kind}/disconnect", frozenset({"POST"})),
        ("/api/internal/integrations/{kind}/config", frozenset({"GET"})),
        ("/api/internal/integrations/{kind}/config", frozenset({"PATCH"})),
        ("/api/internal/integrations/slack/callback", frozenset({"GET"})),
    ]
    for path, methods in expected:
        assert (path, methods) in route_set, (
            f"Route {list(methods)[0]} {path!r} is not registered in the app"
        )


# ---------------------------------------------------------------------------
# 2. List — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_integrations_200() -> None:
    app = _make_app()
    card = _make_card("slack", "disconnected")
    list_response = IntegrationListResponse(items=[card])

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list = AsyncMock(return_value=list_response)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_BASE_URL)

    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert len(data["items"]) == 1
    assert data["items"][0]["kind"] == "slack"


# ---------------------------------------------------------------------------
# 3. Auth guard — 401 without token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_integrations_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_BASE_URL)

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 4. Roles[] empty → 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_integrations_403_no_role() -> None:
    app = _make_app(roles=[])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_BASE_URL)

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 5-10. Permission enforcement per role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_viewer_can_get_list() -> None:
    app = _make_app(roles=["viewer"])
    list_response = IntegrationListResponse(items=[])

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list = AsyncMock(return_value=list_response)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_BASE_URL)

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_viewer_cannot_connect() -> None:
    app = _make_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"{_BASE_URL}/slack/connect")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_cannot_disconnect() -> None:
    app = _make_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"{_BASE_URL}/slack/disconnect")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_cannot_patch_config() -> None:
    app = _make_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"{_BASE_URL}/slack/config", json={})

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_member_can_read_list() -> None:
    app = _make_app(roles=["member"])
    list_response = IntegrationListResponse(items=[])

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list = AsyncMock(return_value=list_response)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_BASE_URL)

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_member_cannot_connect() -> None:
    app = _make_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"{_BASE_URL}/slack/connect")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 11. Connect — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_returns_auth_url_200() -> None:
    app = _make_app()
    connect_response = ConnectResponse(
        auth_url="https://slack.com/oauth/v2/authorize?...", status="disconnected"
    )

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.connect = AsyncMock(return_value=connect_response)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/slack/connect")

    assert response.status_code == 200
    data = response.json()
    assert "auth_url" in data
    assert data["status"] == "disconnected"


# ---------------------------------------------------------------------------
# 12. Connect — 404 for unknown kind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_404_unknown_kind() -> None:
    app = _make_app()

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.connect = AsyncMock(
            side_effect=AppError("E_INTEGRATION_NOT_FOUND", "Unknown kind", status_code=404)
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/nonexistent/connect")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_INTEGRATION_NOT_FOUND"


# ---------------------------------------------------------------------------
# 13. Disconnect — 204 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnect_returns_204() -> None:
    app = _make_app()

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.disconnect = AsyncMock(return_value=None)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/slack/disconnect")

    assert response.status_code == 204
    assert response.content == b""


# ---------------------------------------------------------------------------
# 14. Disconnect — 404 when not connected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnect_404_not_connected() -> None:
    app = _make_app()

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.disconnect = AsyncMock(
            side_effect=AppError(
                "E_INTEGRATION_NOT_CONNECTED", "Not connected", status_code=404
            )
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/slack/disconnect")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_INTEGRATION_NOT_CONNECTED"


# ---------------------------------------------------------------------------
# 15. Get config — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_config_returns_200() -> None:
    app = _make_app()
    config_resp = ConfigResponse(
        kind="slack",
        config={"channel_map": {"deal.won": {"channel_id": "C123"}}},
    )

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_config = AsyncMock(return_value=config_resp)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/slack/config")

    assert response.status_code == 200
    data = response.json()
    assert data["kind"] == "slack"
    assert "channel_map" in data["config"]


# ---------------------------------------------------------------------------
# 16. Get config — 404 for unknown kind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_config_404_unknown_kind() -> None:
    app = _make_app()

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_config = AsyncMock(
            side_effect=AppError("E_INTEGRATION_NOT_FOUND", "Unknown", status_code=404)
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/nonexistent/config")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 17. Patch config — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_config_returns_200() -> None:
    app = _make_app()
    config_resp = ConfigResponse(
        kind="slack",
        config={"channel_map": {"deal.won": {"channel_id": "C456"}}},
    )

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.patch_config = AsyncMock(return_value=config_resp)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"{_BASE_URL}/slack/config",
                json={"channel_map": {"deal.won": {"channel_id": "C456"}}},
            )

    assert response.status_code == 200
    data = response.json()
    assert data["config"]["channel_map"]["deal.won"]["channel_id"] == "C456"


# ---------------------------------------------------------------------------
# 18. Patch config — 404 when not connected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_config_404_not_connected() -> None:
    app = _make_app()

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.patch_config = AsyncMock(
            side_effect=AppError(
                "E_INTEGRATION_NOT_CONNECTED", "Not connected", status_code=404
            )
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(f"{_BASE_URL}/slack/config", json={})

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 19. Viewer can read config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_viewer_can_get_config() -> None:
    app = _make_app(roles=["viewer"])
    config_resp = ConfigResponse(kind="slack", config={})

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_config = AsyncMock(return_value=config_resp)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/slack/config")

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# 20. Slack OAuth callback — success redirect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slack_callback_success_redirect() -> None:
    app = _make_app()
    redirect_url = "http://localhost:3000/settings/integrations?slack=connected"

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.complete_slack_oauth = AsyncMock(return_value=redirect_url)
        MockSvc.return_value = svc_instance

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            response = await client.get(
                f"{_BASE_URL}/slack/callback",
                params={"code": "test-auth-code", "state": "test-state"},
            )

    assert response.status_code == 302
    location = response.headers.get("location", "")
    assert "settings/integrations?slack=connected" in location


# ---------------------------------------------------------------------------
# 21. Slack OAuth callback — failure redirect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slack_callback_failure_redirect() -> None:
    app = _make_app()

    with patch("app.modules.integration.api.internal.IntegrationService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.complete_slack_oauth = AsyncMock(
            side_effect=AppError("E_OAUTH_STATE_INVALID", "Bad state", status_code=400)
        )
        MockSvc.return_value = svc_instance

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            response = await client.get(
                f"{_BASE_URL}/slack/callback",
                params={"code": "bad-code", "state": "forged-state"},
            )

    assert response.status_code == 302
    location = response.headers.get("location", "")
    assert "settings/integrations?slack=error" in location
