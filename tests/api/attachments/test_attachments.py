"""API-level tests for the Attachments module — happy path + RBAC + tenancy.

The DB and storage layers are fully mocked; no filesystem or Postgres needed.
"""

from __future__ import annotations

import datetime
import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.attachment.schemas import (
    AttachListOut,
    AttachmentLinkOut,
    AttachmentOut,
    AttachOut,
    StorageUsageOut,
)
from app.modules.auth.models import User

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_ATT_ID = uuid.uuid7()
_PARENT_ID = uuid.uuid7()

# ---------------------------------------------------------------------------
# Helpers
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
        roles=["owner"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _make_att_out(**over) -> AttachmentOut:
    now = _now()
    return AttachmentOut(
        id=over.get("id", _ATT_ID),
        organization_id=_ORG_ID,
        workspace_id=_WS_ID,
        uploaded_by=_USER_ID,
        name=over.get("name", "test.pdf"),
        mime_type=over.get("mime_type", "application/pdf"),
        size_bytes=over.get("size_bytes", 1024),
        storage_backend="local",
        source="user_upload",
        is_temporary=over.get("is_temporary", False),
        attached_at=None,
        created_at=now,
        updated_at=now,
        url=f"/api/internal/attachments/{over.get('id', _ATT_ID)}/download",
    )


def _make_link_out(att_out: AttachmentOut | None = None) -> AttachmentLinkOut:
    if att_out is None:
        att_out = _make_att_out()
    return AttachmentLinkOut(
        id=uuid.uuid7(),
        attachment_id=att_out.id,
        parent_kind="deal",
        parent_id=_PARENT_ID,
        usage="",
        workspace_id=_WS_ID,
        created_at=_now(),
        attachment=att_out,
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _att_app(roles: list[str] | None = None):
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: _make_user()
    app.dependency_overrides[get_access_claims] = lambda: _make_claims(roles)
    return app


# ---------------------------------------------------------------------------
# Auth guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/attachments")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_upload_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/attachments",
            files={"file": ("test.pdf", b"data", "application/pdf")},
        )
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_forbidden_for_empty_roles() -> None:
    app = _att_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/attachments")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_can_list() -> None:
    app = _att_app(roles=["viewer"])
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = AttachListOut(items=[], next_cursor=None, total=0)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/attachments")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_viewer_cannot_upload() -> None:
    app = _att_app(roles=["viewer"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/attachments",
            files={"file": ("test.pdf", b"data", "application/pdf")},
        )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_cannot_delete() -> None:
    app = _att_app(roles=["viewer"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/internal/attachments/{_ATT_ID}")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_member_can_upload() -> None:
    app = _att_app(roles=["member"])
    att_out = _make_att_out(is_temporary=True)
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.upload.return_value = att_out
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/attachments",
                files={"file": ("test.pdf", b"hello pdf", "application/pdf")},
            )
    assert response.status_code == 201


# ---------------------------------------------------------------------------
# Upload endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_returns_201_and_url() -> None:
    app = _att_app()
    att_out = _make_att_out(is_temporary=True)
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.upload.return_value = att_out
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/attachments",
                files={"file": ("test.pdf", b"hello pdf", "application/pdf")},
            )
    assert response.status_code == 201
    data = response.json()
    assert data["is_temporary"] is True
    assert "/download" in data["url"]


@pytest.mark.asyncio
async def test_upload_missing_file_returns_422() -> None:
    app = _att_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # POST with no file at all
        response = await client.post("/api/internal/attachments")
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Attach endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attach_returns_200_with_links() -> None:
    app = _att_app()
    att_out = _make_att_out()
    link_out = _make_link_out(att_out)
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.attach.return_value = AttachOut(links=[link_out])
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/attachments/attach",
                json={
                    "attachment_ids": [str(_ATT_ID)],
                    "parent_kind": "deal",
                    "parent_id": str(_PARENT_ID),
                },
            )
    assert response.status_code == 200
    data = response.json()
    assert len(data["links"]) == 1
    assert data["links"][0]["parent_kind"] == "deal"


@pytest.mark.asyncio
async def test_attach_empty_ids_returns_422() -> None:
    app = _att_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/attachments/attach",
            json={
                "attachment_ids": [],  # fails min_length=1
                "parent_kind": "deal",
                "parent_id": str(_PARENT_ID),
            },
        )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# List endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_items() -> None:
    app = _att_app()
    att_out = _make_att_out()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = AttachListOut(
            items=[att_out], next_cursor="next1", total=1
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/attachments")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["next_cursor"] == "next1"
    assert data["items"][0]["name"] == "test.pdf"


@pytest.mark.asyncio
async def test_list_forwards_filters() -> None:
    app = _att_app()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = AttachListOut(items=[], next_cursor=None, total=0)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/attachments",
                params={
                    "parent_kind": "deal",
                    "parent_id": str(_PARENT_ID),
                    "mime_type": "application/pdf",
                },
            )
        assert response.status_code == 200
        kw = inst.list.call_args.kwargs
        assert kw["parent_kind"] == "deal"
        assert kw["parent_id"] == _PARENT_ID
        assert kw["mime_type"] == "application/pdf"


# ---------------------------------------------------------------------------
# Download endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_download_returns_file_bytes() -> None:
    app = _att_app()
    att = SimpleNamespace(
        id=_ATT_ID,
        workspace_id=_WS_ID,
        name="test.pdf",
        mime_type="application/pdf",
    )
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.get_bytes.return_value = (att, b"PDF content here")
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/attachments/{_ATT_ID}/download")
    assert response.status_code == 200
    assert response.content == b"PDF content here"
    assert response.headers["content-type"] == "application/pdf"


@pytest.mark.asyncio
async def test_download_not_found_404() -> None:
    from app.core.exceptions import AppError

    app = _att_app()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.get_bytes.side_effect = AppError(
            "E_NOT_FOUND", "Attachment not found", status_code=404
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/attachments/{uuid.uuid7()}/download")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# Delete endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_returns_204() -> None:
    app = _att_app()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.delete.return_value = None
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/attachments/{_ATT_ID}")
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_delete_perm_denied_403() -> None:
    from app.core.exceptions import AppError

    app = _att_app(roles=["member"])
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.delete.side_effect = AppError(
            "E_PERM_DENIED", "You can only delete attachments you uploaded.", status_code=403
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/attachments/{_ATT_ID}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "E_PERM_DENIED"


# ---------------------------------------------------------------------------
# Happy-path integration: upload → attach → list → download → delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_happy_path() -> None:
    """End-to-end flow through the API layer with mocked service."""
    app = _att_app()
    att_out = _make_att_out(is_temporary=True)
    att_out_permanent = _make_att_out(is_temporary=False)
    link_out = _make_link_out(att_out_permanent)
    list_out = AttachListOut(items=[att_out_permanent], next_cursor=None, total=1)

    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.upload.return_value = att_out
        inst.attach.return_value = AttachOut(links=[link_out])
        inst.list.return_value = list_out
        inst.get_bytes.return_value = (
            SimpleNamespace(
                id=att_out.id, name="test.pdf", mime_type="application/pdf",
                workspace_id=_WS_ID,
            ),
            b"hello pdf bytes",
        )
        inst.delete.return_value = None
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Upload
            r = await client.post(
                "/api/internal/attachments",
                files={"file": ("test.pdf", b"hello pdf bytes", "application/pdf")},
            )
            assert r.status_code == 201

            # 2. Attach
            r = await client.post(
                "/api/internal/attachments/attach",
                json={
                    "attachment_ids": [str(_ATT_ID)],
                    "parent_kind": "deal",
                    "parent_id": str(_PARENT_ID),
                },
            )
            assert r.status_code == 200

            # 3. List
            r = await client.get("/api/internal/attachments")
            assert r.status_code == 200
            assert r.json()["total"] == 1

            # 4. Download
            r = await client.get(f"/api/internal/attachments/{_ATT_ID}/download")
            assert r.status_code == 200
            assert r.content == b"hello pdf bytes"

            # 5. Delete
            r = await client.delete(f"/api/internal/attachments/{_ATT_ID}")
            assert r.status_code == 204


# ---------------------------------------------------------------------------
# Tenancy: workspace isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_scoped_to_callers_workspace() -> None:
    """The service must be called with the caller's workspace_id from claims."""
    app = _att_app()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.list.return_value = AttachListOut(items=[], next_cursor=None, total=0)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/api/internal/attachments")
        kw = inst.list.call_args.kwargs
        assert kw["workspace_id"] == _WS_ID


# ---------------------------------------------------------------------------
# Storage quota (STORY: workspace storage limit)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_usage_returns_used_and_limit() -> None:
    app = _att_app(roles=["viewer"])
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.storage_usage.return_value = StorageUsageOut(
            used_bytes=10 * 1024 * 1024, limit_bytes=100 * 1024 * 1024
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/attachments/usage")
    assert response.status_code == 200
    body = response.json()
    assert body["used_bytes"] == 10 * 1024 * 1024
    assert body["limit_bytes"] == 100 * 1024 * 1024


@pytest.mark.asyncio
async def test_usage_scoped_to_callers_workspace() -> None:
    app = _att_app()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.storage_usage.return_value = StorageUsageOut(used_bytes=0, limit_bytes=1)
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/api/internal/attachments/usage")
        assert inst.storage_usage.call_args.kwargs["workspace_id"] == _WS_ID
        assert inst.storage_usage.call_args.kwargs["organization_id"] == _ORG_ID


@pytest.mark.asyncio
async def test_usage_forbidden_for_empty_roles() -> None:
    app = _att_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/attachments/usage")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_upload_over_quota_returns_413() -> None:
    app = _att_app()
    with patch("app.modules.attachment.api.internal.AttachmentService") as MockSvc:
        inst = AsyncMock()
        inst.upload.side_effect = AppError(
            "E_STORAGE_QUOTA_EXCEEDED",
            "This upload would exceed the workspace storage limit.",
            status_code=413,
        )
        MockSvc.return_value = inst
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/attachments",
                files={"file": ("big.pdf", b"data", "application/pdf")},
            )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "E_STORAGE_QUOTA_EXCEEDED"
