"""Endpoint tests for the csvio API — EPIC-18, STORY-067/068.

Strategy
--------
All auth dependencies are overridden via FastAPI's dependency_overrides.
The DB dependency yields an AsyncMock so no real DB is needed for unit tests.
Celery .delay() is patched to avoid requiring a broker.
Storage is patched or uses a real local storage temp dir for the /download test.

Test inventory
--------------
1. test_post_export_returns_202         — POST /leads/export returns 202 + job_id.
2. test_post_export_unknown_type_422    — POST /unknown/export returns 422.
3. test_import_preview_returns_preview  — POST /leads/import/preview returns columns+sample+mappings+token.
4. test_import_run_returns_202          — POST /leads/import/run returns 202 + job_id.
5. test_import_run_bad_token_403        — upload_token from wrong workspace → 403.
6. test_get_job_download_url_populated  — GET /jobs/{id} with completed job + result_key → download_url set.
7. test_get_job_download_streams_bytes  — GET /jobs/{id}/download streams CSV bytes.
8. test_get_job_download_not_ready_409  — GET /jobs/{id}/download when status != completed → 409.
9. test_list_jobs_returns_jobs_with_name — GET /jobs?kind&record_type lists jobs, name round-trips.
10. test_list_jobs_bad_kind_422         — GET /jobs?kind=bogus → 422.

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import datetime
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.csvio.models import CsvJob
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# Shared fixture helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


def _make_user(user_id: uuid.UUID | None = None) -> User:
    u = MagicMock(spec=User)
    u.id = user_id or _USER_ID
    u.status = "active"
    return u


def _make_claims(
    user_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
) -> AccessClaims:
    uid = user_id or _USER_ID
    ws = workspace_id or _WS_ID
    org = org_id or _ORG_ID
    return AccessClaims(
        sub=str(uid),
        org_id=str(org),
        workspace_id=str(ws),
        roles=["member"],
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app(
    user_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
):
    app = create_app()
    user = _make_user(user_id)
    claims = _make_claims(user_id, workspace_id, org_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


def _fake_job_obj(
    job_id: uuid.UUID,
    ws_id: uuid.UUID,
    status: str = "pending",
    result_storage_key: str | None = None,
) -> CsvJob:
    now = datetime.datetime.now(datetime.UTC)
    job = MagicMock(spec=CsvJob)
    job.id = job_id
    job.kind = "export"
    job.record_type = "lead"
    # Must be set explicitly: `.name` on a bare MagicMock is a child mock,
    # which CsvJobOut's `str | None` field would reject.
    job.name = None
    job.status = status
    job.total = 0
    job.processed = 0
    job.created = 0
    job.updated = 0
    job.skipped = 0
    job.error = 0
    job.result_storage_key = result_storage_key
    job.error_message = None
    job.created_at = now
    job.updated_at = now
    job.workspace_id = ws_id
    return job


# ---------------------------------------------------------------------------
# Test 1: POST /{record_type}/export → 202
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_export_returns_202() -> None:
    """POST /api/internal/leads/export returns 202 + job_id; .delay() is called once."""
    job_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    app = _make_app(workspace_id=ws_id)

    with (
        patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc,
        patch("app.modules.csvio.api.internal.export_csv") as mock_export_csv,
    ):
        mock_task = mock_export_csv
        svc_inst = AsyncMock()
        fake_job = _fake_job_obj(job_id, ws_id)
        svc_inst.create_job.return_value = fake_job
        MockSvc.return_value = svc_inst

        mock_task.delay = MagicMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/export",
                json={"include_custom_fields": True, "include_tags": True},
            )

    assert response.status_code == 202
    data = response.json()
    assert "job_id" in data
    assert data["status"] == "pending"
    mock_task.delay.assert_called_once()


# ---------------------------------------------------------------------------
# Test 2: POST with unknown record type → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_export_unknown_type_returns_422() -> None:
    """POST /api/internal/widgets/export returns 422 (invalid record_type)."""
    app = _make_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/internal/widgets/export")

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Test 3: POST /import/preview returns preview data
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_preview_returns_preview() -> None:
    """POST /api/internal/leads/import/preview returns columns+sample+suggested_mappings+upload_token."""
    app = _make_app()
    ws_id = _WS_ID

    csv_bytes = b"full_name,email\nAlice,alice@test.com\nBob,bob@test.com\n"

    fake_token = f"{ws_id}/fake-csv-import-upload-lead.csv"
    fake_storage = MagicMock()
    fake_storage.save.return_value = fake_token

    # CustomFieldService mock
    from app.modules.custom_field.schemas import CustomFieldListOut

    fake_cf_list = MagicMock(spec=CustomFieldListOut)
    fake_cf_list.items = []

    with (
        patch("app.modules.csvio.api.internal.get_storage", return_value=fake_storage),
        patch("app.modules.csvio.api.internal.CustomFieldService") as MockCF,
    ):
        cf_svc_inst = AsyncMock()
        cf_svc_inst.list_fields.return_value = fake_cf_list
        MockCF.return_value = cf_svc_inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/import/preview",
                files={"file": ("data.csv", csv_bytes, "text/csv")},
            )

    assert response.status_code == 200
    data = response.json()
    assert "columns" in data
    assert "full_name" in data["columns"]
    assert "email" in data["columns"]
    assert "sample_rows" in data
    assert len(data["sample_rows"]) == 2
    assert "suggested_mappings" in data
    assert "upload_token" in data
    assert data["upload_token"] == fake_token
    assert data["total_rows"] == 2


# ---------------------------------------------------------------------------
# Test 4: POST /import/run → 202
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_run_returns_202() -> None:
    """POST /api/internal/leads/import/run returns 202 + job_id."""
    ws_id = uuid.uuid7()
    job_id = uuid.uuid7()
    app = _make_app(workspace_id=ws_id)

    upload_token = f"{ws_id}/abc123-csv-import-upload-lead.csv"

    with (
        patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc,
        patch("app.modules.csvio.api.internal.import_run_task") as mock_task,
    ):
        svc_inst = AsyncMock()
        svc_inst.create_job.return_value = _fake_job_obj(job_id, ws_id)
        MockSvc.return_value = svc_inst
        mock_task.delay = MagicMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/leads/import/run",
                json={
                    "upload_token": upload_token,
                    "mappings": [{"column": "full_name", "target": "full_name"}],
                    "name": "  leads-june.csv  ",
                    "dedupe": {"on_match": "skip"},
                    "defaults": {},
                },
            )

    assert response.status_code == 202
    data = response.json()
    assert "job_id" in data
    mock_task.delay.assert_called_once()
    # The display name is stripped and stored on the job row.
    assert svc_inst.create_job.call_args.kwargs["name"] == "leads-june.csv"


# ---------------------------------------------------------------------------
# Test 5: import/run with bad upload_token → 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_run_bad_token_403() -> None:
    """upload_token not prefixed with caller's workspace_id → 403."""
    ws_id = uuid.uuid7()
    other_ws_id = uuid.uuid7()  # different workspace
    app = _make_app(workspace_id=ws_id)

    bad_token = f"{other_ws_id}/abc123-csv-import-upload-lead.csv"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/internal/leads/import/run",
            json={
                "upload_token": bad_token,
                "mappings": [],
                "dedupe": {"on_match": "skip"},
                "defaults": {},
            },
        )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Test 6: GET /jobs/{id} with completed job → download_url populated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_job_download_url_populated_when_completed() -> None:
    """GET /jobs/{id}: when status==completed + result_storage_key set → download_url is not None."""
    ws_id = uuid.uuid7()
    job_id = uuid.uuid7()
    app = _make_app(workspace_id=ws_id)

    storage_key = f"{ws_id}/abc-csv-export-lead.csv"
    fake_job = _fake_job_obj(job_id, ws_id, status="completed", result_storage_key=storage_key)
    fake_job.name = "june-leads.csv"

    fake_storage = MagicMock()
    fake_storage.public_url.return_value = None  # local backend fallback

    with (
        patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc,
        patch("app.modules.csvio.api.internal.get_storage", return_value=fake_storage),
    ):
        svc_inst = AsyncMock()
        svc_inst.get_job.return_value = fake_job
        MockSvc.return_value = svc_inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/jobs/{job_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    # The stored display name round-trips through the endpoint.
    assert data["name"] == "june-leads.csv"
    assert data["download_url"] is not None
    # Local fallback URL should reference the job id.
    assert str(job_id) in data["download_url"]


# ---------------------------------------------------------------------------
# Test 7: GET /jobs/{id}/download streams bytes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_job_download_streams_bytes() -> None:
    """GET /jobs/{id}/download returns the CSV bytes from storage."""
    ws_id = uuid.uuid7()
    job_id = uuid.uuid7()
    app = _make_app(workspace_id=ws_id)

    storage_key = f"{ws_id}/abc-csv-export-lead.csv"
    fake_job = _fake_job_obj(job_id, ws_id, status="completed", result_storage_key=storage_key)

    csv_content = b"id,full_name\n123,Alice\n"
    fake_storage = MagicMock()
    fake_storage.open.return_value = csv_content

    with (
        patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc,
        patch("app.modules.csvio.api.internal.get_storage", return_value=fake_storage),
    ):
        svc_inst = AsyncMock()
        svc_inst.get_job.return_value = fake_job
        MockSvc.return_value = svc_inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/jobs/{job_id}/download")

    assert response.status_code == 200
    assert response.content == csv_content
    assert response.headers["content-type"].startswith("text/csv")


# ---------------------------------------------------------------------------
# Test 8: GET /jobs/{id}/download when not completed → 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_job_download_not_ready_409() -> None:
    """GET /jobs/{id}/download when status is pending → 409."""
    ws_id = uuid.uuid7()
    job_id = uuid.uuid7()
    app = _make_app(workspace_id=ws_id)

    fake_job = _fake_job_obj(job_id, ws_id, status="pending", result_storage_key=None)

    with patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc:
        svc_inst = AsyncMock()
        svc_inst.get_job.return_value = fake_job
        MockSvc.return_value = svc_inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/internal/jobs/{job_id}/download")

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Test 9: GET /jobs lists workspace jobs (newest first, filters forwarded)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_jobs_returns_jobs_with_name() -> None:
    """GET /jobs?kind=import&record_type=leads returns the workspace's jobs;
    the plural record_type filter is forwarded singular; name round-trips."""
    ws_id = uuid.uuid7()
    job_id = uuid.uuid7()
    app = _make_app(workspace_id=ws_id)

    fake_job = _fake_job_obj(job_id, ws_id)
    fake_job.kind = "import"
    fake_job.name = "june-leads.csv"

    with patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc:
        svc_inst = AsyncMock()
        svc_inst.list_jobs.return_value = [fake_job]
        MockSvc.return_value = svc_inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/internal/jobs", params={"kind": "import", "record_type": "leads"}
            )

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == str(job_id)
    assert data[0]["name"] == "june-leads.csv"
    assert data[0]["kind"] == "import"
    kwargs = svc_inst.list_jobs.call_args.kwargs
    assert kwargs["kind"] == "import"
    assert kwargs["record_type"] == "lead"  # plural path form → singular column


# ---------------------------------------------------------------------------
# Test 10: GET /jobs with bad kind → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_jobs_bad_kind_422() -> None:
    """GET /jobs?kind=bogus → 422."""
    app = _make_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/jobs", params={"kind": "bogus"})

    assert response.status_code == 422
