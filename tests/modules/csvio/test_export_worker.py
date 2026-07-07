"""Integration tests for the csvio.export Celery worker task — EPIC-18, STORY-067.

Strategy
--------
Call ``_export_csv_async`` (the async body) directly with a patched
``worker_session_factory`` that points at a fresh NullPool engine per test.
This avoids needing a live Celery broker while exercising the full DB path.

Test inventory
--------------
1. test_export_leads_all      — export all leads; assert header + row count.
2. test_export_leads_by_ids   — ids=[subset] narrows scope.
3. test_export_empty          — empty workspace → header-only CSV, total==0.
4. test_export_custom_fields  — include_custom_fields=True; CF column appears
                                and value is populated in the result CSV.

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
import csv
import io
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest
from app.core.name_utils import split_full_name
from app.workers.tasks.csvio import _export_csv_async
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

_SESSION_FACTORY_PATCH = "app.workers.tasks.csvio.worker_session_factory"


# ---------------------------------------------------------------------------
# Per-test NullPool session factory helpers
# ---------------------------------------------------------------------------


def _make_factory() -> async_sessionmaker:
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Task stub
# ---------------------------------------------------------------------------


class _FakeTask:
    def retry(self, *, exc: Exception) -> Exception:
        return exc


_TASK = _FakeTask()
_FAKE_TOKEN = object()


# ---------------------------------------------------------------------------
# DB seeding helpers
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_parents(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()
    suffix = uuid.uuid4().hex[:8]  # uuid4 for random suffix only

    await session.execute(
        text(
            "INSERT INTO users "
            "(id, email, first_name, last_name, full_name, status, created_at, updated_at) "
            "VALUES (:id, :email, 'Test', 'User', 'Test User', 'active', now(), now())"
        ),
        {"id": str(user_id), "email": f"csvio-export-{suffix}@example.com"},
    )
    await session.execute(
        text(
            "INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at) "
            "VALUES (:id, 'ExportOrg', :slug, :owner, now(), now())"
        ),
        {"id": str(org_id), "slug": f"csvio-export-org-{suffix}", "owner": str(user_id)},
    )
    await session.execute(
        text(
            "INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at) "
            "VALUES (:id, :org_id, 'ExportWS', :slug, now(), now())"
        ),
        {"id": str(ws_id), "org_id": str(org_id), "slug": f"csvio-export-ws-{suffix}"},
    )
    return org_id, ws_id, user_id


async def _insert_lead(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    full_name: str,
    email: str | None = None,
) -> uuid.UUID:
    lead_id = uuid.uuid7()
    first_name, middle_name, last_name = split_full_name(full_name)
    await session.execute(
        text(
            "INSERT INTO leads (id, organization_id, workspace_id, owner_user_id, "
            "first_name, middle_name, last_name, full_name, email, "
            "deleted_at, updated_at, created_at) "
            "VALUES (:id, :org, :ws, :owner, :first_name, :middle_name, :last_name, :name, "
            ":email, NULL, now(), now())"
        ),
        {
            "id": str(lead_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(user_id),
            "first_name": first_name,
            "middle_name": middle_name,
            "last_name": last_name,
            "name": full_name,
            "email": email,
        },
    )
    return lead_id


async def _insert_csv_job(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    kind: str = "export",
    record_type: str = "lead",
) -> uuid.UUID:
    job_id = uuid.uuid7()
    await session.execute(
        text(
            "INSERT INTO csv_jobs (id, organization_id, workspace_id, created_by, "
            "kind, record_type, status, total, processed, created, updated, skipped, error, "
            "created_at, updated_at) "
            "VALUES (:id, :org, :ws, :user, :kind, :rt, 'pending', 0, 0, 0, 0, 0, 0, now(), now())"
        ),
        {
            "id": str(job_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "user": str(user_id),
            "kind": kind,
            "rt": record_type,
        },
    )
    return job_id


async def _cleanup(
    session: AsyncSession,
    *,
    lead_ids: list[uuid.UUID] | None = None,
    job_ids: list[uuid.UUID] | None = None,
    ws_id: uuid.UUID,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    for jid in job_ids or []:
        await session.execute(text("DELETE FROM csv_jobs WHERE id = :id"), {"id": str(jid)})
    for lid in lead_ids or []:
        await session.execute(text("DELETE FROM leads WHERE id = :id"), {"id": str(lid)})
    await session.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": str(ws_id)})
    await session.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": str(org_id)})
    await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": str(user_id)})


# ---------------------------------------------------------------------------
# Test 1: export all leads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_export_leads_all() -> None:
    """Export all leads; assert job completes, total==N, CSV header contains 'id'."""
    factory = _make_factory()

    org_id = ws_id = user_id = None
    lead_ids: list[uuid.UUID] = []
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        for i in range(3):
            lid = await _insert_lead(
                session,
                org_id=org_id,
                ws_id=ws_id,
                user_id=user_id,
                full_name=f"Lead {i}",
                email=f"lead{i}-{uuid.uuid4().hex[:6]}@test.com",
            )
            lead_ids.append(lid)
        job_id = await _insert_csv_job(
            session, org_id=org_id, ws_id=ws_id, user_id=user_id
        )

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _export_csv_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                ids=None,
                include_custom_fields=False,
                include_tags=False,
                task=_TASK,
            )

        assert result["rows"] >= 3
        # Verify storage_key starts with workspace prefix.
        assert result["storage_key"].startswith(f"{ws_id}/")
        # Verify "csv-export" token in filename.
        filename = result["storage_key"].rsplit("/", 1)[-1]
        assert "csv-export" in filename

        # Verify the CSV has an 'id' header.
        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["storage_key"])
        reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
        assert "id" in (reader.fieldnames or [])

        # Verify job completed in DB.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await session.execute(
                text("SELECT status, total FROM csv_jobs WHERE id = :id"),
                {"id": str(job_id)},
            )
            r = row.fetchone()
            assert r is not None
            assert r.status == "completed"
            assert r.total >= 3

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                lead_ids=lead_ids,
                job_ids=[job_id] if job_id else [],
                ws_id=ws_id,
                org_id=org_id,
                user_id=user_id,
            )


# ---------------------------------------------------------------------------
# Test 2: export with ids filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_export_leads_by_ids() -> None:
    """ids=[subset] narrows export scope to exactly those records."""
    factory = _make_factory()

    org_id = ws_id = user_id = None
    lead_ids: list[uuid.UUID] = []
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        for i in range(5):
            lid = await _insert_lead(
                session,
                org_id=org_id,
                ws_id=ws_id,
                user_id=user_id,
                full_name=f"FilterLead {i}",
                email=f"flead{i}-{uuid.uuid4().hex[:6]}@test.com",
            )
            lead_ids.append(lid)
        job_id = await _insert_csv_job(
            session, org_id=org_id, ws_id=ws_id, user_id=user_id
        )

    # Only export the first 2.
    subset = lead_ids[:2]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _export_csv_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                ids=[str(i) for i in subset],
                include_custom_fields=False,
                include_tags=False,
                task=_TASK,
            )

        assert result["rows"] == 2

        # Verify only the subset IDs are in the CSV.
        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["storage_key"])
        reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
        exported_ids = {row["id"] for row in reader}
        assert exported_ids == {str(i) for i in subset}

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                lead_ids=lead_ids,
                job_ids=[job_id] if job_id else [],
                ws_id=ws_id,
                org_id=org_id,
                user_id=user_id,
            )


# ---------------------------------------------------------------------------
# Test 3: empty workspace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_export_empty_workspace() -> None:
    """Empty workspace → header-only CSV, total==0, job status==completed."""
    factory = _make_factory()

    org_id = ws_id = user_id = None
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(
            session, org_id=org_id, ws_id=ws_id, user_id=user_id
        )

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _export_csv_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                ids=None,
                include_custom_fields=False,
                include_tags=False,
                task=_TASK,
            )

        assert result["rows"] == 0

        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["storage_key"])
        text_content = data.decode("utf-8").strip()
        # Header row only (no data rows).
        lines = text_content.splitlines()
        assert len(lines) == 1
        assert "id" in lines[0]

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                lead_ids=[],
                job_ids=[job_id] if job_id else [],
                ws_id=ws_id,
                org_id=org_id,
                user_id=user_id,
            )


# ---------------------------------------------------------------------------
# Test 4: custom-field column appears in export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_export_custom_fields_column() -> None:
    """include_custom_fields=True: CF column header and value appear in CSV."""
    factory = _make_factory()

    org_id = ws_id = user_id = None
    lead_ids: list[uuid.UUID] = []
    job_id = None
    cf_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        # Insert one lead.
        lid = await _insert_lead(
            session,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            full_name="CF Lead",
            email=f"cflead-{uuid.uuid4().hex[:6]}@test.com",
        )
        lead_ids.append(lid)

        # Insert a custom field for leads.
        cf_id = uuid.uuid7()
        await session.execute(
            text(
                "INSERT INTO custom_fields "
                "(id, workspace_id, name, field_type, is_required, applies_to, position, created_at, updated_at) "
                "VALUES (:id, :ws, 'Export Score', 'number', false, '{\"lead\"}', 1, now(), now())"
            ),
            {"id": str(cf_id), "ws": str(ws_id)},
        )

        # Insert a custom field value for the lead.
        cfv_id = uuid.uuid7()
        await session.execute(
            text(
                "INSERT INTO custom_field_values "
                "(id, workspace_id, custom_field_id, record_kind, record_id, value, created_at, updated_at) "
                "VALUES (:id, :ws, :cf, 'lead', :rec, :val, now(), now())"
            ),
            {
                "id": str(cfv_id),
                "ws": str(ws_id),
                "cf": str(cf_id),
                "rec": str(lid),
                "val": '42',
            },
        )

        job_id = await _insert_csv_job(
            session, org_id=org_id, ws_id=ws_id, user_id=user_id
        )

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _export_csv_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                ids=None,
                include_custom_fields=True,
                include_tags=False,
                task=_TASK,
            )

        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["storage_key"])
        reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
        headers = reader.fieldnames or []
        assert "Export Score" in headers, f"'Export Score' not in headers: {headers}"

        rows = list(reader)
        assert len(rows) == 1
        assert rows[0]["Export Score"] == "42"

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if cf_id:
                await session.execute(
                    text("DELETE FROM custom_field_values WHERE custom_field_id = :cf"),
                    {"cf": str(cf_id)},
                )
                await session.execute(
                    text("DELETE FROM custom_fields WHERE id = :id"),
                    {"id": str(cf_id)},
                )
            await _cleanup(
                session,
                lead_ids=lead_ids,
                job_ids=[job_id] if job_id else [],
                ws_id=ws_id,
                org_id=org_id,
                user_id=user_id,
            )
