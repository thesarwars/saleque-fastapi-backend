from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.core.name_utils import split_full_name
from app.modules.auth.models import User
from app.modules.lead.schemas import (
    BulkActionOut,
    BulkResultItem,
    ConvertToDealOut,
    LeadImportOut,
    LeadImportRowResult,
    LeadListOut,
    LeadOut,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_LEAD_ID = uuid.uuid7()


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


def _make_lead_out(**overrides) -> LeadOut:
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc)
    full_name = overrides.get("full_name", "Alice Smith")
    first_name, last_name = split_full_name(full_name)
    return LeadOut(
        id=overrides.get("id", _LEAD_ID),
        organization_id=_ORG_ID,
        workspace_id=_WS_ID,
        owner_user_id=_USER_ID,
        first_name=overrides.get("first_name", first_name),
        last_name=overrides.get("last_name", last_name),
        full_name=full_name,
        status=overrides.get("status", "Natural"),
        currency="USD",
        created_at=now,
        updated_at=now,
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _lead_app(roles: list[str] | None = None):
    """Create app with auth dependencies mocked to avoid JWT/DB."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_leads_returns_200() -> None:
    app = _lead_app()
    lead_out = _make_lead_out()
    mock_list_out = LeadListOut(items=[lead_out], next_cursor=None, total=1)

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/leads")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["full_name"] == "Alice Smith"


@pytest.mark.asyncio
async def test_list_leads_passes_filters() -> None:
    app = _lead_app()
    mock_list_out = LeadListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/leads",
                params={"status": "Hot", "q": "alice", "limit": "10"},
            )

        assert response.status_code == 200
        instance.list.assert_awaited_once()
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["status"] == "Hot"
        assert call_kwargs["q"] == "alice"
        assert call_kwargs["limit"] == 10


@pytest.mark.asyncio
async def test_list_leads_defaults_sort_to_updated_at() -> None:
    app = _lead_app()
    mock_list_out = LeadListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/leads")

        assert response.status_code == 200
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["sort"] == "updated_at"


@pytest.mark.asyncio
async def test_list_leads_passes_sort() -> None:
    app = _lead_app()
    mock_list_out = LeadListOut(items=[], next_cursor=None, total=0)

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.list.return_value = mock_list_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/leads", params={"sort": "deal_potential"}
            )

        assert response.status_code == 200
        call_kwargs = instance.list.call_args.kwargs
        assert call_kwargs["sort"] == "deal_potential"


@pytest.mark.asyncio
async def test_list_leads_rejects_invalid_sort() -> None:
    app = _lead_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/leads", params={"sort": "bogus"})

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_list_leads_forbidden_without_permission() -> None:
    app = _lead_app(roles=["viewer"])
    # viewer has read:lead:workspace, so it's allowed — test with empty role
    app2 = _lead_app(roles=[])

    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
        response = await client.get("/api/internal/leads")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_lead_returns_201() -> None:
    app = _lead_app()
    lead_out = _make_lead_out(full_name="Bob Jones")

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc, patch(
        "app.modules.lead.api.internal.CustomFieldService"
    ) as MockCF:
        instance = AsyncMock()
        instance.create.return_value = MagicMock(**lead_out.model_dump())
        MockSvc.return_value = instance
        MockCF.return_value = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads",
                json={"first_name": "Bob", "last_name": "Jones", "status": "Natural"},
            )

    assert response.status_code == 201


@pytest.mark.asyncio
async def test_create_lead_forbidden_for_viewer() -> None:
    app = _lead_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/leads",
            json={"first_name": "Bob", "last_name": "Jones"},
        )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Get single
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_lead_returns_200() -> None:
    app = _lead_app()
    lead_out = _make_lead_out()

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.get.return_value = MagicMock(**lead_out.model_dump())
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/leads/{_LEAD_ID}")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_get_lead_not_found() -> None:
    from app.core.exceptions import AppError

    app = _lead_app()

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.get.side_effect = AppError("E_NOT_FOUND", "Lead not found", status_code=404)
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/leads/{uuid.uuid7()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_lead_returns_200() -> None:
    app = _lead_app()
    lead_out = _make_lead_out(status="Hot")

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        mock_lead = MagicMock(**lead_out.model_dump())
        instance.update.return_value = mock_lead
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/internal/leads/{_LEAD_ID}",
                json={"status": "Hot"},
            )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_update_lead_forbidden_for_viewer() -> None:
    app = _lead_app(roles=["viewer"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"/api/internal/leads/{_LEAD_ID}",
            json={"status": "Hot"},
        )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_lead_returns_204() -> None:
    app = _lead_app()

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.delete.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/leads/{_LEAD_ID}")

    assert response.status_code == 204


@pytest.mark.asyncio
async def test_delete_lead_forbidden_for_member() -> None:
    # member only has delete:lead:own, not delete:lead:workspace
    app = _lead_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/internal/leads/{_LEAD_ID}")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Bulk — delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_delete_returns_200() -> None:
    app = _lead_app(roles=["admin"])
    ids = [uuid.uuid7(), uuid.uuid7()]
    bulk_out = BulkActionOut(
        results=[BulkResultItem(id=i, ok=True) for i in ids],
        succeeded=2,
        failed=0,
    )

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.bulk_delete.return_value = bulk_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/bulk",
                json={"action": "delete", "ids": [str(i) for i in ids]},
            )

    assert response.status_code == 200
    data = response.json()
    assert data["succeeded"] == 2
    assert data["failed"] == 0


@pytest.mark.asyncio
async def test_bulk_delete_forbidden_without_delete_permission() -> None:
    # member has read:lead:workspace but not delete:lead:workspace
    app = _lead_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/leads/bulk",
            json={"action": "delete", "ids": [str(uuid.uuid7())]},
        )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Bulk — assign_owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_assign_owner_returns_200() -> None:
    app = _lead_app(roles=["admin"])
    ids = [uuid.uuid7()]
    new_owner = uuid.uuid7()
    bulk_out = BulkActionOut(
        results=[BulkResultItem(id=ids[0], ok=True)],
        succeeded=1,
        failed=0,
    )

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.bulk_assign_owner.return_value = bulk_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/bulk",
                json={
                    "action": "assign_owner",
                    "ids": [str(ids[0])],
                    "owner_user_id": str(new_owner),
                },
            )

    assert response.status_code == 200
    assert response.json()["succeeded"] == 1


@pytest.mark.asyncio
async def test_bulk_assign_owner_missing_owner_user_id_returns_422() -> None:
    app = _lead_app(roles=["admin"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/leads/bulk",
            json={"action": "assign_owner", "ids": [str(uuid.uuid7())]},
        )

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Bulk — export CSV
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_export_returns_csv() -> None:
    app = _lead_app(roles=["admin"])
    ids = [uuid.uuid7()]
    csv_body = "id,full_name\n" + f"{ids[0]},Alice\n"

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.export_csv.return_value = csv_body
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/bulk",
                json={"action": "export", "ids": [str(ids[0])]},
            )

    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert "leads.csv" in response.headers.get("content-disposition", "")


# ---------------------------------------------------------------------------
# Convert to deal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_convert_to_deal_returns_prefill() -> None:
    app = _lead_app()
    prefill = {
        "full_name": "Alice Smith",
        "email": "alice@example.com",
        "linked_lead_id": str(_LEAD_ID),
    }

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc:
        instance = AsyncMock()
        instance.convert_to_deal.return_value = prefill
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/leads/{_LEAD_ID}/convert-to-deal")

    assert response.status_code == 200
    data = response.json()
    assert data["prefill"]["linked_lead_id"] == str(_LEAD_ID)


# ---------------------------------------------------------------------------
# Search index enqueue — post-commit wiring (T4 STORY-053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_lead_enqueues_search_upsert() -> None:
    """create_lead must call enqueue_search_index('lead', lead.id, ws, 'upsert') after commit."""
    app = _lead_app()
    lead_id = uuid.uuid7()
    lead_out = _make_lead_out(id=lead_id)

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc, patch(
        "app.modules.lead.api.internal.CustomFieldService"
    ) as MockCF, patch(
        "app.modules.lead.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        mock_model = MagicMock(**lead_out.model_dump())
        mock_model.id = lead_id
        instance.create.return_value = mock_model
        MockSvc.return_value = instance
        MockCF.return_value = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads",
                json={"first_name": "Bob", "last_name": "Jones", "status": "Natural"},
            )

    assert response.status_code == 201
    mock_enqueue.assert_called_once_with("lead", lead_id, _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_delete_lead_enqueues_search_delete() -> None:
    """delete_lead must call enqueue_search_index('lead', lead_id, ws, 'delete') after commit."""
    app = _lead_app()

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc, patch(
        "app.modules.lead.api.internal.enqueue_search_index"
    ) as mock_enqueue:
        instance = AsyncMock()
        instance.delete.return_value = None
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"/api/internal/leads/{_LEAD_ID}")

    assert response.status_code == 204
    mock_enqueue.assert_called_once_with("lead", _LEAD_ID, _WS_ID, "delete")


@pytest.mark.asyncio
async def test_bulk_delete_lead_enqueues_search_bulk_delete() -> None:
    """bulk_leads delete must call enqueue_search_index_bulk with op='delete' after commit."""
    app = _lead_app(roles=["admin"])
    ids = [uuid.uuid7(), uuid.uuid7()]
    bulk_out = BulkActionOut(
        results=[BulkResultItem(id=i, ok=True) for i in ids],
        succeeded=2,
        failed=0,
    )

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc, patch(
        "app.modules.lead.api.internal.enqueue_search_index_bulk"
    ) as mock_bulk:
        instance = AsyncMock()
        instance.bulk_delete.return_value = bulk_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/bulk",
                json={"action": "delete", "ids": [str(i) for i in ids]},
            )

    assert response.status_code == 200
    mock_bulk.assert_called_once_with(ids, "lead", _WS_ID, "delete")


@pytest.mark.asyncio
async def test_bulk_assign_owner_lead_enqueues_search_bulk_upsert() -> None:
    """bulk_leads assign_owner must call enqueue_search_index_bulk with op='upsert'."""
    app = _lead_app(roles=["admin"])
    ids = [uuid.uuid7()]
    new_owner = uuid.uuid7()
    bulk_out = BulkActionOut(
        results=[BulkResultItem(id=ids[0], ok=True)],
        succeeded=1,
        failed=0,
    )

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc, patch(
        "app.modules.lead.api.internal.enqueue_search_index_bulk"
    ) as mock_bulk:
        instance = AsyncMock()
        instance.bulk_assign_owner.return_value = bulk_out
        MockSvc.return_value = instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/bulk",
                json={
                    "action": "assign_owner",
                    "ids": [str(ids[0])],
                    "owner_user_id": str(new_owner),
                },
            )

    assert response.status_code == 200
    mock_bulk.assert_called_once_with(ids, "lead", _WS_ID, "upsert")


@pytest.mark.asyncio
async def test_import_leads_enqueues_search_bulk_upsert() -> None:
    """import_leads must call enqueue_search_index_bulk with created lead ids after commit."""
    import io

    app = _lead_app()
    created_id = uuid.uuid7()
    import_result = LeadImportOut(
        imported=1,
        failed=0,
        total=1,
        results=[LeadImportRowResult(row=1, full_name="Alice", ok=True, id=created_id)],
    )

    with patch("app.modules.lead.api.internal.LeadService") as MockSvc, patch(
        "app.modules.lead.api.internal.enqueue_search_index_bulk"
    ) as mock_bulk:
        instance = AsyncMock()
        instance.import_csv.return_value = import_result
        MockSvc.return_value = instance

        csv_bytes = b"full_name\nAlice\n"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/import",
                files={"file": ("leads.csv", io.BytesIO(csv_bytes), "text/csv")},
            )

    assert response.status_code == 200
    mock_bulk.assert_called_once_with([created_id], "lead", _WS_ID, "upsert")
