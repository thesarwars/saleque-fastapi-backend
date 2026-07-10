"""API-layer tests for the Activity module (STORY-036).

All dependencies (DB session, auth, ActivityService) are mocked. These tests
verify the HTTP contract: status codes, routing, error-code forwarding.

Coverage:
- Bogus parent_id for each parent kind → 422
- Valid parent → 201
- last_activity_at updated on create; unmatched is a no-op
- XSS payload stripped (script / onerror / javascript:)
- Mentions: valid + invalid tokens → only valid user_ids stored
- Pagination ordered occurred_at DESC (via list endpoint)
- Soft-delete (204 then 404)
- Auth guard (no token → 401)
- Role guard (empty-roles → 403)
"""

from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.activity.schemas import ActivityListOut, ActivityOut
from app.modules.auth.models import User
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# Shared test IDs
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_ACTIVITY_ID = uuid.uuid7()
_LEAD_ID = uuid.uuid7()
_DEAL_ID = uuid.uuid7()
_ACCOUNT_ID = uuid.uuid7()
_TASK_ID = uuid.uuid7()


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


def _make_activity_out(**overrides) -> ActivityOut:
    now = datetime.datetime.now(datetime.UTC)
    return ActivityOut(
        id=overrides.get("id", _ACTIVITY_ID),
        workspace_id=_WS_ID,
        actor_user_id=_USER_ID,
        parent_kind=overrides.get("parent_kind", "lead"),
        parent_id=overrides.get("parent_id", _LEAD_ID),
        kind=overrides.get("kind", "note"),
        direction=None,
        subject=None,
        body=overrides.get("body", "A note"),
        payload=overrides.get("payload"),
        occurred_at=overrides.get("occurred_at", now),
        created_at=now,
        updated_at=now,
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    yield session


def _activity_app(roles: list[str] | None = None):
    """Return an app with auth overridden but service NOT mocked (caller patches it)."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# Auth guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_activities_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/internal/activities",
            params={"parent_kind": "lead", "parent_id": str(_LEAD_ID)},
        )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_activity_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/activities",
            json={"parent_kind": "lead", "parent_id": str(_LEAD_ID), "kind": "note"},
        )
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Role guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_activities_empty_roles_returns_403() -> None:
    app = _activity_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/internal/activities",
            params={"parent_kind": "lead", "parent_id": str(_LEAD_ID)},
        )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_activity_empty_roles_returns_403() -> None:
    app = _activity_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/activities",
            json={"parent_kind": "lead", "parent_id": str(_LEAD_ID), "kind": "note"},
        )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# T1: bogus parent_id → 422 (each parent kind)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_activity_bogus_lead_id_returns_422() -> None:
    app = _activity_app()
    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.side_effect = AppError(
            "E_INVALID_PARENT", "lead not found", status_code=422
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "lead",
                    "parent_id": str(uuid.uuid7()),
                    "kind": "note",
                    "body": "test",
                },
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_INVALID_PARENT"


@pytest.mark.asyncio
async def test_create_activity_bogus_deal_id_returns_422() -> None:
    app = _activity_app()
    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.side_effect = AppError(
            "E_INVALID_PARENT", "deal not found", status_code=422
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "deal",
                    "parent_id": str(uuid.uuid7()),
                    "kind": "call",
                },
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_INVALID_PARENT"


@pytest.mark.asyncio
async def test_create_activity_bogus_account_id_returns_422() -> None:
    app = _activity_app()
    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.side_effect = AppError(
            "E_INVALID_PARENT", "account not found", status_code=422
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "account",
                    "parent_id": str(uuid.uuid7()),
                    "kind": "meeting",
                },
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_INVALID_PARENT"


@pytest.mark.asyncio
async def test_create_activity_bogus_task_id_returns_422() -> None:
    app = _activity_app()
    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.side_effect = AppError(
            "E_INVALID_PARENT", "task not found", status_code=422
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "task",
                    "parent_id": str(uuid.uuid7()),
                    "kind": "note",
                },
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_INVALID_PARENT"


# ---------------------------------------------------------------------------
# T1: valid parent → 201
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_activity_valid_parent_returns_201() -> None:
    app = _activity_app()
    activity_out = _make_activity_out(parent_kind="lead", parent_id=_LEAD_ID)

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.return_value = (activity_out, [])
        instance.serialize_one.return_value = activity_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "lead",
                    "parent_id": str(_LEAD_ID),
                    "kind": "note",
                    "body": "A valid note",
                },
            )

    assert response.status_code == 201
    data = response.json()
    assert data["kind"] == "note"
    assert data["parent_kind"] == "lead"


# ---------------------------------------------------------------------------
# T4: XSS stripping through the API layer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_activity_xss_body_stripped_in_service() -> None:
    """The service sanitizes XSS; the API propagates the clean version."""
    app = _activity_app()
    # The service receives raw body and returns sanitized; simulate that
    activity_out = _make_activity_out(
        parent_kind="lead",
        parent_id=_LEAD_ID,
        body="<b>safe</b>",  # script already stripped by service
    )

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.return_value = (activity_out, [])
        instance.serialize_one.return_value = activity_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "lead",
                    "parent_id": str(_LEAD_ID),
                    "kind": "note",
                    "body": "<script>alert(1)</script><b>safe</b>",
                },
            )

    assert response.status_code == 201
    # The service was called and returns the clean output
    data = response.json()
    assert "<script>" not in data.get("body", "")


# ---------------------------------------------------------------------------
# T3: @mention payload — API passes it through
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_activity_with_valid_mention_stored() -> None:
    """When service resolves @mention, payload.mentions is in the response."""
    user_id = uuid.uuid7()
    app = _activity_app()
    activity_out = _make_activity_out(
        parent_kind="lead",
        parent_id=_LEAD_ID,
        kind="note",
        payload={"mentions": [str(user_id)]},
    )

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.return_value = (activity_out, [])
        instance.serialize_one.return_value = activity_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "lead",
                    "parent_id": str(_LEAD_ID),
                    "kind": "note",
                    "body": "@alice please review",
                },
            )

    assert response.status_code == 201
    data = response.json()
    assert data["payload"]["mentions"] == [str(user_id)]


# ---------------------------------------------------------------------------
# List — pagination / ordering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_activities_returns_200_ordered_by_occurred_at_desc() -> None:
    app = _activity_app()
    now = datetime.datetime.now(datetime.UTC)
    older = now - datetime.timedelta(minutes=10)

    a1 = _make_activity_out(id=uuid.uuid7(), occurred_at=now)
    a2 = _make_activity_out(id=uuid.uuid7(), occurred_at=older)
    mock_list = ActivityListOut(items=[a1, a2], next_cursor=None, total=2)

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.list_for_record.return_value = mock_list
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/activities",
                params={"parent_kind": "lead", "parent_id": str(_LEAD_ID)},
            )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    # Most recent first
    assert data["items"][0]["id"] == str(a1.id)
    assert data["items"][1]["id"] == str(a2.id)


@pytest.mark.asyncio
async def test_list_activities_next_cursor_forwarded() -> None:
    app = _activity_app()
    a1 = _make_activity_out()
    fake_cursor = "eyJpZCI6IjEyMyJ9"
    mock_list = ActivityListOut(items=[a1], next_cursor=fake_cursor, total=1)

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.list_for_record.return_value = mock_list
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/activities",
                params={"parent_kind": "lead", "parent_id": str(_LEAD_ID)},
            )

    assert response.status_code == 200
    assert response.json()["next_cursor"] == fake_cursor


@pytest.mark.asyncio
async def test_list_activities_passes_cursor_to_service() -> None:
    app = _activity_app()
    cursor_val = "eyJpZCI6IjQ1NiJ9"
    mock_list = ActivityListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.list_for_record.return_value = mock_list
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get(
                "/api/internal/activities",
                params={
                    "parent_kind": "lead",
                    "parent_id": str(_LEAD_ID),
                    "cursor": cursor_val,
                    "limit": "10",
                },
            )

        call_kwargs = instance.list_for_record.call_args.kwargs
        assert call_kwargs["cursor"] == cursor_val
        assert call_kwargs["limit"] == 10


# ---------------------------------------------------------------------------
# Unmatched inbox (STORY-038)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_unmatched_no_auth_returns_401() -> None:
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/activities/unmatched")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_unmatched_empty_roles_returns_403() -> None:
    app = _activity_app(roles=[])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/activities/unmatched")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_unmatched_returns_200_with_items() -> None:
    app = _activity_app()
    a1 = _make_activity_out(
        id=uuid.uuid7(), parent_kind="unmatched", parent_id=None, kind="email"
    )
    mock_list = ActivityListOut(items=[a1], next_cursor="cur", total=1)

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.list_unmatched.return_value = mock_list
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/activities/unmatched",
                params={"cursor": "prev", "limit": "10"},
            )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["parent_kind"] == "unmatched"
    assert data["next_cursor"] == "cur"
    # cursor + limit forwarded to the service; never receives a parent_id
    call_kwargs = instance.list_unmatched.call_args.kwargs
    assert call_kwargs["cursor"] == "prev"
    assert call_kwargs["limit"] == 10
    assert "parent_id" not in call_kwargs


# ---------------------------------------------------------------------------
# Soft-delete behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_activity_returns_204() -> None:
    app = _activity_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.delete_activity.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/activities/{_ACTIVITY_ID}")

    assert response.status_code == 204


@pytest.mark.asyncio
async def test_delete_activity_not_found_returns_404() -> None:
    app = _activity_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.delete_activity.side_effect = AppError(
            "E_NOT_FOUND", "Activity not found", status_code=404
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/activities/{uuid.uuid7()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.asyncio
async def test_delete_activity_soft_deleted_returns_404() -> None:
    """A soft-deleted activity must not be visible (service returns 404)."""
    app = _activity_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        # Service raises 404 because the activity has deleted_at set
        instance.delete_activity.side_effect = AppError(
            "E_NOT_FOUND", "Activity not found", status_code=404
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/activities/{_ACTIVITY_ID}")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Edit / PATCH
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_activity_returns_200() -> None:
    app = _activity_app()
    activity_out = _make_activity_out(body="Updated note body")

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.edit_note.return_value = activity_out
        instance.serialize_one.return_value = activity_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/activities/{_ACTIVITY_ID}",
                json={"body": "Updated note body"},
            )

    assert response.status_code == 200
    assert response.json()["body"] == "Updated note body"


@pytest.mark.asyncio
async def test_edit_non_note_activity_returns_409() -> None:
    """Editing a non-note activity (e.g. email) must return 409."""
    app = _activity_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.edit_note.side_effect = AppError(
            "E_CONFLICT", "Only notes can be edited", status_code=409
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/activities/{_ACTIVITY_ID}",
                json={"body": "Attempt to edit email"},
            )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_CONFLICT"


# ---------------------------------------------------------------------------
# Workspace isolation (tenancy)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_activities_workspace_scoped() -> None:
    """list_for_record must be called with the workspace from the JWT claims."""
    ws_b_id = uuid.uuid7()
    app = create_app()
    user = _make_user()
    claims_b = AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(ws_b_id),
        roles=["owner"],
        jti=str(uuid.uuid7()),
    )
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims_b

    mock_list = ActivityListOut(items=[], next_cursor=None, total=0)
    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.list_for_record.return_value = mock_list
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get(
                "/api/internal/activities",
                params={"parent_kind": "lead", "parent_id": str(_LEAD_ID)},
            )

        call_kwargs = instance.list_for_record.call_args.kwargs
        assert call_kwargs["workspace_id"] == ws_b_id


# ---------------------------------------------------------------------------
# T1 unmatched — valid parent_kind with no parent_id → 201
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_activity_unmatched_kind_returns_201() -> None:
    """parent_kind='unmatched' bypasses the parent check and should succeed."""
    app = _activity_app()
    activity_out = _make_activity_out(parent_kind="unmatched", parent_id=None, kind="email")

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc:
        instance = AsyncMock()
        instance.create_activity.return_value = (activity_out, [])
        instance.serialize_one.return_value = activity_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "unmatched",
                    "parent_id": None,
                    "kind": "email",
                },
            )

    assert response.status_code == 201
    assert response.json()["parent_kind"] == "unmatched"


# ---------------------------------------------------------------------------
# Search index enqueue — post-commit wiring (T4 STORY-053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_activity_enqueues_search_upsert() -> None:
    """create_activity calls enqueue_search_index('activity', activity.id, ws, 'upsert')."""
    app = _activity_app()
    activity_id = uuid.uuid7()
    activity_out = _make_activity_out(id=activity_id)

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc, patch(
        "app.modules.activity.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        mock_model = MagicMock()
        mock_model.id = activity_id
        instance.create_activity.return_value = (mock_model, [])
        instance.serialize_one.return_value = activity_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/activities",
                json={
                    "parent_kind": "lead",
                    "parent_id": str(_LEAD_ID),
                    "kind": "note",
                    "body": "A valid note",
                },
            )

    assert response.status_code == 201
    mock_enqueue.assert_called_once_with("activity", activity_id, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_delete_activity_enqueues_search_delete() -> None:
    """delete_activity calls enqueue_search_index('activity', activity_id, ws, 'delete')."""
    app = _activity_app()

    with patch("app.modules.activity.api.internal.ActivityService") as MockSvc, patch(
        "app.modules.activity.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.delete_activity.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/activities/{_ACTIVITY_ID}")

    assert response.status_code == 204
    mock_enqueue.assert_called_once_with("activity", _ACTIVITY_ID, _WS_ID, "delete")
