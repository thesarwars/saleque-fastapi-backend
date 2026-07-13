from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.deal.schemas import (
    BoardOut,
    BoardStageOut,
    DealListOut,
    DealOut,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_DEAL_ID = uuid.uuid7()
_PIPELINE_ID = uuid.uuid7()
_STAGE_ID = uuid.uuid7()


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


def _make_deal_out(**overrides) -> DealOut:
    now = datetime.datetime.now(datetime.timezone.utc)
    return DealOut(
        id=overrides.get("id", _DEAL_ID),
        organization_id=_ORG_ID,
        workspace_id=_WS_ID,
        owner_user_id=_USER_ID,
        name=overrides.get("name", "Acme Corp Deal"),
        pipeline_id=overrides.get("pipeline_id", _PIPELINE_ID),
        stage_id=overrides.get("stage_id", _STAGE_ID),
        amount_cents=overrides.get("amount_cents", 0),
        currency="USD",
        priority=overrides.get("priority", "Medium"),
        created_at=now,
        updated_at=now,
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    yield session


def _deal_app(roles: list[str] | None = None):
    """Create app with auth dependencies mocked to avoid JWT/DB."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# Auth guard — 401 without a token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_deals_no_auth_returns_401() -> None:
    """Requests without an overridden auth dep should get 401 (real guard fires)."""
    app = create_app()
    # Only override the DB; leave auth wired up normally so the guard fires.
    app.dependency_overrides[get_db] = _mock_get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/deals")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_deal_no_auth_returns_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/deals",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": "Deal"},
        )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# RBAC — roles that may/may not access endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_deals_forbidden_for_empty_roles() -> None:
    """A token with no roles has no permissions and gets 403."""
    app = _deal_app(roles=[])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/deals")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_deals_allowed_for_viewer() -> None:
    """viewer has read:deal:workspace so list is allowed."""
    app = _deal_app(roles=["viewer"])
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/deals")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_create_deal_forbidden_for_viewer() -> None:
    """viewer does NOT have create:deal."""
    app = _deal_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/deals",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": "Deal"},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_deal_allowed_for_member() -> None:
    """member has create:deal."""
    app = _deal_app(roles=["member"])
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc, patch(
        "app.modules.deal.api.internal.CustomFieldService"
    ) as MockCF:
        instance = AsyncMock()
        instance.create.return_value = deal_out
        MockSvc.return_value = instance
        MockCF.return_value = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/deals",
                json={
                    "pipeline_id": str(_PIPELINE_ID),
                    "stage_id": str(_STAGE_ID),
                    "name": "Acme Corp Deal",
                },
            )

    assert response.status_code == 201


@pytest.mark.asyncio
async def test_update_deal_forbidden_for_viewer() -> None:
    """viewer does NOT have update:deal:own."""
    app = _deal_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"/api/internal/deals/{_DEAL_ID}",
            json={"name": "New Name"},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_win_deal_forbidden_for_viewer() -> None:
    """viewer does NOT have update:deal:own."""
    app = _deal_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/internal/deals/{_DEAL_ID}/win",
            json={},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_lose_deal_forbidden_for_viewer() -> None:
    """viewer does NOT have update:deal:own."""
    app = _deal_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/internal/deals/{_DEAL_ID}/lose",
            json={"close_reason": "Budget cut"},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_delete_deal_forbidden_for_viewer() -> None:
    """viewer does NOT have delete:deal:own."""
    app = _deal_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/internal/deals/{_DEAL_ID}")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# List — happy paths and filter forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_deals_returns_200() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()
    mock_list_out = DealListOut(items=[deal_out], next_cursor=None, total=1)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/deals")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["name"] == "Acme Corp Deal"


@pytest.mark.asyncio
async def test_list_deals_passes_stage_id_filter() -> None:
    app = _deal_app()
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)
    stage_id = uuid.uuid7()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals",
                params={"stage_id": str(stage_id)},
            )

        assert response.status_code == 200
        instance.list.assert_awaited_once()
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["stage_id"] == stage_id


@pytest.mark.asyncio
async def test_list_deals_passes_pipeline_id_filter() -> None:
    app = _deal_app()
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals",
                params={"pipeline_id": str(_PIPELINE_ID)},
            )

        assert response.status_code == 200
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["pipeline_id"] == _PIPELINE_ID


@pytest.mark.asyncio
async def test_list_deals_passes_owner_user_id_filter() -> None:
    app = _deal_app()
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)
    owner_id = uuid.uuid7()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals",
                params={"owner_user_id": str(owner_id)},
            )

        assert response.status_code == 200
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["owner_user_id"] == owner_id


@pytest.mark.asyncio
async def test_list_deals_passes_priority_filter() -> None:
    app = _deal_app()
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals",
                params={"priority": "High"},
            )

        assert response.status_code == 200
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["priority"] == "High"


@pytest.mark.asyncio
async def test_list_deals_passes_cursor_and_limit() -> None:
    app = _deal_app()
    fake_cursor = "eyJpZCI6IjEyMyJ9"
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals",
                params={"cursor": fake_cursor, "limit": "5"},
            )

        assert response.status_code == 200
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["cursor"] == fake_cursor
        assert call_kwargs["limit"] == 5


@pytest.mark.asyncio
async def test_list_deals_returns_next_cursor_when_present() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()
    next_cursor_val = "eyJpZCI6IjQ1NiJ9"
    mock_list_out = DealListOut(items=[deal_out], next_cursor=next_cursor_val, total=1)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/deals")

    assert response.status_code == 200
    data = response.json()
    assert data["next_cursor"] == next_cursor_val


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_deal_returns_201() -> None:
    app = _deal_app()
    deal_out = _make_deal_out(name="New Pipeline Deal")

    with patch("app.modules.deal.api.internal.DealService") as MockSvc, patch(
        "app.modules.deal.api.internal.CustomFieldService"
    ) as MockCF:
        instance = AsyncMock()
        instance.create.return_value = deal_out
        MockSvc.return_value = instance
        MockCF.return_value = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/deals",
                json={
                    "pipeline_id": str(_PIPELINE_ID),
                    "stage_id": str(_STAGE_ID),
                    "name": "New Pipeline Deal",
                },
            )

    assert response.status_code == 201


@pytest.mark.asyncio
async def test_create_deal_missing_pipeline_id_returns_422() -> None:
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/deals",
            json={"stage_id": str(_STAGE_ID), "name": "Bad Deal"},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_deal_missing_stage_id_returns_422() -> None:
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/deals",
            json={"pipeline_id": str(_PIPELINE_ID), "name": "Bad Deal"},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_deal_missing_name_returns_422() -> None:
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/deals",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID)},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_deal_empty_name_returns_422() -> None:
    """name has min_length=1 so empty string must be rejected."""
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/deals",
            json={"pipeline_id": str(_PIPELINE_ID), "stage_id": str(_STAGE_ID), "name": ""},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_deal_stage_from_other_pipeline_returns_422() -> None:
    """Service raises 422 when stage does not belong to the given pipeline."""
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.create.side_effect = AppError(
            "E_INVALID_STAGE",
            "stage_id does not belong to the specified pipeline_id",
            status_code=422,
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/deals",
                json={
                    "pipeline_id": str(_PIPELINE_ID),
                    "stage_id": str(uuid.uuid7()),
                    "name": "Cross Pipeline Deal",
                },
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_INVALID_STAGE"


# ---------------------------------------------------------------------------
# Get single
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_deal_returns_200() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.get.return_value = deal_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/deals/{_DEAL_ID}")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_get_deal_not_found_returns_404() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.get.side_effect = AppError("E_NOT_FOUND", "Deal not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/deals/{uuid.uuid7()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_deal_tenancy_isolation() -> None:
    """A deal from workspace A is not visible from workspace B (returns 404)."""
    from app.core.exceptions import AppError

    # Workspace B app — different WS_ID in claims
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

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        # repo.get returns None for workspace B → service raises 404
        instance.get.side_effect = AppError("E_NOT_FOUND", "Deal not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/deals/{_DEAL_ID}")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Update (PATCH)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_deal_returns_200() -> None:
    app = _deal_app()
    deal_out = _make_deal_out(name="Updated Name")

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.update.return_value = (deal_out, [])
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/deals/{_DEAL_ID}",
                json={"name": "Updated Name"},
            )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_update_deal_with_if_match_success() -> None:
    """Valid If-Match header should be forwarded and result in 200."""
    app = _deal_app()
    now = datetime.datetime.now(datetime.timezone.utc)
    deal_out = _make_deal_out(name="Name after If-Match")

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.update.return_value = (deal_out, [])
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/deals/{_DEAL_ID}",
                json={"name": "Name after If-Match"},
                headers={"If-Match": now.isoformat()},
            )

    assert response.status_code == 200
    # Verify the parsed If-Match was forwarded to the service
    call_kwargs = instance.update.call_args.kwargs
    assert call_kwargs["if_match"] is not None


@pytest.mark.asyncio
async def test_update_deal_stale_if_match_returns_409() -> None:
    """Stale If-Match header causes service to raise 409 E_CONFLICT."""
    from app.core.exceptions import AppError

    app = _deal_app()
    stale_ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.update.side_effect = AppError(
            "E_CONFLICT",
            "Deal was modified by another request. Fetch the latest version and retry.",
            status_code=409,
            extra={"current_updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/deals/{_DEAL_ID}",
                json={"name": "Conflict Update"},
                headers={"If-Match": stale_ts.isoformat()},
            )

    assert response.status_code == 409
    data = response.json()
    assert data["error"]["code"] == "E_CONFLICT"
    assert "current_updated_at" in data["error"]


@pytest.mark.asyncio
async def test_update_deal_invalid_if_match_returns_400() -> None:
    """Malformed If-Match header (not ISO datetime) returns 400 E_INVALID_IF_MATCH."""
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"/api/internal/deals/{_DEAL_ID}",
            json={"name": "Some Name"},
            headers={"If-Match": "not-a-datetime"},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_IF_MATCH"


@pytest.mark.asyncio
async def test_update_deal_not_found_returns_404() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.update.side_effect = AppError("E_NOT_FOUND", "Deal not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/deals/{uuid.uuid7()}",
                json={"name": "Ghost"},
            )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_update_deal_tenancy_isolation() -> None:
    """PATCH on a deal from another workspace returns 404."""
    from app.core.exceptions import AppError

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

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.update.side_effect = AppError("E_NOT_FOUND", "Deal not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/deals/{_DEAL_ID}",
                json={"name": "Hijack"},
            )

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_deal_returns_204() -> None:
    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.delete.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/deals/{_DEAL_ID}")

    assert response.status_code == 204


@pytest.mark.asyncio
async def test_delete_deal_not_found_returns_404() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.delete.side_effect = AppError("E_NOT_FOUND", "Deal not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/deals/{uuid.uuid7()}")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Win
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_win_deal_returns_200() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.win.return_value = deal_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
            )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_win_deal_with_close_reason_returns_200() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.win.return_value = deal_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={"close_reason": "Great fit"},
            )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_win_deal_stale_if_match_returns_409() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()
    stale_ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.win.side_effect = AppError(
            "E_CONFLICT",
            "Deal was modified by another request. Fetch the latest version and retry.",
            status_code=409,
            extra={"current_updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
                headers={"If-Match": stale_ts.isoformat()},
            )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_CONFLICT"


@pytest.mark.asyncio
async def test_win_deal_already_terminal_returns_409() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.win.side_effect = AppError(
            "E_DEAL_ALREADY_TERMINAL",
            "This deal is already in a terminal stage (won or lost) and cannot be won/lost again.",
            status_code=409,
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
            )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_DEAL_ALREADY_TERMINAL"


@pytest.mark.asyncio
async def test_win_deal_no_terminal_stage_returns_422() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.win.side_effect = AppError(
            "E_NO_TERMINAL_STAGE",
            "No 'Closed Won' terminal stage found for this pipeline.",
            status_code=422,
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_NO_TERMINAL_STAGE"


# ---------------------------------------------------------------------------
# Lose
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lose_deal_returns_200() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.lose.return_value = deal_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/lose",
                json={"close_reason": "Lost to competitor"},
            )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_lose_deal_missing_close_reason_returns_422() -> None:
    """LoseIn requires close_reason; omitting it should return 422."""
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/internal/deals/{_DEAL_ID}/lose",
            json={},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_lose_deal_empty_close_reason_returns_422() -> None:
    """LoseIn.close_reason has min_length=1; empty string should return 422."""
    app = _deal_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/internal/deals/{_DEAL_ID}/lose",
            json={"close_reason": ""},
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_lose_deal_stale_if_match_returns_409() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()
    stale_ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.lose.side_effect = AppError(
            "E_CONFLICT",
            "Deal was modified by another request. Fetch the latest version and retry.",
            status_code=409,
            extra={"current_updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/lose",
                json={"close_reason": "Budget cut"},
                headers={"If-Match": stale_ts.isoformat()},
            )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_CONFLICT"


@pytest.mark.asyncio
async def test_lose_deal_already_terminal_returns_409() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.lose.side_effect = AppError(
            "E_DEAL_ALREADY_TERMINAL",
            "This deal is already in a terminal stage (won or lost) and cannot be won/lost again.",
            status_code=409,
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/lose",
                json={"close_reason": "Already done"},
            )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_DEAL_ALREADY_TERMINAL"


@pytest.mark.asyncio
async def test_lose_deal_no_terminal_stage_returns_422() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.lose.side_effect = AppError(
            "E_NO_TERMINAL_STAGE",
            "No 'Closed Lost' terminal stage found for this pipeline.",
            status_code=422,
        )
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/lose",
                json={"close_reason": "No budget"},
            )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "E_NO_TERMINAL_STAGE"


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_board_returns_200_with_stages_shape() -> None:
    app = _deal_app()
    deal_out = _make_deal_out()
    stage1_id = uuid.uuid7()
    stage2_id = uuid.uuid7()
    board_out = BoardOut(
        stages=[
            BoardStageOut(
                id=stage1_id,
                name="Discovery",
                color="#94A3B8",
                deals=[deal_out],
                next_cursor=None,
            ),
            BoardStageOut(
                id=stage2_id,
                name="Proposal",
                color=None,
                deals=[],
                next_cursor=None,
            ),
        ]
    )

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.board.return_value = board_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/deals/board")

    assert response.status_code == 200
    data = response.json()
    assert "stages" in data
    assert len(data["stages"]) == 2
    assert data["stages"][0]["name"] == "Discovery"
    assert len(data["stages"][0]["deals"]) == 1
    assert data["stages"][1]["name"] == "Proposal"
    assert len(data["stages"][1]["deals"]) == 0


@pytest.mark.asyncio
async def test_get_board_with_pipeline_id_filter() -> None:
    app = _deal_app()
    board_out = BoardOut(stages=[])

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.board.return_value = board_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals/board",
                params={"pipeline_id": str(_PIPELINE_ID)},
            )

        assert response.status_code == 200
        call_kwargs = instance.board.call_args.kwargs
        assert call_kwargs["pipeline_id"] == _PIPELINE_ID


@pytest.mark.asyncio
async def test_get_board_forbidden_for_empty_roles() -> None:
    app = _deal_app(roles=[])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/deals/board")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_get_board_pipeline_not_found_returns_404() -> None:
    from app.core.exceptions import AppError

    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.board.side_effect = AppError("E_NOT_FOUND", "Pipeline not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/deals/board",
                params={"pipeline_id": str(uuid.uuid7())},
            )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_board_stage_next_cursor_in_response() -> None:
    """Board stages with >50 deals expose next_cursor per stage."""
    app = _deal_app()
    stage_id = uuid.uuid7()
    fake_cursor = "eyJjdXJzb3IiOiJ4eXoifQ=="
    board_out = BoardOut(
        stages=[
            BoardStageOut(
                id=stage_id,
                name="Discovery",
                color=None,
                deals=[],
                next_cursor=fake_cursor,
            ),
        ]
    )

    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.board.return_value = board_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/deals/board")

    assert response.status_code == 200
    data = response.json()
    assert data["stages"][0]["next_cursor"] == fake_cursor


# ---------------------------------------------------------------------------
# Tenancy — list scoping by workspace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_deals_tenancy_workspace_b_sees_empty() -> None:
    """Workspace B's list returns empty even though workspace A has a deal."""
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

    # Service for workspace B returns empty list (RLS filters it out)
    mock_list_out = DealListOut(items=[], next_cursor=None, total=0)
    with patch("app.modules.deal.api.internal.DealService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/deals")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert data["items"] == []
    # Service must have been called with workspace B's ID
    call_kwargs = instance.list.call_args.kwargs
    assert call_kwargs["workspace_id"] == ws_b_id


# ---------------------------------------------------------------------------
# Search index enqueue — post-commit wiring (T4 STORY-053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_deal_enqueues_search_upsert() -> None:
    """create_deal calls enqueue_search_index('deal', deal.id, ws, 'upsert') after commit."""
    app = _deal_app()
    deal_id = uuid.uuid7()
    deal_out = _make_deal_out(id=deal_id)

    with patch("app.modules.deal.api.internal.DealService") as MockSvc, patch(
        "app.modules.deal.api.internal.CustomFieldService"
    ) as MockCF, patch(
        "app.modules.deal.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        # MagicMock treats 'name' as a special constructor arg; set it after construction.
        mock_model = MagicMock(spec=object)
        mock_model.id = deal_id
        mock_model.name = "Search Deal"
        instance.create.return_value = mock_model
        # model_validate must succeed: return the pre-built DealOut
        with patch("app.modules.deal.api.internal.DealOut") as MockDO:
            MockDO.model_validate.return_value = deal_out
            MockSvc.return_value = instance
            MockCF.return_value = AsyncMock()

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/api/internal/deals",
                    json={
                        "pipeline_id": str(_PIPELINE_ID),
                        "stage_id": str(_STAGE_ID),
                        "name": "Search Deal",
                    },
                )

    assert response.status_code == 201
    mock_enqueue.assert_called_once_with("deal", deal_id, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_delete_deal_enqueues_search_delete() -> None:
    """delete_deal calls enqueue_search_index('deal', deal_id, ws, 'delete') after commit."""
    app = _deal_app()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc, patch(
        "app.modules.deal.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.delete.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/deals/{_DEAL_ID}")

    assert response.status_code == 204
    mock_enqueue.assert_called_once_with("deal", _DEAL_ID, _WS_ID, "delete")


@pytest.mark.asyncio
async def test_win_deal_enqueues_search_upsert() -> None:
    """win_deal calls enqueue_search_index('deal', deal_id, ws, 'upsert') after commit."""
    app = _deal_app()
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc, patch(
        "app.modules.deal.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.win.return_value = deal_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/win",
                json={},
            )

    assert response.status_code == 200
    mock_enqueue.assert_called_once_with("deal", _DEAL_ID, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_lose_deal_enqueues_search_upsert() -> None:
    """lose_deal calls enqueue_search_index('deal', deal_id, ws, 'upsert') after commit."""
    app = _deal_app()
    deal_out = _make_deal_out()

    with patch("app.modules.deal.api.internal.DealService") as MockSvc, patch(
        "app.modules.deal.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.lose.return_value = deal_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/internal/deals/{_DEAL_ID}/lose",
                json={"close_reason": "Budget cut"},
            )

    assert response.status_code == 200
    mock_enqueue.assert_called_once_with("deal", _DEAL_ID, _WS_ID, "upsert")
