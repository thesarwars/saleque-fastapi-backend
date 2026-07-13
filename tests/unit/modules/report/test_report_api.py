"""Endpoint tests for the report API — EPIC-21, STORY-074 T7.

Test inventory
--------------
 1.  test_all_routes_registered          — all 6 routes are in the app route table.
 2.  test_list_reports_200               — GET /reports returns 200 + ReportListOut shape.
 3.  test_create_report_201              — POST /reports returns 201 + ReportOut shape.
 4.  test_get_report_200                 — GET /reports/{id} returns 200 + ReportOut.
 5.  test_get_report_404                 — GET /reports/{id} non-existent → 404.
 6.  test_update_report_200              — PATCH /reports/{id} returns 200 + updated name.
 7.  test_update_report_404              — PATCH /reports/{id} non-existent → 404.
 8.  test_delete_report_204              — DELETE /reports/{id} returns 204 (no body).
 9.  test_delete_report_404              — DELETE /reports/{id} non-existent → 404.
10.  test_run_report_200_json            — POST /reports/{id}/run returns 200 + JSON rows.
11.  test_run_report_csv_format          — POST /reports/{id}/run?format=csv → text/csv.
12.  test_run_report_404                 — POST /reports/{id}/run non-existent → 404.
13.  test_create_report_403_viewer       — viewer role (no create:report:own) → 403.
13b. test_create_report_403_member_requests_workspace_visibility
                                         — member (create:report:own only) requesting
                                           visibility="workspace" on create → 403.
13c. test_create_report_201_manager_requests_workspace_visibility
                                         — manager (manage:report:workspace) may
                                           create directly as workspace-visible → 201.
13d. test_create_report_201_member_private_unaffected
                                         — member creating a private report is unaffected
                                           by the workspace-visibility guard → 201.
14.  test_update_report_403_member       — member role (no manage:report:workspace) → 403.
15.  test_delete_report_403_member       — member role (no manage:report:workspace) → 403.
16.  test_list_reports_401_no_auth       — unauthenticated request → 401.

Approach: dependency_overrides replace auth/DB/Redis; ReportService patched
to avoid any real DB or network calls.  UUIDs are always uuid.uuid7() per
project convention.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI  # noqa: F401
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.core.dependencies import get_access_claims, get_current_user, get_db, get_redis_dep
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.report.schemas import ReportRunOut
from app.core.schemas import AggRow, AggTotals

# ---------------------------------------------------------------------------
# Shared UUIDs (UUIDv7 per project convention)
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_REPORT_ID = uuid.uuid7()

_BASE_URL = "/api/internal/reports"
_NOW = datetime.datetime(2026, 6, 30, 12, 0, tzinfo=datetime.UTC)


# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    u.full_name = "Sarwar Alam"
    return u


def _make_claims(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(workspace_id or _WS_ID),
        roles=["admin"] if roles is None else roles,
        jti=str(uuid.uuid7()),
    )


def _make_report_stub(
    report_id: uuid.UUID | None = None,
    name: str = "Test Report",
    visibility: str = "private",
) -> MagicMock:
    """Stub that satisfies ReportOut.model_validate(r) with from_attributes=True."""
    r = MagicMock()
    r.id = report_id or _REPORT_ID
    r.workspace_id = _WS_ID
    r.organization_id = _ORG_ID
    r.owner_user_id = _USER_ID
    r.name = name
    r.definition = {"kind": "deal", "dimensions": ["owner"], "measures": ["count"]}
    r.visibility = visibility
    r.created_at = _NOW
    r.updated_at = _NOW
    r.deleted_at = None
    return r


def _make_run_out() -> ReportRunOut:
    """Return a minimal but valid ReportRunOut."""
    return ReportRunOut(
        rows=[
            AggRow(dimension_values={"owner": "Alice"}, measure_values={"count": 5}),
        ],
        totals=AggTotals(totals={"count": 5}),
        chart_config={},
    )


def _make_null_redis() -> AsyncMock:
    """Redis mock that always misses cache (get → None)."""
    r = AsyncMock(spec=Redis)
    r.get = AsyncMock(return_value=None)
    r.setex = AsyncMock(return_value=True)
    return r


async def _mock_get_db() -> Any:
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app(
    roles: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
    redis_mock: AsyncMock | None = None,
) -> FastAPI:
    """Build a test FastAPI app with auth / DB / Redis overridden."""
    app = create_app()
    user = _make_user()
    claims = _make_claims(roles=roles, workspace_id=workspace_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    if redis_mock is not None:
        app.dependency_overrides[get_redis_dep] = lambda: redis_mock
    return app


def _make_app_with_redis(
    roles: list[str] | None = None,
) -> tuple[FastAPI, AsyncMock]:
    """Return (app, redis_mock) with Redis always overridden."""
    redis_mock = _make_null_redis()
    return _make_app(roles=roles, redis_mock=redis_mock), redis_mock


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_all_routes_registered() -> None:
    """All 6 planned report routes must be in the app route table."""
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    expected = [
        ("/api/internal/reports", frozenset({"GET"})),
        ("/api/internal/reports", frozenset({"POST"})),
        ("/api/internal/reports/{report_id}", frozenset({"GET"})),
        ("/api/internal/reports/{report_id}", frozenset({"PATCH"})),
        ("/api/internal/reports/{report_id}", frozenset({"DELETE"})),
        ("/api/internal/reports/{report_id}/run", frozenset({"POST"})),
    ]
    for path, methods in expected:
        assert (path, methods) in route_set, (
            f"Route {list(methods)[0]} {path} is not registered in the app"
        )


# ---------------------------------------------------------------------------
# 2. List reports — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_reports_200() -> None:
    """GET /reports returns 200 with items array and total."""
    stub = _make_report_stub()
    app = _make_app()

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.list_reports = AsyncMock(return_value=([stub], 1))
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(_BASE_URL)

    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert "total" in data
    assert data["total"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["name"] == "Test Report"
    assert data["items"][0]["visibility"] == "private"


# ---------------------------------------------------------------------------
# 3. Create report — 201 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_report_201() -> None:
    """POST /reports returns 201 with the created report."""
    stub = _make_report_stub(name="New Report", visibility="workspace")
    app = _make_app()

    create_payload = {
        "name": "New Report",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
        "visibility": "workspace",
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=create_payload)

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "New Report"
    assert data["visibility"] == "workspace"
    assert "id" in data
    assert "workspace_id" in data
    assert "owner_user_id" in data
    assert "definition" in data
    assert "created_at" in data
    assert "updated_at" in data


# ---------------------------------------------------------------------------
# 3b. Create report — optional name: omitted / blank → auto-generated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_report_no_name_field_forwards_none() -> None:
    """POST /reports with no "name" key at all → 201; ReportCreate.name is
    optional, so the service receives name=None and (per the service's own
    contract, exercised in test_report_t6.py) is responsible for generating
    an authoritative fallback name.  Here we assert the wiring: the route
    forwards name=None and echoes back whatever the (stubbed) service
    produced — the generated pattern for this workspace/kind/date/
    visibility, computed with the same pure build_report_name() used by the
    service so the assertion is not just tautological.
    """
    from app.modules.report.naming import build_report_name

    expected_name = build_report_name(
        workspace_name="Acme Sales",
        kind="deal",
        date_from=None,
        date_to=None,
        visibility="workspace",
        owner_name="Sarwar Alam",
    )
    stub = _make_report_stub(name=expected_name, visibility="workspace")
    app = _make_app()

    create_payload: dict[str, Any] = {
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
        "visibility": "workspace",
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=create_payload)

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == expected_name

    # The route must forward name=None (no key present) to the service.
    _, call_kwargs = svc_instance.create_report.call_args
    assert call_kwargs["name"] is None
    # The route must also forward the current user's display name so the
    # service can build a private-visibility fallback name if needed.
    assert call_kwargs["owner_name"] == "Sarwar Alam"


@pytest.mark.asyncio
async def test_create_report_null_name_forwards_none() -> None:
    """POST /reports with "name": null → 201; forwarded to the service as None."""
    stub = _make_report_stub(name="Auto Generated Name")
    app = _make_app()

    create_payload = {
        "name": None,
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=create_payload)

    assert response.status_code == 201
    _, call_kwargs = svc_instance.create_report.call_args
    assert call_kwargs["name"] is None


@pytest.mark.asyncio
async def test_create_report_blank_name_forwarded_unchanged_for_service_to_resolve() -> None:
    """POST /reports with "name": "   " (blank) → 201; the route does not
    strip/inspect the value itself — it forwards it as-is and the service
    layer (per its own contract) treats blank as "auto-generate"."""
    stub = _make_report_stub(name="Acme Sales — Deals (All time)")
    app = _make_app()

    create_payload = {
        "name": "   ",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=create_payload)

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "Acme Sales — Deals (All time)"
    _, call_kwargs = svc_instance.create_report.call_args
    assert call_kwargs["name"] == "   "


@pytest.mark.asyncio
async def test_create_report_provided_name_kept_verbatim() -> None:
    """POST /reports with a non-blank name → the exact name is forwarded and
    echoed back (not overwritten by auto-generation)."""
    stub = _make_report_stub(name="My Handpicked Name")
    app = _make_app()

    create_payload = {
        "name": "My Handpicked Name",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=create_payload)

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "My Handpicked Name"
    _, call_kwargs = svc_instance.create_report.call_args
    assert call_kwargs["name"] == "My Handpicked Name"


# ---------------------------------------------------------------------------
# 4. Get report — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_report_200() -> None:
    """GET /reports/{id} returns 200 with the report."""
    stub = _make_report_stub()
    app = _make_app()

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/{_REPORT_ID}")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == str(_REPORT_ID)
    assert data["name"] == "Test Report"


# ---------------------------------------------------------------------------
# 5. Get report — 404 not found
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_report_404() -> None:
    """GET /reports/{id} for a non-existent report returns 404."""
    app = _make_app()

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_report = AsyncMock(
            side_effect=AppError("E_NOT_FOUND", "Report not found", status_code=404)
        )
        MockSvc.return_value = svc_instance

        missing_id = uuid.uuid7()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/{missing_id}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# 6. Update report — 200 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_report_200() -> None:
    """PATCH /reports/{id} returns 200 with the updated report."""
    stub = _make_report_stub(name="Renamed Report")
    app = _make_app(roles=["admin"])

    update_payload = {"name": "Renamed Report"}

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.update_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(f"{_BASE_URL}/{_REPORT_ID}", json=update_payload)

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Renamed Report"


# ---------------------------------------------------------------------------
# 7. Update report — 404 not found
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_report_404() -> None:
    """PATCH /reports/{id} for a non-existent report returns 404."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.update_report = AsyncMock(
            side_effect=AppError("E_NOT_FOUND", "Report not found", status_code=404)
        )
        MockSvc.return_value = svc_instance

        missing_id = uuid.uuid7()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"{_BASE_URL}/{missing_id}", json={"name": "New Name"}
            )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# 8. Delete report — 204 happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_report_204() -> None:
    """DELETE /reports/{id} returns 204 with no response body."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.delete_report = AsyncMock(return_value=None)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"{_BASE_URL}/{_REPORT_ID}")

    assert response.status_code == 204
    assert response.content == b""


# ---------------------------------------------------------------------------
# 9. Delete report — 404 not found
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_report_404() -> None:
    """DELETE /reports/{id} for a non-existent report returns 404."""
    app = _make_app(roles=["admin"])

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.delete_report = AsyncMock(
            side_effect=AppError("E_NOT_FOUND", "Report not found", status_code=404)
        )
        MockSvc.return_value = svc_instance

        missing_id = uuid.uuid7()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(f"{_BASE_URL}/{missing_id}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# 10. Run report — 200 JSON happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_report_200_json() -> None:
    """POST /reports/{id}/run returns 200 with ReportRunOut shape."""
    stub_report = _make_report_stub()
    run_out = _make_run_out()
    redis_mock = _make_null_redis()
    app = _make_app(redis_mock=redis_mock)

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_report = AsyncMock(return_value=stub_report)
        svc_instance.run = AsyncMock(return_value=run_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/{_REPORT_ID}/run")

    assert response.status_code == 200
    data = response.json()
    assert "rows" in data
    assert "totals" in data
    assert "chart_config" in data
    assert len(data["rows"]) == 1
    assert data["rows"][0]["dimension_values"]["owner"] == "Alice"
    assert data["totals"]["totals"]["count"] == 5


# ---------------------------------------------------------------------------
# 11. Run report — CSV format
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_report_csv_format() -> None:
    """POST /reports/{id}/run?format=csv returns text/csv with Content-Disposition."""
    stub_report = _make_report_stub()
    run_out = _make_run_out()
    redis_mock = _make_null_redis()
    csv_bytes = b"owner,count\nAlice,5\n,5\n"
    app = _make_app(redis_mock=redis_mock)

    with (
        patch("app.modules.report.api.internal.ReportService") as MockSvc,
        patch("app.modules.report.api.internal.render_report_csv", return_value=csv_bytes),
    ):
        svc_instance = AsyncMock()
        svc_instance.get_report = AsyncMock(return_value=stub_report)
        svc_instance.run = AsyncMock(return_value=run_out)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"{_BASE_URL}/{_REPORT_ID}/run", params={"format": "csv"}
            )

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert f"report-{_REPORT_ID}.csv" in response.headers["content-disposition"]
    assert response.content == csv_bytes


# ---------------------------------------------------------------------------
# 12. Run report — 404 when report not found
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_report_404() -> None:
    """POST /reports/{id}/run for a non-existent report returns 404."""
    redis_mock = _make_null_redis()
    app = _make_app(redis_mock=redis_mock)

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.get_report = AsyncMock(
            side_effect=AppError("E_NOT_FOUND", "Report not found", status_code=404)
        )
        MockSvc.return_value = svc_instance

        missing_id = uuid.uuid7()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"{_BASE_URL}/{missing_id}/run")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# 13. Permission: 403 for viewer on create (lacks create:report:own)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_report_403_viewer() -> None:
    """viewer role does not have create:report:own — must receive 403."""
    app = _make_app(roles=["viewer"])

    payload = {
        "name": "Viewer Report",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(_BASE_URL, json=payload)

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 13b. Permission model: create:report:own cannot publish workspace-visible
#      reports (schemas/reports.md — "always starts as private"; publishing
#      requires manage:report:workspace).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_report_403_member_requests_workspace_visibility() -> None:
    """member has create:report:own but not manage:report:workspace — an
    explicit visibility="workspace" request on create must be rejected with
    403, not silently persisted as workspace-visible."""
    app = _make_app(roles=["member"])

    payload = {
        "name": "Member Report",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
        "visibility": "workspace",
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=payload)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "E_PERM_DENIED"
    # The service must never be reached — the guard fires before create_report().
    svc_instance.create_report.assert_not_called()


@pytest.mark.asyncio
async def test_create_report_201_manager_requests_workspace_visibility() -> None:
    """manager holds manage:report:workspace — creating directly with
    visibility="workspace" is allowed (publish-on-create)."""
    stub = _make_report_stub(name="Manager Report", visibility="workspace")
    app = _make_app(roles=["manager"])

    payload = {
        "name": "Manager Report",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
        "visibility": "workspace",
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["visibility"] == "workspace"
    _, call_kwargs = svc_instance.create_report.call_args
    assert call_kwargs["visibility"] == "workspace"


@pytest.mark.asyncio
async def test_create_report_201_member_private_unaffected() -> None:
    """member creating a private report (the default / own visibility) is
    unaffected by the workspace-visibility guard."""
    stub = _make_report_stub(name="Member Private Report", visibility="private")
    app = _make_app(roles=["member"])

    payload = {
        "name": "Member Private Report",
        "definition": {
            "kind": "deal",
            "dimensions": ["owner"],
            "measures": ["count"],
        },
        "visibility": "private",
    }

    with patch("app.modules.report.api.internal.ReportService") as MockSvc:
        svc_instance = AsyncMock()
        svc_instance.create_report = AsyncMock(return_value=stub)
        MockSvc.return_value = svc_instance

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(_BASE_URL, json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["visibility"] == "private"
    _, call_kwargs = svc_instance.create_report.call_args
    assert call_kwargs["visibility"] == "private"


# ---------------------------------------------------------------------------
# 14. Permission: 403 for member on update (lacks manage:report:workspace)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_report_403_member() -> None:
    """member role does not have manage:report:workspace — must receive 403 on PATCH."""
    app = _make_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"{_BASE_URL}/{_REPORT_ID}", json={"name": "Not Allowed"}
        )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 15. Permission: 403 for member on delete (lacks manage:report:workspace)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_report_403_member() -> None:
    """member role does not have manage:report:workspace — must receive 403 on DELETE."""
    app = _make_app(roles=["member"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"{_BASE_URL}/{_REPORT_ID}")

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 16. Auth guard: 401 without authentication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_reports_401_no_auth() -> None:
    """Unauthenticated request (no auth override) must receive 401."""
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    # No get_current_user / get_access_claims override → real guard fires → 401

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_BASE_URL)

    assert response.status_code == 401
