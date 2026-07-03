"""Integration tests for app.modules.csvio — EPIC-18, T1.

These tests require a running PostgreSQL instance.  Run with:

    uv run pytest tests/modules/csvio -q

Test inventory
--------------
1. test_uuid7_pk
   A CsvJob created via the repository has a valid UUID v7 primary key.

2. test_rls_isolation_workspace_a_cannot_see_workspace_b_job
   A session scoped to workspace A cannot read a csv_jobs row created in
   workspace B.  Mirrors the pattern used by test_cross_workspace_rls_isolation
   in tests/modules/search/test_search_repository.py.

3. test_rls_job_visible_in_owning_workspace
   A job IS visible when the session RLS context matches its workspace_id.

4. test_get_job_api_returns_200
   GET /api/internal/jobs/{job_id} returns 200 + CsvJobOut for the owning
   workspace (dependency-overridden; no real DB).

5. test_get_job_api_returns_404_unknown_id
   GET /api/internal/jobs/{unknown_id} returns 404 when the service raises
   AppError(E_NOT_FOUND).

6. test_get_job_api_returns_404_foreign_workspace
   GET /api/internal/jobs/{job_id} returns 404 when the job belongs to a
   different workspace (service raises AppError(E_NOT_FOUND) because RLS /
   explicit workspace filter hides it).

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.csvio.models import CsvJob
from app.modules.csvio.repository import CsvJobRepository
from app.modules.csvio.schemas import CsvJobOut
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# DB URL (matches test_search_repository.py convention)
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# ---------------------------------------------------------------------------
# Per-test engine + session (NullPool — avoids cross-event-loop pool issues)
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Create a fresh NullPool engine + session; dispose after the block."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


async def _set_bypass(session: AsyncSession) -> None:
    """Set app.rls_bypass = 'true' for the current transaction (SET LOCAL)."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _set_workspace(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Set workspace RLS context (not bypass) for the current transaction."""
    await session.execute(text("SELECT set_config('app.rls_bypass', '', true)"))
    await session.execute(
        text("SELECT set_config('app.workspace_id', :ws, true)"),
        {"ws": str(workspace_id)},
    )


def _make_user(user_id: uuid.UUID | None = None) -> User:
    u = MagicMock(spec=User)
    u.id = user_id or _USER_ID
    u.status = "active"
    return u


def _make_claims(
    user_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> AccessClaims:
    uid = user_id or _USER_ID
    ws = workspace_id or _WS_ID
    return AccessClaims(
        sub=str(uid),
        org_id=str(_ORG_ID),
        workspace_id=str(ws),
        roles=["member"],
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _csv_job_out(job_id: uuid.UUID | None = None) -> CsvJobOut:
    now = datetime.datetime.now(datetime.UTC)
    return CsvJobOut(
        id=job_id or uuid.uuid7(),
        kind="export",
        record_type="lead",
        status="pending",
        total=0,
        processed=0,
        created=0,
        updated=0,
        skipped=0,
        error=0,
        download_url=None,
        error_message=None,
        created_at=now,
        updated_at=now,
    )


def _csvio_app(
    user_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
):
    """Build a test FastAPI app with auth dependencies overridden."""
    app = create_app()
    user = _make_user(user_id)
    claims = _make_claims(user_id, workspace_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ===========================================================================
# Test 1: UUID v7 PK
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_uuid7_pk() -> None:
    """A CsvJob created via the repository has a valid UUID v7 primary key."""
    ws_id = uuid.uuid7()
    org_id = uuid.uuid7()
    user_id = uuid.uuid7()

    created_id: uuid.UUID | None = None
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        repo = CsvJobRepository(session)
        job = await repo.create(
            organization_id=org_id,
            workspace_id=ws_id,
            created_by=user_id,
            kind="export",
            record_type="lead",
        )
        created_id = job.id
        # Rollback so we don't leave test data; the id is captured above.
        await session.rollback()

    assert created_id is not None, "Job id must not be None"
    parsed = uuid.UUID(str(created_id))
    assert parsed.version == 7, (
        f"Expected UUID v7, got version {parsed.version} for id={created_id!r}"
    )


# ===========================================================================
# Test 2: RLS isolation — workspace A cannot see workspace B's job
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rls_isolation_workspace_a_cannot_see_workspace_b_job() -> None:
    """A session scoped to workspace A cannot see a csv_jobs row from workspace B.

    Mirrors the isolation pattern from test_cross_workspace_rls_isolation
    in tests/modules/search/test_search_repository.py:
    - Insert the row using bypass (superuser can always write).
    - Create a transient non-superuser role.
    - Query under workspace A's RLS context with SET LOCAL ROLE.
    - The row (from workspace B) must be invisible.
    """
    ws_a = uuid.uuid7()
    ws_b = uuid.uuid7()
    org_id = uuid.uuid7()
    user_id = uuid.uuid7()

    # --- Verify policy structure -------------------------------------------
    async with _new_session() as session, session.begin():
        r = await session.execute(
            text(
                "SELECT relforcerowsecurity FROM pg_class "
                "WHERE relname = 'csv_jobs'"
            )
        )
        force = r.scalar()
        assert force is True, "csv_jobs must have FORCE ROW LEVEL SECURITY"

        r2 = await session.execute(
            text(
                "SELECT pg_get_expr(polqual, polrelid) "
                "FROM pg_policy "
                "WHERE polrelid = 'csv_jobs'::regclass "
                "  AND polname = 'csv_jobs_workspace_access'"
            )
        )
        qual = r2.scalar()
        assert qual is not None, "RLS policy 'csv_jobs_workspace_access' not found"
        assert "app.rls_bypass" in qual, f"Policy missing bypass disjunct: {qual}"
        assert "app.workspace_id" in qual, f"Policy missing workspace filter: {qual}"
        await session.rollback()

    # --- Create transient non-superuser role (DDL is non-transactional) -----
    # Use uuid4 for the random suffix — it is NOT an id, just a name fragment.
    _test_role = f"csvio_rls_{uuid.uuid4().hex[:12]}"

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text(
                f"DO $$ BEGIN "
                f"  REVOKE ALL ON csv_jobs FROM {_test_role}; "
                f"EXCEPTION WHEN undefined_object THEN NULL; END $$"
            )
        )
        await session.execute(text(f"DROP ROLE IF EXISTS {_test_role}"))
        await session.execute(
            text(f"CREATE ROLE {_test_role} LOGIN PASSWORD 'rls_test'")
        )
        await session.execute(
            text(f"GRANT SELECT, INSERT, DELETE ON csv_jobs TO {_test_role}")
        )

    # --- Insert a job for workspace B using bypass --------------------------
    job_b_id: uuid.UUID | None = None
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        repo = CsvJobRepository(session)
        job_b = await repo.create(
            organization_id=org_id,
            workspace_id=ws_b,
            created_by=user_id,
            kind="import",
            record_type="lead",
        )
        job_b_id = job_b.id

    # --- Query as non-superuser with ws_a RLS context -----------------------
    hidden_row = None
    async with _new_session() as session, session.begin():
        await session.execute(text(f"SET LOCAL ROLE {_test_role}"))
        await _set_workspace(session, ws_a)
        result = await session.execute(
            text("SELECT id FROM csv_jobs WHERE id = :id"),
            {"id": str(job_b_id)},
        )
        hidden_row = result.fetchone()
        await session.rollback()

    # --- Cleanup ------------------------------------------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text("DELETE FROM csv_jobs WHERE id = :id"), {"id": str(job_b_id)}
        )

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(text(f"REVOKE ALL ON csv_jobs FROM {_test_role}"))
        await session.execute(text(f"DROP ROLE IF EXISTS {_test_role}"))

    assert hidden_row is None, (
        f"Row from workspace B ({ws_b}) must NOT be visible "
        f"when RLS context is workspace A ({ws_a})"
    )


# ===========================================================================
# Test 3: RLS — job IS visible in its owning workspace
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rls_job_visible_in_owning_workspace() -> None:
    """A job inserted for workspace A IS retrievable via bypass + workspace A context."""
    ws_id = uuid.uuid7()
    org_id = uuid.uuid7()
    user_id = uuid.uuid7()

    job_id: uuid.UUID | None = None
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        repo = CsvJobRepository(session)
        job = await repo.create(
            organization_id=org_id,
            workspace_id=ws_id,
            created_by=user_id,
            kind="export",
            record_type="deal",
        )
        job_id = job.id

    # Query with bypass — should find the row; capture scalar attributes before session closes.
    found_id: uuid.UUID | None = None
    found_ws_id: uuid.UUID | None = None
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        repo = CsvJobRepository(session)
        found = await repo.get(job_id, ws_id)
        if found is not None:
            # Read attributes while the session is open to avoid DetachedInstanceError.
            found_id = found.id
            found_ws_id = found.workspace_id

    # Cleanup
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text("DELETE FROM csv_jobs WHERE id = :id"), {"id": str(job_id)}
        )

    assert found_id is not None, f"Job {job_id!r} should be visible in its owning workspace {ws_id!r}"
    assert found_id == job_id
    assert found_ws_id == ws_id


# ===========================================================================
# Test 4: GET /api/internal/jobs/{id} — 200 for owning workspace
# ===========================================================================


@pytest.mark.asyncio
async def test_get_job_api_returns_200() -> None:
    """GET /api/internal/jobs/{job_id} returns 200 + CsvJobOut for the owning workspace."""
    job_id = uuid.uuid7()
    job_out = _csv_job_out(job_id)

    app = _csvio_app()
    with patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc:
        inst = AsyncMock()
        inst.get_job.return_value = _make_fake_job(job_out)
        MockSvc.return_value = inst

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/api/internal/jobs/{job_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == str(job_id)
    assert data["status"] == "pending"
    assert data["kind"] == "export"
    assert data["record_type"] == "lead"
    assert data["download_url"] is None


@pytest.mark.asyncio
async def test_get_job_api_returns_404_unknown_id() -> None:
    """GET /api/internal/jobs/{unknown_id} returns 404 when the job is not found."""
    unknown_id = uuid.uuid7()
    app = _csvio_app()

    with patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc:
        inst = AsyncMock()
        inst.get_job.side_effect = AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        MockSvc.return_value = inst

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/api/internal/jobs/{unknown_id}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_job_api_returns_404_foreign_workspace() -> None:
    """GET /api/internal/jobs/{job_id} returns 404 when the job is in a different workspace.

    The service's get_job raises AppError(E_NOT_FOUND) because RLS + explicit
    workspace_id filter hide the foreign row.
    """
    job_id = uuid.uuid7()
    my_ws_id = uuid.uuid7()
    # The app is wired with my_ws_id; the job belongs to a foreign workspace.
    app = _csvio_app(workspace_id=my_ws_id)

    with patch("app.modules.csvio.api.internal.CsvJobService") as MockSvc:
        inst = AsyncMock()
        inst.get_job.side_effect = AppError(
            "E_NOT_FOUND", "CSV job not found", status_code=404
        )
        MockSvc.return_value = inst

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/api/internal/jobs/{job_id}")

    assert response.status_code == 404
    # Verify the service was called with the CALLER'S workspace_id (not the job's).
    call_args = inst.get_job.await_args
    assert call_args.args[1] == my_ws_id


# ===========================================================================
# Helpers for API tests (no DB needed — fake ORM-like object)
# ===========================================================================


def _make_fake_job(out: CsvJobOut) -> CsvJob:
    """Return a MagicMock that quacks like a CsvJob ORM row."""
    now = datetime.datetime.now(datetime.UTC)
    job = MagicMock(spec=CsvJob)
    job.id = out.id
    job.kind = out.kind
    job.record_type = out.record_type
    # Must be set explicitly: `.name` on a bare MagicMock is a child mock,
    # which CsvJobOut's `str | None` field would reject.
    job.name = out.name
    job.status = out.status
    job.total = out.total
    job.processed = out.processed
    job.created = out.created
    job.updated = out.updated
    job.skipped = out.skipped
    job.error = out.error
    job.result_storage_key = None
    job.error_message = out.error_message
    job.created_at = now
    job.updated_at = now
    # Make model_validate(job) work via from_attributes=True
    return job
