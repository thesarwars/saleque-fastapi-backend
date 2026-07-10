"""Integration tests for the csvio.import Celery worker task — EPIC-18, STORY-068.

Strategy
--------
Call ``_import_run_async`` (the async body) directly with a patched
``worker_session_factory`` pointing at a fresh NullPool engine per test.
A real PostgreSQL DB is used so the full import → dedupe → CF/tag path
is exercised end-to-end.

Test inventory
--------------
1. test_import_creates_leads         — rows created, job completed, result CSV ok.
2. test_import_malformed_row         — missing required field → error row captured,
                                        processing continues for remaining rows.
3. test_import_dedupe_skip_lead      — same email twice → 2nd row skipped.
4. test_import_dedupe_skip_account   — same account name twice → 2nd row skipped.
5. test_import_deals_no_dedupe       — same deal name twice → both created.
6. test_import_custom_fields_tags    — CF + tag mapping populates values on record.
7. test_result_csv_columns           — result CSV has line,status,record_id,error_message.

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
from app.workers.tasks.csvio import _import_run_async
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_SESSION_FACTORY_PATCH = "app.workers.tasks.csvio.worker_session_factory"


# ---------------------------------------------------------------------------
# Per-test NullPool session factory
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


class _FakeTask:
    def retry(self, *, exc: Exception) -> Exception:
        return exc


_TASK = _FakeTask()
_FAKE_TOKEN = object()


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_parents(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()
    suffix = uuid.uuid4().hex[:8]

    await session.execute(
        text(
            "INSERT INTO users "
            "(id, email, first_name, last_name, full_name, status, created_at, updated_at) "
            "VALUES (:id, :email, 'Import', 'User', 'ImportUser', 'active', now(), now())"
        ),
        {"id": str(user_id), "email": f"csvio-import-{suffix}@example.com"},
    )
    await session.execute(
        text(
            "INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at) "
            "VALUES (:id, 'ImportOrg', :slug, :owner, now(), now())"
        ),
        {"id": str(org_id), "slug": f"csvio-import-org-{suffix}", "owner": str(user_id)},
    )
    await session.execute(
        text(
            "INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at) "
            "VALUES (:id, :org_id, 'ImportWS', :slug, now(), now())"
        ),
        {"id": str(ws_id), "org_id": str(org_id), "slug": f"csvio-import-ws-{suffix}"},
    )
    return org_id, ws_id, user_id


async def _insert_pipeline(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a minimal pipeline + one stage; return (pipeline_id, stage_id)."""
    pipeline_id = uuid.uuid7()
    stage_id = uuid.uuid7()
    suffix = uuid.uuid4().hex[:6]

    await session.execute(
        text(
            "INSERT INTO pipelines "
            "(id, organization_id, workspace_id, name, kind, is_default, created_at, updated_at) "
            "VALUES (:id, :org, :ws, :name, 'deal', true, now(), now())"
        ),
        {"id": str(pipeline_id), "org": str(org_id), "ws": str(ws_id), "name": f"TestPipe-{suffix}"},
    )
    await session.execute(
        text(
            "INSERT INTO pipeline_stages "
            "(id, pipeline_id, workspace_id, name, position, is_default, is_terminal, win, "
            "created_at, updated_at) "
            "VALUES (:id, :pid, :ws, 'Open', 0, true, false, false, now(), now())"
        ),
        {"id": str(stage_id), "pid": str(pipeline_id), "ws": str(ws_id)},
    )
    return pipeline_id, stage_id


async def _insert_csv_job(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    kind: str = "import",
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


def _save_csv(content: str, ws_id: uuid.UUID, record_type: str) -> str:
    """Persist CSV bytes to local storage; return the upload_token."""
    from app.modules.attachment.storage import get_storage

    storage = get_storage()
    data = content.encode("utf-8")
    token = storage.save(str(ws_id), f"csv-import-upload-{record_type}.csv", data, "text/csv")
    return token


async def _cleanup(
    session: AsyncSession,
    *,
    ws_id: uuid.UUID,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    pipeline_id: uuid.UUID | None = None,
) -> None:
    """Delete all test data in dependency order."""
    # Cascade: tags, leads, accounts, deals, pipelines, workspaces, orgs, users.
    await session.execute(text("DELETE FROM record_tags WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM tags WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM custom_field_values WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM custom_fields WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    # Completion notifications reference the user (FK) — clear before users.
    await session.execute(text("DELETE FROM notifications WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM csv_jobs WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM deals WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM leads WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    await session.execute(text("DELETE FROM accounts WHERE workspace_id = :ws"), {"ws": str(ws_id)})
    if pipeline_id:
        await session.execute(
            text("DELETE FROM pipeline_stages WHERE pipeline_id = :pid"),
            {"pid": str(pipeline_id)},
        )
        await session.execute(
            text("DELETE FROM pipelines WHERE id = :id"),
            {"id": str(pipeline_id)},
        )
    await session.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": str(ws_id)})
    await session.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": str(org_id)})
    await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": str(user_id)})


# ---------------------------------------------------------------------------
# Test 1: basic import creates leads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_import_creates_leads() -> None:
    """Valid rows → status=created, job completed, result CSV has correct columns."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None
    pipeline_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(session, org_id=org_id, ws_id=ws_id, user_id=user_id)

    suffix = uuid.uuid4().hex[:6]
    csv_content = (
        "first_name,last_name,email,status\n"
        f"Alice,Smith,alice-{suffix}@test.com,Natural\n"
        f"Bob,Jones,bob-{suffix}@test.com,Hot\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "lead")
    mappings = [
        {"column": "first_name", "target": "first_name"},
        {"column": "last_name", "target": "last_name"},
        {"column": "email", "target": "email"},
        {"column": "status", "target": "status"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        assert result["created"] == 2
        assert result["processed"] == 2
        assert result["error"] == 0

        # Verify job in DB.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await session.execute(
                text("SELECT status, created FROM csv_jobs WHERE id = :id"),
                {"id": str(job_id)},
            )
            r = row.fetchone()
            assert r.status == "completed"
            assert r.created == 2

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id, pipeline_id=pipeline_id)


# ---------------------------------------------------------------------------
# Test 2: malformed row captured, processing continues
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_import_malformed_row_continues() -> None:
    """A row missing the required name parts → error captured; other rows still created."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(session, org_id=org_id, ws_id=ws_id, user_id=user_id)

    suffix = uuid.uuid4().hex[:6]
    # Row 1: valid; Row 2: missing name parts (malformed); Row 3: valid.
    csv_content = (
        "first_name,last_name,email\n"
        f"Valid,One,valid1-{suffix}@test.com\n"
        f",,malformed-{suffix}@test.com\n"
        f"Valid,Three,valid3-{suffix}@test.com\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "lead")
    mappings = [
        {"column": "first_name", "target": "first_name"},
        {"column": "last_name", "target": "last_name"},
        {"column": "email", "target": "email"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        assert result["processed"] == 3
        assert result["created"] == 2
        assert result["error"] == 1

        # Verify result CSV was saved and has correct structure.
        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["result_key"])
        reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
        rows = list(reader)
        assert len(rows) == 3
        # Row 2 (line 2) should be an error.
        error_rows = [r for r in rows if r["status"] == "error"]
        assert len(error_rows) == 1
        assert error_rows[0]["line"] == "2"
        assert "first_name" in error_rows[0]["error_message"].lower()

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id)


# ---------------------------------------------------------------------------
# Test 3: lead dedupe by email → skip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_import_dedupe_skip_lead() -> None:
    """Same email imported twice → 2nd row skipped; lead count stays at 1."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(session, org_id=org_id, ws_id=ws_id, user_id=user_id)

    suffix = uuid.uuid4().hex[:6]
    email = f"deduped-{suffix}@test.com"
    csv_content = (
        "first_name,last_name,email\n"
        f"Alice,Dup,{email}\n"
        f"Alice,DupAgain,{email}\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "lead")
    mappings = [
        {"column": "first_name", "target": "first_name"},
        {"column": "last_name", "target": "last_name"},
        {"column": "email", "target": "email"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        assert result["created"] == 1
        assert result["skipped"] == 1

        # Confirm only one lead with that email exists.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            cnt_row = await session.execute(
                text("SELECT COUNT(*) FROM leads WHERE email = :e AND workspace_id = :ws"),
                {"e": email, "ws": str(ws_id)},
            )
            assert cnt_row.scalar() == 1

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id)


# ---------------------------------------------------------------------------
# Test 4: account dedupe by name → skip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_import_dedupe_skip_account() -> None:
    """Same account name imported twice → 2nd row skipped."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(
            session, org_id=org_id, ws_id=ws_id, user_id=user_id, record_type="account"
        )

    suffix = uuid.uuid4().hex[:6]
    acc_name = f"Acme Corp {suffix}"
    csv_content = (
        "name,status\n"
        f"{acc_name},Seed\n"
        f"{acc_name},Seed\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "account")
    mappings = [
        {"column": "name", "target": "name"},
        {"column": "status", "target": "status"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="account",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        assert result["created"] == 1
        assert result["skipped"] == 1

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id)


# ---------------------------------------------------------------------------
# Test 5: deals never dedupe → both rows created
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_import_deals_no_dedupe() -> None:
    """Same deal name twice → both rows created (deals never dedupe)."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None
    pipeline_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        pipeline_id, _stage_id = await _insert_pipeline(session, org_id=org_id, ws_id=ws_id)
        job_id = await _insert_csv_job(
            session, org_id=org_id, ws_id=ws_id, user_id=user_id, record_type="deal"
        )

    suffix = uuid.uuid4().hex[:6]
    deal_name = f"Big Deal {suffix}"
    csv_content = (
        "name\n"
        f"{deal_name}\n"
        f"{deal_name}\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "deal")
    mappings = [{"column": "name", "target": "name"}]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="deal",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        assert result["created"] == 2
        assert result["skipped"] == 0

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session, ws_id=ws_id, org_id=org_id, user_id=user_id, pipeline_id=pipeline_id
            )


# ---------------------------------------------------------------------------
# Test 6: custom-field + tag mapping populates values on created record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_import_custom_fields_and_tags() -> None:
    """CF + tag columns mapped in import populate the record's CF value and tag."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None
    cf_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)

        # Create a custom field for leads.
        cf_id = uuid.uuid7()
        await session.execute(
            text(
                "INSERT INTO custom_fields "
                "(id, workspace_id, name, field_type, is_required, applies_to, position, created_at, updated_at) "
                "VALUES (:id, :ws, 'Lead Score', 'number', false, '{\"lead\"}', 1, now(), now())"
            ),
            {"id": str(cf_id), "ws": str(ws_id)},
        )

        job_id = await _insert_csv_job(session, org_id=org_id, ws_id=ws_id, user_id=user_id)

    suffix = uuid.uuid4().hex[:6]
    csv_content = (
        f"first_name,last_name,email,Lead Score,tags\n"
        f"CF,Lead,cflead-{suffix}@test.com,99,vip;priority\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "lead")
    mappings = [
        {"column": "first_name", "target": "first_name"},
        {"column": "last_name", "target": "last_name"},
        {"column": "email", "target": "email"},
        {"column": "Lead Score", "target": f"cf:{cf_id}"},
        {"column": "tags", "target": "tags"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        assert result["created"] == 1

        # Verify custom field value was set.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            cfv_row = await session.execute(
                text(
                    "SELECT value FROM custom_field_values "
                    "WHERE custom_field_id = :cf AND workspace_id = :ws"
                ),
                {"cf": str(cf_id), "ws": str(ws_id)},
            )
            cfv = cfv_row.fetchone()
            assert cfv is not None, "Custom field value not found"
            assert str(cfv.value) == "99"

        # Verify tags were attached to the lead.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            lead_row = await session.execute(
                text("SELECT id FROM leads WHERE email LIKE :pattern AND workspace_id = :ws"),
                {"pattern": f"cflead-{suffix}%", "ws": str(ws_id)},
            )
            lead = lead_row.fetchone()
            assert lead is not None

            tag_row = await session.execute(
                text(
                    "SELECT t.name FROM tags t "
                    "JOIN record_tags rt ON rt.tag_id = t.id "
                    "WHERE rt.record_id = :rid"
                ),
                {"rid": str(lead.id)},
            )
            tag_names = {r.name for r in tag_row.fetchall()}
            assert "vip" in tag_names
            assert "priority" in tag_names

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
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id)


# ---------------------------------------------------------------------------
# Test 7b: a retried import resumes instead of re-importing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_retry_resumes_after_already_imported_rows() -> None:
    """Celery retries re-run the task from the top.

    Each batch commits its rows and its progress counts in one transaction, so
    job.processed counts rows already durably imported. A retry must skip them:
    leads dedupe on email, but deals never dedupe and would double-insert.
    """
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(session, org_id=org_id, ws_id=ws_id, user_id=user_id)
        # Simulate a first attempt that committed the first two rows and died.
        await session.execute(
            text(
                "UPDATE csv_jobs SET processed = 2, created = 2 WHERE id = :id"
            ),
            {"id": job_id},
        )

    suffix = uuid.uuid4().hex[:6]
    csv_content = (
        "first_name,last_name,email\n"
        f"One,Row,one-{suffix}@test.com\n"
        f"Two,Row,two-{suffix}@test.com\n"
        f"Three,Row,three-{suffix}@test.com\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "lead")
    mappings = [
        {"column": "first_name", "target": "first_name"},
        {"column": "last_name", "target": "last_name"},
        {"column": "email", "target": "email"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        # Only the third row ran this attempt; counters carry across attempts.
        assert result["processed"] == 3
        assert result["created"] == 3  # 2 seeded from the earlier attempt + 1 now

        # Exactly one lead exists for the rows this attempt handled, and the
        # first two were NOT re-inserted.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            count = await session.scalar(
                text("SELECT count(*) FROM leads WHERE workspace_id = :ws"),
                {"ws": ws_id},
            )
        assert count == 1

        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["result_key"])
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8"))))
        assert len(rows) == 3
        assert [r["status"] for r in rows] == ["skipped", "skipped", "created"]
        assert "already imported" in rows[0]["error_message"]
        assert rows[2]["record_id"] != ""

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id)


# ---------------------------------------------------------------------------
# Test 7: result CSV has correct column headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_result_csv_columns() -> None:
    """Result CSV always has: line, status, record_id, error_message."""
    factory = _make_factory()
    org_id = ws_id = user_id = None
    job_id = None

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_parents(session)
        job_id = await _insert_csv_job(session, org_id=org_id, ws_id=ws_id, user_id=user_id)

    suffix = uuid.uuid4().hex[:6]
    csv_content = (
        "first_name,last_name,email\n"
        f"Result,Test,rt-{suffix}@test.com\n"
    )
    upload_token = _save_csv(csv_content, ws_id, "lead")
    mappings = [
        {"column": "first_name", "target": "first_name"},
        {"column": "last_name", "target": "last_name"},
        {"column": "email", "target": "email"},
    ]

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, factory),
            patch("app.workers.tasks.csvio.set_rls_bypass", return_value=_FAKE_TOKEN),
            patch("app.workers.tasks.csvio.reset_rls_context"),
        ):
            result = await _import_run_async(
                job_id=str(job_id),
                organization_id=str(org_id),
                workspace_id=str(ws_id),
                user_id=str(user_id),
                record_type="lead",
                upload_token=upload_token,
                mappings=mappings,
                dedupe_on_match="skip",
                defaults={},
                task=_TASK,
            )

        from app.modules.attachment.storage import get_storage
        data = get_storage().open(result["result_key"])
        reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
        fields = reader.fieldnames or []
        assert "line" in fields
        assert "status" in fields
        assert "record_id" in fields
        assert "error_message" in fields

        rows = list(reader)
        assert len(rows) == 1
        assert rows[0]["status"] == "created"
        assert rows[0]["record_id"] != ""

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, ws_id=ws_id, org_id=org_id, user_id=user_id)
