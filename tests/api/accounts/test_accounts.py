"""API-layer tests for the Account module — search enqueue wiring (T4 STORY-053).

Mirrors the pattern from tests/api/leads/test_leads.py. All DB/service deps
are mocked; we assert that enqueue_search_index / enqueue_search_index_bulk
are called with the correct arguments after the session commit.
"""
from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.account.schemas import (
    AccountOut,
    BulkActionOut,
    BulkResultItem,
)
from app.modules.auth.models import User
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_ACCOUNT_ID = uuid.uuid7()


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


def _make_account_out(**overrides) -> AccountOut:
    now = datetime.datetime.now(datetime.UTC)
    return AccountOut(
        id=overrides.get("id", _ACCOUNT_ID),
        organization_id=_ORG_ID,
        workspace_id=_WS_ID,
        owner_user_id=_USER_ID,
        name=overrides.get("name", "Acme Corp"),
        status=overrides.get("status", "active"),
        created_at=now,
        updated_at=now,
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    yield session


def _account_app(roles: list[str] | None = None):
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# Search index enqueue — post-commit wiring (T4 STORY-053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_account_enqueues_search_upsert() -> None:
    """create_account calls enqueue_search_index('account', account.id, ws, 'upsert')."""
    app = _account_app()
    account_id = uuid.uuid7()
    account_out = _make_account_out(id=account_id)

    with patch("app.modules.account.api.internal.AccountService") as MockSvc, patch(
        "app.modules.account.api.internal.CustomFieldService"
    ) as MockCF, patch(
        "app.modules.account.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        # MagicMock treats 'name' as a special constructor arg; set it after construction.
        mock_model = MagicMock(spec=object)
        mock_model.id = account_id
        mock_model.name = "Acme Corp"
        instance.create.return_value = mock_model
        # model_validate must succeed: return the pre-built AccountOut
        with patch("app.modules.account.api.internal.AccountOut") as MockAO:
            MockAO.model_validate.return_value = account_out
            MockSvc.return_value = instance
            MockCF.return_value = AsyncMock()

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/api/internal/accounts",
                    json={"name": "Acme Corp"},
                )

    assert response.status_code == 201
    mock_enqueue.assert_called_once_with("account", account_id, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_update_account_enqueues_search_upsert() -> None:
    """update_account calls enqueue_search_index('account', account_id, ws, 'upsert')."""
    app = _account_app()
    account_out = _make_account_out()

    with patch("app.modules.account.api.internal.AccountService") as MockSvc, patch(
        "app.modules.account.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        mock_model = MagicMock(spec=object)
        mock_model.id = _ACCOUNT_ID
        mock_model.name = "Updated Corp"
        instance.update.return_value = mock_model
        # model_validate must succeed: return the pre-built AccountOut
        with patch("app.modules.account.api.internal.AccountOut") as MockAO:
            MockAO.model_validate.return_value = account_out
            MockSvc.return_value = instance

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.patch(
                    f"/api/internal/accounts/{_ACCOUNT_ID}",
                    json={"name": "Updated Corp"},
                )

    assert response.status_code == 200
    mock_enqueue.assert_called_once_with("account", _ACCOUNT_ID, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_delete_account_enqueues_search_delete() -> None:
    """delete_account calls enqueue_search_index('account', account_id, ws, 'delete')."""
    app = _account_app()

    with patch("app.modules.account.api.internal.AccountService") as MockSvc, patch(
        "app.modules.account.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.delete.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/accounts/{_ACCOUNT_ID}")

    assert response.status_code == 204
    mock_enqueue.assert_called_once_with("account", _ACCOUNT_ID, _WS_ID, "delete")


@pytest.mark.asyncio
async def test_bulk_delete_account_enqueues_search_bulk_delete() -> None:
    """bulk_accounts delete calls enqueue_search_index_bulk with op='delete'."""
    app = _account_app(roles=["admin"])
    ids = [uuid.uuid7(), uuid.uuid7()]
    bulk_out = BulkActionOut(
        results=[BulkResultItem(id=i, ok=True) for i in ids],
        succeeded=2,
        failed=0,
    )

    with patch("app.modules.account.api.internal.AccountService") as MockSvc, patch(
        "app.modules.account.api.internal.enqueue_search_index_bulk"
    ) as mock_bulk:
        instance = AsyncMock()
        instance.bulk_delete.return_value = bulk_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/accounts/bulk",
                json={"action": "delete", "ids": [str(i) for i in ids]},
            )

    assert response.status_code == 200
    mock_bulk.assert_called_once_with(ids, "account", _WS_ID, "delete")


@pytest.mark.asyncio
async def test_bulk_assign_owner_account_enqueues_search_bulk_upsert() -> None:
    """bulk_accounts assign_owner calls enqueue_search_index_bulk with op='upsert'."""
    app = _account_app(roles=["admin"])
    ids = [uuid.uuid7()]
    new_owner = uuid.uuid7()
    bulk_out = BulkActionOut(
        results=[BulkResultItem(id=ids[0], ok=True)],
        succeeded=1,
        failed=0,
    )

    with patch("app.modules.account.api.internal.AccountService") as MockSvc, patch(
        "app.modules.account.api.internal.enqueue_search_index_bulk"
    ) as mock_bulk:
        instance = AsyncMock()
        instance.bulk_assign_owner.return_value = bulk_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/accounts/bulk",
                json={
                    "action": "assign_owner",
                    "ids": [str(ids[0])],
                    "owner_user_id": str(new_owner),
                },
            )

    assert response.status_code == 200
    mock_bulk.assert_called_once_with(ids, "account", _WS_ID, "upsert")
