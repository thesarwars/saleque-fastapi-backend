"""Tests for the Trash HTTP API (EPIC-16, STORY-061, T8).

Test inventory
--------------
 1. test_list_route_registered            — GET /api/internal/trash is registered.
 2. test_restore_route_registered         — POST /api/internal/trash/{kind}/{id}/restore
                                            is registered.
 3. test_delete_route_registered          — DELETE /api/internal/trash/{kind}/{id}
                                            is registered.
 4. test_list_returns_200_with_shape      — 200 + TrashListOut shape (items, total,
                                            limit, offset).
 5. test_list_paging_offset               — offset/limit forwarded correctly to repo.
 6. test_list_kind_filter                 — ?kind= forwarded to repo.
 7. test_list_401_without_auth            — unauthenticated request gets 401.
 8. test_list_403_without_read_perm       — role without read:lead:workspace gets 403.
 9. test_restore_returns_200_restored     — POST restore → {"restored": true}.
10. test_restore_dispatches_to_service    — correct service restore() is called.
11. test_restore_unknown_kind_400         — unknown kind → 400.
12. test_restore_403_without_perm         — role without restore:trash:workspace → 403.
13. test_restore_403_viewer_cannot_restore — viewer (read-only) gets 403 on restore.
14. test_restore_200_member_can_restore   — member (has restore:trash:workspace) is permitted.
15. test_delete_returns_200_deleted       — DELETE → {"deleted": true}.
16. test_delete_dispatches_to_service     — correct service hard_delete() is called.
17. test_delete_403_without_admin_perm    — role without delete:trash:org → 403.
18. test_delete_unknown_kind_400          — unknown kind → 400.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI  # noqa: F401
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.trash.schemas import TrashItem, TrashListOut

# ---------------------------------------------------------------------------
# Shared UUIDs  (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_ITEM_ID = uuid.uuid7()

# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(
    roles: list[str] | None = None,
) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["admin"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    yield session


def _make_trash_item(kind: str = "lead") -> TrashItem:
    return TrashItem(
        kind=kind,  # type: ignore[arg-type]
        id=_ITEM_ID,
        label="Test Item",
        deleted_at=datetime.datetime(2026, 6, 20, 10, 0, 0, tzinfo=datetime.UTC),
        workspace_id=_WS_ID,
    )


def _make_trash_list_out(
    items: list[TrashItem] | None = None,
    total: int = 1,
    limit: int = 20,
    offset: int = 0,
) -> TrashListOut:
    return TrashListOut(
        items=items or [_make_trash_item()],
        total=total,
        limit=limit,
        offset=offset,
    )


def _make_app(
    roles: list[str] | None = None,
) -> Any:
    """Build a test FastAPI app with auth + DB overridden."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles=roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _make_app_no_auth() -> Any:
    """Build a test app WITHOUT auth overrides (triggers 401)."""
    return create_app()


# ---------------------------------------------------------------------------
# 1-3. Route registration
# ---------------------------------------------------------------------------


def test_list_route_registered() -> None:
    """GET /api/internal/trash must be registered."""
    app = create_app()
    paths = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    assert ("/api/internal/trash", frozenset({"GET"})) in paths, (
        "Route GET /api/internal/trash is not registered"
    )


def test_restore_route_registered() -> None:
    """POST /api/internal/trash/{kind}/{item_id}/restore must be registered."""
    app = create_app()
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/api/internal/trash/{kind}/{item_id}/restore" in paths, (
        "Route POST /api/internal/trash/{kind}/{item_id}/restore is not registered"
    )


def test_delete_route_registered() -> None:
    """DELETE /api/internal/trash/{kind}/{item_id} must be registered."""
    app = create_app()
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/api/internal/trash/{kind}/{item_id}" in paths, (
        "Route DELETE /api/internal/trash/{kind}/{item_id} is not registered"
    )


# ---------------------------------------------------------------------------
# 4-8. GET /trash — list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_200_with_shape() -> None:
    """GET /api/internal/trash returns 200 with TrashListOut shape."""
    trash_out = _make_trash_list_out()
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.TrashRepository") as MockRepo:
        instance = AsyncMock()
        instance.list_trash = AsyncMock(return_value=trash_out)
        MockRepo.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/trash")

    assert response.status_code == 200
    body = response.json()
    assert "items" in body
    assert "total" in body
    assert "limit" in body
    assert "offset" in body
    assert body["total"] == 1
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["kind"] == "lead"
    assert item["label"] == "Test Item"


@pytest.mark.asyncio
async def test_list_paging_offset() -> None:
    """offset and limit query params are forwarded correctly to the repository."""
    trash_out = _make_trash_list_out(items=[], total=50, limit=10, offset=10)
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.TrashRepository") as MockRepo:
        instance = AsyncMock()
        instance.list_trash = AsyncMock(return_value=trash_out)
        MockRepo.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/trash", params={"limit": 10, "offset": 10})

    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 10
    assert body["offset"] == 10
    assert body["total"] == 50

    # Verify the repo was called with the correct params.
    call_kwargs = instance.list_trash.call_args.kwargs
    assert call_kwargs["limit"] == 10
    assert call_kwargs["offset"] == 10


@pytest.mark.asyncio
async def test_list_kind_filter() -> None:
    """?kind=deal filters the listing to deal kind only."""
    trash_out = _make_trash_list_out(items=[_make_trash_item("deal")], total=1)
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.TrashRepository") as MockRepo:
        instance = AsyncMock()
        instance.list_trash = AsyncMock(return_value=trash_out)
        MockRepo.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/trash", params={"kind": "deal"})

    assert response.status_code == 200
    call_kwargs = instance.list_trash.call_args.kwargs
    assert call_kwargs["kind"] == "deal"


@pytest.mark.asyncio
async def test_list_401_without_auth() -> None:
    """GET /api/internal/trash without auth returns 401."""
    app = _make_app_no_auth()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/trash")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_403_without_read_perm() -> None:
    """Role without read:lead:workspace gets 403 on list."""
    # 'viewer' role does have read:lead:workspace; use an empty/unknown role.
    app = _make_app(roles=["no_perms_role"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/trash")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 9-12. POST /trash/{kind}/{id}/restore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_returns_200_restored() -> None:
    """POST /trash/{kind}/{id}/restore returns 200 with restored=true."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.restore = AsyncMock(return_value=MagicMock())
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/trash/lead/{_ITEM_ID}/restore")

    assert response.status_code == 200
    assert response.json() == {"restored": True}


@pytest.mark.asyncio
async def test_restore_dispatches_to_service() -> None:
    """restore() is called on the correct service with correct args."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.restore = AsyncMock(return_value=MagicMock())
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(f"/api/internal/trash/deal/{_ITEM_ID}/restore")

    # Verify restore was called with the right keyword args.
    call_kwargs = instance.restore.call_args.kwargs
    assert call_kwargs["workspace_id"] == _WS_ID
    assert call_kwargs["organization_id"] == _ORG_ID
    assert call_kwargs["actor_user_id"] == _USER_ID


@pytest.mark.asyncio
async def test_restore_unknown_kind_400() -> None:
    """Unknown kind in path returns 400."""
    app = _make_app(roles=["admin"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/internal/trash/foobar/{_ITEM_ID}/restore")

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_restore_403_without_perm() -> None:
    """Role without restore:trash:workspace → 403 on restore."""
    app = _make_app(roles=["no_perms_role"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/internal/trash/lead/{_ITEM_ID}/restore")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_restore_403_viewer_cannot_restore() -> None:
    """Viewer role has read:lead:workspace but NOT restore:trash:workspace → 403 on restore.

    This guards against the privilege gap: restore is a mutation and must require
    restore:trash:workspace (member+), not merely a read permission.
    """
    app = _make_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/internal/trash/lead/{_ITEM_ID}/restore")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_restore_200_member_can_restore() -> None:
    """Member role has restore:trash:workspace → permitted past the permission gate."""
    app = _make_app(roles=["member"])

    with patch("app.modules.trash.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.restore = AsyncMock(return_value=MagicMock())
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/trash/lead/{_ITEM_ID}/restore")

    assert response.status_code == 200
    assert response.json() == {"restored": True}


# ---------------------------------------------------------------------------
# 13-16. DELETE /trash/{kind}/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_returns_200_deleted() -> None:
    """DELETE /trash/{kind}/{id} returns 200 with deleted=true."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.hard_delete = AsyncMock(return_value=None)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/trash/lead/{_ITEM_ID}")

    assert response.status_code == 200
    assert response.json() == {"deleted": True}


@pytest.mark.asyncio
async def test_delete_dispatches_to_service() -> None:
    """hard_delete() is called on the correct service with correct args."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.trash.api.internal.AccountService") as MockSvc:
        instance = AsyncMock()
        instance.hard_delete = AsyncMock(return_value=None)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.delete(f"/api/internal/trash/account/{_ITEM_ID}")

    call_kwargs = instance.hard_delete.call_args.kwargs
    assert call_kwargs["workspace_id"] == _WS_ID
    assert call_kwargs["organization_id"] == _ORG_ID
    assert call_kwargs["actor_user_id"] == _USER_ID


@pytest.mark.asyncio
async def test_delete_403_without_admin_perm() -> None:
    """Role without delete:trash:org → 403 on hard-delete."""
    # 'member' role does NOT have delete:trash:org.
    app = _make_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/internal/trash/lead/{_ITEM_ID}")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_delete_unknown_kind_400() -> None:
    """Unknown kind in path returns 400."""
    app = _make_app(roles=["admin"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/internal/trash/unknown_kind/{_ITEM_ID}")

    assert response.status_code == 400
