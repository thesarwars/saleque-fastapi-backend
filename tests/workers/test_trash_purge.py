"""Unit tests for the trash-purge Celery task (EPIC-16, STORY-061, T9).

All DB/session interactions are mocked — no real DB needed for unit tests.
Integration tests (``@pytest.mark.integration``) require a live Postgres instance.

Design
------
Phase 1 (enumeration) uses a raw-SQL session with RLS bypass to discover stale
rows grouped by (organization_id, workspace_id).

Phase 2 (delete) opens a fresh ``worker_session_factory`` session per (org, ws)
group, applies ``RlsContext(bypass=False)`` INSIDE ``session.begin()``, then
calls each service's ``hard_delete`` and writes a normalised ``record.purged``
audit row — both in the same transaction.

Dry-run mode counts rows and logs them without calling hard_delete or writing
audit rows.

UUIDs use ``uuid.uuid7()`` per project convention.
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers — fake session / context-manager factory
# ---------------------------------------------------------------------------


def _uuid7() -> uuid.UUID:
    return uuid.uuid7()


def _make_stale_row(
    kind: str,
    *,
    org_id: uuid.UUID | None = None,
    ws_id: uuid.UUID | None = None,
    record_id: uuid.UUID | None = None,
    deleted_at_days_ago: int = 35,
) -> tuple[Any, Any, Any]:
    """Return a (id, organization_id, workspace_id) tuple as fetchall would."""
    rid = record_id or _uuid7()
    oid = org_id or _uuid7()
    wid = ws_id or _uuid7()
    return (str(rid), str(oid), str(wid))


def _build_phase1_session(rows_by_kind: dict[str, list[tuple]]):
    """Return a mock session whose execute() feeds phase-1 rows in table order.

    ``rows_by_kind`` is keyed by table name: "leads", "accounts", "deal", "tasks",
    "activities".  The order matches ``_KIND_TABLE`` iteration order in the worker.
    """
    table_order = ["leads", "accounts", "deals", "tasks", "activities"]

    results_iter = iter(
        [
            _make_execute_result(rows_by_kind.get(t, []))
            for t in table_order
        ]
    )

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=lambda *a, **kw: next(results_iter))

    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin = MagicMock(return_value=begin_cm)

    factory_cm = AsyncMock()
    factory_cm.__aenter__ = AsyncMock(return_value=mock_session)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    mock_factory = MagicMock(return_value=factory_cm)
    return mock_factory, mock_session


def _make_execute_result(rows: list[tuple]) -> MagicMock:
    result = MagicMock()
    result.fetchall.return_value = rows
    return result


def _build_phase2_session() -> tuple[MagicMock, AsyncMock]:
    """Return a (factory, session) mock for phase-2 delete sessions."""
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=_make_execute_result([]))

    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin = MagicMock(return_value=begin_cm)

    factory_cm = AsyncMock()
    factory_cm.__aenter__ = AsyncMock(return_value=mock_session)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    mock_factory = MagicMock(return_value=factory_cm)
    return mock_factory, mock_session


# ---------------------------------------------------------------------------
# Test: dry-run counts but does NOT delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_counts_but_does_not_delete() -> None:
    """Dry-run mode returns would_purge counts, calls NO hard_delete, writes NO audit."""
    org_id = _uuid7()
    ws_id = _uuid7()
    lead_id = _uuid7()
    deal_id = _uuid7()

    lead_row = (str(lead_id), str(org_id), str(ws_id))
    deal_row = (str(deal_id), str(org_id), str(ws_id))

    rows_by_kind = {
        "leads": [lead_row],
        "deals": [deal_row],
    }

    # Phase 1 factory (enumeration) — only called once in dry-run
    phase1_factory, phase1_session = _build_phase1_session(rows_by_kind)
    # Phase 2 factory must NOT be called in dry-run — same mock for simplicity;
    # we assert hard_delete is never called.
    mock_hard_delete = AsyncMock()
    mock_audit_record = AsyncMock()

    with (
        patch("app.workers.tasks.trash_purge.worker_session_factory", phase1_factory),
        patch("app.workers.tasks.trash_purge.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.trash_purge.reset_rls_context"),
        patch("app.workers.tasks.trash_purge.apply_session_rls", new_callable=AsyncMock),
        patch("app.modules.lead.service.LeadService.hard_delete", mock_hard_delete),
        patch("app.modules.deal.service.DealService.hard_delete", mock_hard_delete),
        patch("app.modules.audit_log.service.AuditLogService.record", mock_audit_record),
    ):
        from app.workers.tasks.trash_purge import _purge_async

        result = await _purge_async(dry_run=True)

    # Should return dry_run summary
    assert result["dry_run"] is True
    assert result["total"] == 2
    assert result["would_purge"]["lead"] == 1
    assert result["would_purge"]["deal"] == 1

    # hard_delete MUST NOT be called in dry-run
    mock_hard_delete.assert_not_awaited()
    # audit record MUST NOT be written in dry-run
    mock_audit_record.assert_not_awaited()


# ---------------------------------------------------------------------------
# Test: real run calls hard_delete for stale rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_run_calls_hard_delete_for_stale_rows() -> None:
    """Real run calls hard_delete for stale rows and writes record.purged audit."""
    org_id = _uuid7()
    ws_id = _uuid7()
    lead_id = _uuid7()

    lead_row = (str(lead_id), str(org_id), str(ws_id))
    rows_by_kind = {"leads": [lead_row]}

    # Two separate sessions: phase1 (enumeration) + phase2 (delete).
    # We use a call counter to route calls to the correct mock.
    phase1_factory, _phase1_session = _build_phase1_session(rows_by_kind)
    phase2_factory, _phase2_session = _build_phase2_session()

    call_count = {"n": 0}
    real_factories = [phase1_factory, phase2_factory]

    def _routing_factory():
        idx = call_count["n"]
        call_count["n"] += 1
        return real_factories[min(idx, len(real_factories) - 1)]()

    mock_hard_delete = AsyncMock()
    mock_audit_record = AsyncMock()
    rls_calls: list[dict] = []

    async def _spy_apply_rls(session, ctx=None):
        rls_calls.append({
            "bypass": ctx.bypass if ctx else None,
            "org": str(ctx.organization_id) if ctx else None,
            "ws": str(ctx.workspace_id) if ctx else None,
            "user_id": ctx.user_id if ctx else None,
        })

    with (
        patch(
            "app.workers.tasks.trash_purge.worker_session_factory",
            side_effect=_routing_factory,
        ),
        patch("app.workers.tasks.trash_purge.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.trash_purge.reset_rls_context"),
        patch(
            "app.workers.tasks.trash_purge.apply_session_rls",
            side_effect=_spy_apply_rls,
        ),
        patch("app.modules.lead.service.LeadService.hard_delete", mock_hard_delete),
        patch("app.modules.audit_log.service.AuditLogService.record", mock_audit_record),
    ):
        from app.workers.tasks.trash_purge import _purge_async

        result = await _purge_async(dry_run=False)

    # Verify counts
    assert result["total"] == 1
    assert result["purged"]["lead"] == 1

    # Verify hard_delete was called with correct ids
    mock_hard_delete.assert_awaited_once()
    hd_kwargs = mock_hard_delete.await_args.kwargs
    assert hd_kwargs["workspace_id"] == ws_id
    assert hd_kwargs["organization_id"] == org_id
    assert hd_kwargs["actor_user_id"] is None

    # Verify normalised record.purged audit row was written
    mock_audit_record.assert_awaited_once()
    audit_kwargs = mock_audit_record.await_args.kwargs
    assert audit_kwargs["action"] == "record.purged"
    assert audit_kwargs["organization_id"] == org_id
    assert audit_kwargs["user_id"] is None
    assert audit_kwargs["metadata"]["kind"] == "lead"
    assert audit_kwargs["metadata"]["id"] == str(lead_id)
    assert audit_kwargs["metadata"]["workspace_id"] == str(ws_id)

    # Verify apply_session_rls was called with bypass=False (phase-2 call)
    phase2_rls_calls = [c for c in rls_calls if c["bypass"] is False]
    assert phase2_rls_calls, (
        f"apply_session_rls must be called with bypass=False inside session.begin(). "
        f"All calls: {rls_calls!r}"
    )
    assert phase2_rls_calls[0]["org"] == str(org_id)
    assert phase2_rls_calls[0]["ws"] == str(ws_id)
    assert phase2_rls_calls[0]["user_id"] is None


# ---------------------------------------------------------------------------
# Test: fresh rows (< 30 days) are NOT purged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_rows_are_not_purged() -> None:
    """Rows deleted less than 30 days ago must NOT be purged.

    Phase-1 raw SQL filters by deleted_at < cutoff.  When the enumeration
    returns empty (no stale rows), hard_delete is never called.
    """
    # All tables return empty — simulates no rows older than 30 days
    rows_by_kind: dict[str, list] = {}
    phase1_factory, _ = _build_phase1_session(rows_by_kind)
    mock_hard_delete = AsyncMock()

    with (
        patch("app.workers.tasks.trash_purge.worker_session_factory", phase1_factory),
        patch("app.workers.tasks.trash_purge.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.trash_purge.reset_rls_context"),
        patch("app.workers.tasks.trash_purge.apply_session_rls", new_callable=AsyncMock),
        patch("app.modules.lead.service.LeadService.hard_delete", mock_hard_delete),
    ):
        from app.workers.tasks.trash_purge import _purge_async

        result = await _purge_async(dry_run=False)

    assert result["total"] == 0
    mock_hard_delete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Test: multiple (org, ws) groups — each gets its own RLS-scoped session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_workspace_groups_each_get_rls_context() -> None:
    """Two workspaces in the stale set must each get a separate RLS context."""
    org_a = _uuid7()
    ws_a = _uuid7()
    lead_a = _uuid7()

    org_b = _uuid7()
    ws_b = _uuid7()
    lead_b = _uuid7()

    rows_by_kind = {
        "leads": [
            (str(lead_a), str(org_a), str(ws_a)),
            (str(lead_b), str(org_b), str(ws_b)),
        ],
    }

    phase1_factory, _ = _build_phase1_session(rows_by_kind)

    # Phase-2 sessions: one per (org, ws) group → 2 calls
    phase2a_factory, _ = _build_phase2_session()
    phase2b_factory, _ = _build_phase2_session()

    call_count = {"n": 0}
    phases = [phase1_factory, phase2a_factory, phase2b_factory]

    def _routing_factory():
        idx = call_count["n"]
        call_count["n"] += 1
        return phases[min(idx, len(phases) - 1)]()

    rls_calls: list[dict] = []

    async def _spy_apply_rls(session, ctx=None):
        rls_calls.append({
            "bypass": ctx.bypass if ctx else None,
            "ws": str(ctx.workspace_id) if ctx else None,
        })

    mock_hard_delete = AsyncMock()
    mock_audit_record = AsyncMock()

    with (
        patch(
            "app.workers.tasks.trash_purge.worker_session_factory",
            side_effect=_routing_factory,
        ),
        patch("app.workers.tasks.trash_purge.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.trash_purge.reset_rls_context"),
        patch(
            "app.workers.tasks.trash_purge.apply_session_rls",
            side_effect=_spy_apply_rls,
        ),
        patch("app.modules.lead.service.LeadService.hard_delete", mock_hard_delete),
        patch("app.modules.audit_log.service.AuditLogService.record", mock_audit_record),
    ):
        from app.workers.tasks.trash_purge import _purge_async

        result = await _purge_async(dry_run=False)

    assert result["total"] == 2

    # Two phase-2 RLS calls (bypass=False), one per workspace
    phase2_rls = [c for c in rls_calls if c["bypass"] is False]
    assert len(phase2_rls) == 2, (
        f"Expected 2 RLS contexts (one per workspace), got: {phase2_rls!r}"
    )
    applied_ws = {c["ws"] for c in phase2_rls}
    assert str(ws_a) in applied_ws
    assert str(ws_b) in applied_ws

    # hard_delete called once per stale record
    assert mock_hard_delete.await_count == 2


# ---------------------------------------------------------------------------
# Test: worker_session_factory (NullPool) is used, NOT async_session_factory
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_uses_worker_session_factory_not_async_session_factory() -> None:
    """Confirm the worker patches worker_session_factory (NullPool-safe).

    The test patches the symbol in the trash_purge module namespace.
    If the worker imports ``async_session_factory`` (the pooled variant) the
    patch target would be wrong and the mock would not intercept the call.
    We verify by asserting the patched factory is what the worker opens.
    """
    phase1_factory, _ = _build_phase1_session({})

    with (
        patch(
            "app.workers.tasks.trash_purge.worker_session_factory",
            phase1_factory,
        ) as mock_factory,
        patch("app.workers.tasks.trash_purge.set_rls_bypass", return_value=object()),
        patch("app.workers.tasks.trash_purge.reset_rls_context"),
        patch("app.workers.tasks.trash_purge.apply_session_rls", new_callable=AsyncMock),
    ):
        from app.workers.tasks.trash_purge import _purge_async

        await _purge_async(dry_run=True)

    # The phase-1 factory (patched at worker_session_factory) must have been called.
    assert mock_factory.called, (
        "worker_session_factory was not called — the worker is using a different "
        "session factory.  It MUST use worker_session_factory (NullPool), "
        "NOT async_session_factory."
    )


# ---------------------------------------------------------------------------
# Integration test — requires live Postgres
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_integration_stale_purged_fresh_retained() -> None:
    """A >30d soft-deleted lead is purged; a <30d one is retained.

    Requires the backend Postgres to be reachable at localhost:5432.
    """
    import contextlib

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    _DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _set_bypass(session: AsyncSession) -> None:
        await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))

    # Seed: org / workspace / user
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()
    slug = f"trash-purge-it-{uuid.uuid4().hex[:8]}"

    stale_lead_id = uuid.uuid7()  # deleted 40 days ago — should be purged
    fresh_lead_id = uuid.uuid7()  # deleted 5 days ago  — should be retained

    try:
        async with factory() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text(
                    "INSERT INTO users "
                    "(id, email, first_name, last_name, full_name, status, created_at, updated_at) "
                    "VALUES (:id, :email, 'Test', '', 'Test', 'active', now(), now())"
                ),
                {"id": str(user_id), "email": f"{slug}@test.example.com"},
            )
            await session.execute(
                text(
                    "INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at) "
                    "VALUES (:id, :name, :slug, :owner, now(), now())"
                ),
                {"id": str(org_id), "name": "PurgeTestOrg", "slug": f"org-{slug}", "owner": str(user_id)},
            )
            await session.execute(
                text(
                    "INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at) "
                    "VALUES (:id, :org, :name, :slug, now(), now())"
                ),
                {"id": str(ws_id), "org": str(org_id), "name": "PurgeTestWS", "slug": f"ws-{slug}"},
            )
            # Stale lead: deleted_at = 40 days ago
            await session.execute(
                text(
                    "INSERT INTO leads (id, organization_id, workspace_id, owner_user_id, "
                    "first_name, last_name, full_name, source, status, currency, "
                    "deleted_at, created_at, updated_at) "
                    "VALUES (:id, :org, :ws, :owner, 'Stale', 'Lead', 'Stale Lead', 'Website', "
                    "'Natural', 'USD', "
                    "now() - interval '40 days', now() - interval '41 days', now() - interval '41 days')"
                ),
                {"id": str(stale_lead_id), "org": str(org_id), "ws": str(ws_id), "owner": str(user_id)},
            )
            # Fresh lead: deleted_at = 5 days ago (within retention window)
            await session.execute(
                text(
                    "INSERT INTO leads (id, organization_id, workspace_id, owner_user_id, "
                    "first_name, last_name, full_name, source, status, currency, "
                    "deleted_at, created_at, updated_at) "
                    "VALUES (:id, :org, :ws, :owner, 'Fresh', 'Lead', 'Fresh Lead', 'Website', "
                    "'Natural', 'USD', "
                    "now() - interval '5 days', now() - interval '10 days', now() - interval '10 days')"
                ),
                {"id": str(fresh_lead_id), "org": str(org_id), "ws": str(ws_id), "owner": str(user_id)},
            )

        # Run the actual purge worker
        from app.workers.tasks.trash_purge import _purge_async
        result = await _purge_async(dry_run=False)

        # At least the stale lead must have been purged
        assert result["purged"]["lead"] >= 1

        # Verify stale lead is gone
        async with factory() as session, session.begin():
            await _set_bypass(session)
            r = await session.execute(
                text("SELECT id FROM leads WHERE id = :id"), {"id": str(stale_lead_id)}
            )
            assert r.scalar_one_or_none() is None, "Stale lead must be purged"

            # Verify fresh lead is still present
            r2 = await session.execute(
                text("SELECT id FROM leads WHERE id = :id"), {"id": str(fresh_lead_id)}
            )
            assert r2.scalar_one_or_none() is not None, "Fresh lead must NOT be purged"

    finally:
        # Cleanup: remove any remaining test data
        async with factory() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text("DELETE FROM leads WHERE workspace_id = :ws"), {"ws": str(ws_id)}
            )
            await session.execute(
                text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)}
            )
            await session.execute(
                text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)}
            )
            await session.execute(
                text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)}
            )
        await engine.dispose()
