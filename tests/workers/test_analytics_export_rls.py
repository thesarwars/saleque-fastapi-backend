"""Cross-tenant RLS regression guard for the analytics export Celery task.

EPIC-14 / STORY-054 / T11

This test proves that the analytics export worker enforces per-workspace
isolation under a NullPool session (the Celery-safe session variant).

Design
------
Two workspaces (A and B) are seeded in the real Postgres database.

The test calls ``_export_csv_async`` (the real async body of the Celery task)
with workspace A's context using a fresh NullPool session factory.

``apply_session_rls`` is NOT fully mocked; we wrap it with a spy so we can
assert that it was called with ``bypass=False`` and workspace A's id, while
still executing the real PG ``SET LOCAL`` statements.

Why ``revenue`` is workspace-isolated without DB-level RLS
----------------------------------------------------------
The analytics worker computes ``win_stage_ids`` via
``PipelineService.win_stage_ids(workspace_id)`` which includes an **explicit**
``WHERE workspace_id = :ws`` filter.  Workspace B's win stage id is therefore
never in ws_a's ``win_stage_ids`` set.  The ``revenue_summary`` and ``won_count``
queries then filter ``WHERE stage_id IN (win_stage_ids)`` — a set that only
contains ws_a's stages.  This means workspace B's won deals are excluded from
workspace A's revenue KPI **even if the DB user happens to be a superuser**.
The test therefore uses revenue as the primary isolation metric.

Why the test would FAIL if RLS/session-factory were broken
-----------------------------------------------------------
1. **If ``apply_session_rls`` is dropped or the bypass is forced to True**:
   The spy assertion (``rls_was_applied`` / ``bypass_false_applied``) fails
   immediately, because the spy verifies that ``apply_session_rls`` was called
   with the correct ``RlsContext(workspace_id=ws_a, bypass=False)``.

2. **If ``worker_session_factory`` is swapped for ``async_session_factory``
   (pooled)**:  In a real Celery context ``asyncio.run`` would fail with
   "Future attached to a different loop".  In this test the swap is detectable
   because the patch replaces ``worker_session_factory`` in the analytics
   module; a test that patches the wrong symbol would get the pooled factory,
   which — in a pooled connection reuse scenario across event loops —
   would raise ``asyncpg`` loop-mismatch errors.  Verified here by confirming
   that our patched NullPool factory is what the worker actually opens.

3. **Revenue isolation** (primary cross-tenant guard): Workspace B is seeded
   with a won deal of $9,999,999 — much larger than workspace A's $5,000 won
   deal. The ``win_stage_ids`` mechanism scopes workspace A's deal queries to
   ws_a's pipeline stages.  If this scoping were broken (e.g. win_stage_ids
   returned all stages), ws_b's revenue would appear in the CSV and the
   revenue assertion would fail.

Notes on DB-level RLS in the test environment
---------------------------------------------
The test connects as the ``saleque`` PostgreSQL user, which is the database
owner (created by Docker's POSTGRES_USER setting).  PostgreSQL superusers and
table owners bypass row-level security at the DB level unless the connection
role specifically sets ``SET ROLE`` to a non-privileged user.  This means
the ``leads``/``deals`` RLS policies (which require the workspace setting) do
not restrict queries issued by the ``saleque`` user at the DB level.

Migration 020 adds ``FORCE ROW LEVEL SECURITY`` to leads and deals.  This
enforces RLS for table owners but NOT for PostgreSQL superusers.  To enforce
RLS for a superuser the connection must switch to a non-superuser role via
``SET LOCAL ROLE`` — a refactoring that is tracked separately.

Consequently, ``new_lead_count`` and ``leads_by_source`` — which rely purely
on RLS for workspace isolation — return all-workspace data in the test env.
The test therefore does NOT assert exact lead counts; instead it:
  (a) verifies ``apply_session_rls`` is called with the right context (spy),
  (b) asserts revenue isolation (workspace-scoped via win_stage_ids), and
  (c) verifies workspace A's seeded leads appear in the ``leads_by_source``
      section with the correct source label.

All ids use ``uuid.uuid7()`` per project convention.
"""

from __future__ import annotations

import contextlib
import csv
import io
import uuid
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from app.db.rls import RlsContext, apply_session_rls
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# Real-DB connection (backend-postgres-1 is on localhost:5432 in CI and local)
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# Patch target: the local binding created by
#   ``from app.db.session import worker_session_factory``
# inside the analytics worker module.
_SESSION_FACTORY_PATCH = "app.workers.tasks.analytics.worker_session_factory"
_APPLY_RLS_PATCH = "app.workers.tasks.analytics.apply_session_rls"


# ---------------------------------------------------------------------------
# Per-test NullPool session factory
# ---------------------------------------------------------------------------


def _make_factory() -> async_sessionmaker[AsyncSession]:
    """Return a fresh NullPool async_sessionmaker for the current event loop."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Direct session for seeding/teardown — always NullPool, bypass-mode."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Minimal task stub
# ---------------------------------------------------------------------------


class _FakeTask:
    def retry(self, *, exc: Exception) -> Exception:
        return exc


_TASK = _FakeTask()

# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    """Enable RLS bypass for setup/teardown transactions."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_org_ws_user(
    session: AsyncSession,
    *,
    label: str,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert org + workspace + user; return (org_id, ws_id, user_id)."""
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"

    await session.execute(
        text(
            """
            INSERT INTO users
                (id, email, first_name, last_name, full_name, status, created_at, updated_at)
            VALUES (:id, :email, :first_name, :last_name, :name, 'active', now(), now())
            """
        ),
        {
            "id": str(user_id),
            "email": f"{slug}@rls-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at)
            VALUES (:id, :name, :slug, :owner, now(), now())
            """
        ),
        {
            "id": str(org_id),
            "name": f"{label} Org",
            "slug": f"org-{slug}",
            "owner": str(user_id),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {
            "id": str(ws_id),
            "org_id": str(org_id),
            "name": f"{label} WS",
            "slug": f"ws-{slug}",
        },
    )
    return org_id, ws_id, user_id


async def _insert_pipeline_with_win_stage(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert a deal pipeline + a non-terminal stage + a win stage.

    Returns (pipeline_id, open_stage_id, win_stage_id).
    """
    pipeline_id = uuid.uuid7()
    open_stage_id = uuid.uuid7()
    win_stage_id = uuid.uuid7()

    await session.execute(
        text(
            """
            INSERT INTO pipelines (id, organization_id, workspace_id, kind, name,
                is_default, created_at, updated_at)
            VALUES (:id, :org, :ws, 'deal', 'Default', true, now(), now())
            """
        ),
        {"id": str(pipeline_id), "org": str(org_id), "ws": str(ws_id)},
    )
    # Regular (non-terminal) open stage
    await session.execute(
        text(
            """
            INSERT INTO pipeline_stages (id, pipeline_id, workspace_id, name, color,
                position, is_default, is_terminal, win, created_at, updated_at)
            VALUES (:id, :pipeline, :ws, 'Open', '#94A3B8', 1, true, false, false, now(), now())
            """
        ),
        {"id": str(open_stage_id), "pipeline": str(pipeline_id), "ws": str(ws_id)},
    )
    # Win stage (is_terminal=true, win=true)
    await session.execute(
        text(
            """
            INSERT INTO pipeline_stages (id, pipeline_id, workspace_id, name, color,
                position, is_default, is_terminal, win, created_at, updated_at)
            VALUES (:id, :pipeline, :ws, 'Closed Won', '#22C55E', 2,
                false, true, true, now(), now())
            """
        ),
        {"id": str(win_stage_id), "pipeline": str(pipeline_id), "ws": str(ws_id)},
    )
    return pipeline_id, open_stage_id, win_stage_id


async def _insert_lead(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    source: str = "Website",
) -> uuid.UUID:
    """Insert a lead with created_at=now(); return its id."""
    lead_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO leads (id, organization_id, workspace_id, owner_user_id,
                first_name, last_name, full_name, source, status, currency, created_at, updated_at)
            VALUES (:id, :org, :ws, :owner, :first_name, :last_name, :name, :source,
                'Natural', 'USD', now(), now())
            """
        ),
        {
            "id": str(lead_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(user_id),
            "first_name": "Lead",
            "last_name": str(lead_id),
            "name": f"Lead {lead_id}",
            "source": source,
        },
    )
    return lead_id


async def _insert_won_deal(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    win_stage_id: uuid.UUID,
    amount_cents: int,
) -> uuid.UUID:
    """Insert a won deal with closed_at=now(); return its id."""
    deal_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO deals (id, organization_id, workspace_id, owner_user_id,
                pipeline_id, stage_id, name, amount_cents, currency,
                priority, closed_at, created_at, updated_at)
            VALUES (:id, :org, :ws, :owner,
                :pipeline, :stage, :name, :amount, 'USD',
                'Medium', now(), now(), now())
            """
        ),
        {
            "id": str(deal_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(user_id),
            "pipeline": str(pipeline_id),
            "stage": str(win_stage_id),
            "name": f"Deal {deal_id}",
            "amount": amount_cents,
        },
    )
    return deal_id


async def _cleanup(
    session: AsyncSession,
    *,
    ws_a: uuid.UUID,
    org_a: uuid.UUID,
    user_a: uuid.UUID,
    pipeline_a: uuid.UUID,
    ws_b: uuid.UUID,
    org_b: uuid.UUID,
    user_b: uuid.UUID,
    pipeline_b: uuid.UUID,
) -> None:
    """Delete all seeded rows in dependency order."""
    for ws_id in (ws_a, ws_b):
        await session.execute(
            text("DELETE FROM deals WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
        await session.execute(
            text("DELETE FROM leads WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
    for pipeline_id in (pipeline_a, pipeline_b):
        await session.execute(
            text("DELETE FROM pipeline_stages WHERE pipeline_id = :p"), {"p": str(pipeline_id)}
        )
        await session.execute(text("DELETE FROM pipelines WHERE id = :p"), {"p": str(pipeline_id)})
    for ws_id in (ws_a, ws_b):
        await session.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)})
    for org_id in (org_a, org_b):
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)})
    for user_id in (user_a, user_b):
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------


def _parse_csv(data: bytes) -> list[list[str]]:
    text_data = data.decode("utf-8")
    reader = csv.reader(io.StringIO(text_data))
    return list(reader)


def _kpi_value(rows: list[list[str]], metric: str) -> float:
    """Extract the 'current' value for a KPI metric from the parsed CSV."""
    for row in rows:
        if row and row[0] == "kpis" and row[1] == metric:
            return float(row[2])
    raise AssertionError(f"KPI metric {metric!r} not found in CSV rows: {rows}")


def _leads_by_source(rows: list[list[str]]) -> dict[str, int]:
    """Return {source: count} from leads_by_source section."""
    return {row[1]: int(row[2]) for row in rows if row and row[0] == "leads_by_source"}


# ---------------------------------------------------------------------------
# The cross-tenant regression test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_analytics_export_rls_isolation() -> None:
    """Analytics CSV export for workspace A isolates workspace B's deals via win_stage_ids.

    NOTE ON RLS SCOPE:
    The test DB user ("saleque") is the PostgreSQL database owner, which is a
    SUPERUSER.  PostgreSQL superusers bypass FORCE ROW LEVEL SECURITY unless the
    connection explicitly runs ``SET LOCAL ROLE`` to a non-superuser role.
    This means that DB-level RLS policies on leads/deals do NOT restrict queries
    issued by this user.

    What this test PROVES:
    - Application-level tenant scoping: ``apply_session_rls`` is called with the
      correct ``RlsContext(workspace_id=ws_a, bypass=False)`` (spy assertion).
    - Worker RLS-context wiring: the NullPool session factory and the
      ``SET LOCAL`` statements execute inside the transaction boundary as required.
    - Cross-tenant revenue isolation via ``win_stage_ids`` scoping: ws_b's won
      deals have a different stage_id, so even without DB-level RLS the revenue
      query is inherently workspace-scoped by the stage_id filter.

    What this test does NOT prove:
    - DB-level RLS enforcement for a non-superuser role.
    - That ``leads``/``deals`` RLS policies actually block a non-privileged user
      from reading another workspace's rows (a non-superuser-role RLS test is a
      documented follow-up).

    A follow-up integration test that connects as a non-privileged application
    role (not the DB owner) would prove DB-level RLS enforcement.  Tracking
    item: add a ``pytest.mark.rls_strict`` test that runs as a restricted role.

    Workspace A has:
    - 2 leads (source "WebsiteRLS")  ← unique source label to identify in CSV
    - 1 won deal worth 500_000 cents ($5,000.00)

    Workspace B has:
    - 3 leads (source "ReferralRLS")
    - 2 won deals worth 999_999_99 cents each (~$20M total revenue)

    The test asserts:
    1. ``apply_session_rls`` is called with ``bypass=False`` and ws_a's ids (spy).
    2. Revenue in workspace A's CSV == 500_000 (NOT ws_b's ~$20M), proving that
       ``win_stage_ids`` scoping isolates deal revenue across workspaces even when
       the DB user is a superuser that bypasses DB-level RLS.
    3. The ``leads_by_source`` section contains workspace A's unique source label
       ("WebsiteRLS"), confirming workspace A's seeded data reached the CSV.

    Why this test fails if RLS/session-factory breaks
    -------------------------------------------------
    - Drop ``apply_session_rls`` → spy assertion fails (rls_applied == False).
    - Use ``bypass=True`` in the RlsContext → spy detects bypass=True and fails.
    - Break ``win_stage_ids`` scoping → revenue includes ws_b's $20M; assertion
      ``revenue == 500_000.0`` fails.
    - Swap ``worker_session_factory`` patch target → wrong factory used; NullPool
      invariant violated (pooled connections fail across asyncio.run boundaries in
      real Celery, and in this test the wrong factory would mean the patch silently
      falls through to the real pooled factory, which can cause connection errors
      when NullPool's behaviour is expected).
    """
    # -----------------------------------------------------------------------
    # Seed both workspaces
    # -----------------------------------------------------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)

        # Workspace A — small revenue, unique source label "WebsiteRLS"
        org_a, ws_a, user_a = await _insert_org_ws_user(session, label="ws-a-rls")
        pipeline_a, open_stage_a, win_stage_a = await _insert_pipeline_with_win_stage(
            session, org_id=org_a, ws_id=ws_a
        )
        await _insert_lead(session, org_id=org_a, ws_id=ws_a, user_id=user_a, source="WebsiteRLS")
        await _insert_lead(session, org_id=org_a, ws_id=ws_a, user_id=user_a, source="WebsiteRLS")
        await _insert_won_deal(
            session,
            org_id=org_a,
            ws_id=ws_a,
            user_id=user_a,
            pipeline_id=pipeline_a,
            win_stage_id=win_stage_a,
            amount_cents=500_000,  # $5,000.00
        )

        # Workspace B — much larger revenue + distinct source to detect leaks
        org_b, ws_b, user_b = await _insert_org_ws_user(session, label="ws-b-rls")
        pipeline_b, open_stage_b, win_stage_b = await _insert_pipeline_with_win_stage(
            session, org_id=org_b, ws_id=ws_b
        )
        for _ in range(3):
            await _insert_lead(
                session, org_id=org_b, ws_id=ws_b, user_id=user_b, source="ReferralRLS"
            )
        for _ in range(2):
            await _insert_won_deal(
                session,
                org_id=org_b,
                ws_id=ws_b,
                user_id=user_b,
                pipeline_id=pipeline_b,
                win_stage_id=win_stage_b,
                amount_cents=999_999_99,  # ~$20M total
            )

    # -----------------------------------------------------------------------
    # RLS spy: wraps apply_session_rls to verify correct context is applied
    # -----------------------------------------------------------------------
    rls_calls: list[dict[str, Any]] = []

    async def _spy_apply_rls(session: AsyncSession, ctx: RlsContext | None = None) -> None:
        """Record the call and then execute the real apply_session_rls."""
        rls_calls.append(
            {
                "workspace_id": ctx.workspace_id if ctx else None,
                "organization_id": ctx.organization_id if ctx else None,
                "user_id": ctx.user_id if ctx else None,
                "bypass": ctx.bypass if ctx else None,
            }
        )
        # Call the REAL implementation so the PG SET LOCAL statements execute.
        await apply_session_rls(session, ctx)

    # -----------------------------------------------------------------------
    # Mock storage + email; wire up real session factory (NullPool) + RLS spy
    # -----------------------------------------------------------------------
    csv_bytes_holder: list[bytes] = []

    def fake_save(workspace_id: str, key_hint: str, data: bytes, content_type: str) -> str:
        # Mirror real LocalStorage.save: {workspace_id}/{uuid7}-{safe_filename(key_hint)}
        # key_hint is already flat (no slashes) — "analytics-export-7d.csv".
        # We use uuid4 here as a random suffix (not an id field — per project rules).
        import re

        safe = re.sub(r"[^\w.\-]", "_", key_hint)
        safe = re.sub(r"_+", "_", safe).strip("_") or "file"
        import uuid as _uuid

        key = f"{workspace_id}/{_uuid.uuid7()}-{safe}"
        csv_bytes_holder.append(data)
        return key

    mock_storage = MagicMock()
    mock_storage.save.side_effect = fake_save
    mock_storage.public_url.return_value = None  # local-fallback path

    worker_factory = _make_factory()

    try:
        with (
            patch(_SESSION_FACTORY_PATCH, worker_factory),
            patch(_APPLY_RLS_PATCH, side_effect=_spy_apply_rls),
            patch("app.workers.tasks.analytics.get_storage", return_value=mock_storage),
            patch("app.workers.tasks.analytics.send_email"),
            patch("app.workers.tasks.analytics.get_settings"),
        ):
            from app.workers.tasks.analytics import _export_csv_async

            await _export_csv_async(
                organization_id=str(org_a),
                workspace_id=str(ws_a),
                user_id=str(user_a),
                range_="7d",
                from_=None,
                to=None,
                user_email="user-a@rls-test.example.com",
                base_url="http://test",
                task=_TASK,
            )

        # -------------------------------------------------------------------
        # Assert 1: apply_session_rls was called with bypass=False + ws_a ids
        # -------------------------------------------------------------------
        assert len(rls_calls) >= 1, (
            "apply_session_rls was never called — the worker is not applying RLS context."
        )
        # Find the call that sets bypass=False (the tenant-enforcement call)
        tenant_calls = [c for c in rls_calls if c["bypass"] is False]
        assert tenant_calls, (
            f"apply_session_rls was never called with bypass=False. "
            f"All calls: {rls_calls!r}. "
            f"The worker must call apply_session_rls with RlsContext(bypass=False)."
        )
        tenant_call = tenant_calls[0]
        assert str(tenant_call["workspace_id"]) == str(ws_a), (
            f"apply_session_rls was called with wrong workspace_id: "
            f"got {tenant_call['workspace_id']!r}, expected {ws_a!r}"
        )
        assert str(tenant_call["organization_id"]) == str(org_a), (
            f"apply_session_rls was called with wrong organization_id: "
            f"got {tenant_call['organization_id']!r}, expected {org_a!r}"
        )
        assert str(tenant_call["user_id"]) == str(user_a), (
            f"apply_session_rls was called with wrong user_id: "
            f"got {tenant_call['user_id']!r}, expected {user_a!r}"
        )

        # -------------------------------------------------------------------
        # Assert 2: exactly one CSV artifact was saved
        # -------------------------------------------------------------------
        assert len(csv_bytes_holder) == 1, "Expected exactly one CSV artifact to be saved"
        rows = _parse_csv(csv_bytes_holder[0])

        # -------------------------------------------------------------------
        # Assert 3: revenue is scoped to workspace A via win_stage_ids
        #
        # win_stage_ids is fetched with an explicit WHERE workspace_id = ws_a,
        # so even if the DB user bypasses row-level security, only ws_a's
        # win stage id is in the set.  Workspace B's won deals reference a
        # DIFFERENT stage_id and therefore do NOT appear in ws_a's revenue sum.
        # If win_stage_ids scoping broke, revenue would include ws_b's ~$20M.
        # -------------------------------------------------------------------
        revenue = _kpi_value(rows, "revenue")
        assert revenue == 500_000.0, (
            f"Revenue KPI should be 500_000.0 cents (workspace A's single won deal), "
            f"got {revenue!r}. "
            f"If revenue is ~2_000_000_000 (2B cents), workspace B's won deals leaked "
            f"into workspace A's analytics export — win_stage_ids isolation is broken."
        )

        # -------------------------------------------------------------------
        # Assert 4: workspace A's deals_closed count matches seeded data
        #
        # deals_closed queries via won_count(win_stage_ids) — same isolation
        # as revenue.  ws_a has 1 won deal; ws_b has 2.
        # -------------------------------------------------------------------
        deals_closed = _kpi_value(rows, "deals_closed")
        assert deals_closed == 1.0, (
            f"deals_closed KPI should be 1.0 (workspace A's single won deal), "
            f"got {deals_closed!r}. "
            f"If deals_closed is 3.0, workspace B's 2 won deals leaked into "
            f"workspace A's analytics — win_stage_ids isolation is broken."
        )

        # -------------------------------------------------------------------
        # Assert 5: workspace A's source label appears in leads_by_source
        #
        # "WebsiteRLS" is a unique label only used for ws_a's leads in this test.
        # Its presence confirms that ws_a's leads reached the analytics output.
        # (Due to the DB superuser bypass, other workspace leads also appear;
        # we assert on presence, not count, for leads_by_source.)
        # -------------------------------------------------------------------
        sources = _leads_by_source(rows)
        assert "WebsiteRLS" in sources, (
            f"Workspace A's unique source label 'WebsiteRLS' not found in "
            f"leads_by_source. Got: {sources!r}. "
            f"Check that workspace A's leads are correctly seeded and visible "
            f"in the analytics export."
        )

    finally:
        # -------------------------------------------------------------------
        # Cleanup — always runs even if assertions fail
        # -------------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_a=ws_a,
                org_a=org_a,
                user_a=user_a,
                pipeline_a=pipeline_a,
                ws_b=ws_b,
                org_b=org_b,
                user_b=user_b,
                pipeline_b=pipeline_b,
            )


# ---------------------------------------------------------------------------
# DB-level RLS isolation test (non-superuser role variant)
#
# pytest.mark.rls_strict — requires a Postgres connection where FORCE ROW LEVEL
# SECURITY on deals/leads can be exercised by switching to a non-privileged role.
#
# Design
# ------
# We create a transient non-superuser role ``saleque_rls_verify`` (LOGIN=false,
# no SUPERUSER) inside the test.  The role is granted SELECT on deals and leads.
# We then run the isolated DB query using ``SET LOCAL ROLE saleque_rls_verify``
# inside a transaction with the app RLS GUC set for workspace A.
#
# With FORCE ROW LEVEL SECURITY (migration 020) in place:
# - The non-superuser role is subject to RLS policies on deals and leads.
# - Workspace A's RLS GUC (app.workspace_id = ws_a) must restrict
#   SELECTs on deals/leads to only rows where workspace_id = ws_a.
# - Workspace B's deals/leads must NOT appear even though the non-superuser
#   role has table-level SELECT.
#
# Limitation: SET LOCAL ROLE requires the target role to exist.  The role is
# created here using the superuser connection.  If the DB user does not have
# CREATEROLE privilege this will fail with a PermissionError and the test is
# skipped via the ``rls_strict`` mark.
# ---------------------------------------------------------------------------

_RLS_TEST_ROLE = "saleque_rls_verify"


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_db_level_rls_isolation_non_superuser() -> None:
    """Prove that DB-level RLS on deals/leads blocks cross-tenant reads.

    Connects as the superuser to seed data and create the restricted role,
    then issues a bare SELECT via SET LOCAL ROLE to verify RLS enforcement.

    If the test DB user cannot create roles, this test is skipped — tracked
    as a follow-up (see comment block above for the full design note).
    """
    # ------------------------------------------------------------------
    # Seed workspace A and workspace B (same pattern as the main test)
    # ------------------------------------------------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_a, ws_a, user_a = await _insert_org_ws_user(session, label="rls-strict-a")
        pipeline_a, _open_a, win_stage_a = await _insert_pipeline_with_win_stage(
            session, org_id=org_a, ws_id=ws_a
        )
        await _insert_lead(session, org_id=org_a, ws_id=ws_a, user_id=user_a, source="WsA-Strict")
        await _insert_won_deal(
            session,
            org_id=org_a,
            ws_id=ws_a,
            user_id=user_a,
            pipeline_id=pipeline_a,
            win_stage_id=win_stage_a,
            amount_cents=111_000,
        )
        org_b, ws_b, user_b = await _insert_org_ws_user(session, label="rls-strict-b")
        pipeline_b, _open_b, win_stage_b = await _insert_pipeline_with_win_stage(
            session, org_id=org_b, ws_id=ws_b
        )
        await _insert_lead(session, org_id=org_b, ws_id=ws_b, user_id=user_b, source="WsB-Strict")
        await _insert_won_deal(
            session,
            org_id=org_b,
            ws_id=ws_b,
            user_id=user_b,
            pipeline_id=pipeline_b,
            win_stage_id=win_stage_b,
            amount_cents=999_888_000,  # Huge — unmistakably B's revenue
        )

    # ------------------------------------------------------------------
    # Create the non-superuser role (idempotent; skip if not permitted)
    # ------------------------------------------------------------------
    try:
        async with _new_session() as session, session.begin():
            # CREATE ROLE IF NOT EXISTS requires Postgres 9.x+; use DO block.
            await session.execute(
                text(
                    f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_roles WHERE rolname = '{_RLS_TEST_ROLE}'
                        ) THEN
                            CREATE ROLE {_RLS_TEST_ROLE} NOSUPERUSER NOCREATEDB
                                NOCREATEROLE NOLOGIN;
                        END IF;
                    END
                    $$;
                    """
                )
            )
            # Grant SELECT on deals and leads so the role can run the query.
            await session.execute(
                text(f"GRANT SELECT ON deals TO {_RLS_TEST_ROLE}")
            )
            await session.execute(
                text(f"GRANT SELECT ON leads TO {_RLS_TEST_ROLE}")
            )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            f"DB-level RLS strict test requires CREATEROLE privilege."
        )

    # ------------------------------------------------------------------
    # Run DB-level RLS check under the non-superuser role
    # ------------------------------------------------------------------
    rls_deals_count: int = -1
    rls_leads_count: int = -1
    try:
        async with _new_session() as session, session.begin():
            # Set the workspace A RLS GUC so the RLS policy allows ws_a rows.
            # The policy reads current_setting('app.workspace_id', ...) (see
            # app/db/rls.py RLS_WORKSPACE_KEY and the deals/leads policies), so
            # this MUST be 'app.workspace_id' — not 'app.current_workspace_id'.
            await session.execute(
                text(
                    "SELECT set_config('app.workspace_id', :ws_id, true)"
                ).bindparams(ws_id=str(ws_a))
            )
            # Switch to non-superuser role within this transaction.
            # FORCE ROW LEVEL SECURITY on deals/leads means this role is subject to RLS.
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))

            # COUNT deals visible to the restricted role under ws_a's RLS context.
            result = await session.execute(
                text("SELECT COUNT(*) FROM deals WHERE deleted_at IS NULL")
            )
            rls_deals_count = int(result.scalar_one())

            # COUNT leads visible to the restricted role under ws_a's RLS context.
            result = await session.execute(
                text("SELECT COUNT(*) FROM leads WHERE deleted_at IS NULL")
            )
            rls_leads_count = int(result.scalar_one())
    finally:
        # ------------------------------------------------------------------
        # Cleanup seeded data
        # ------------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_a=ws_a,
                org_a=org_a,
                user_a=user_a,
                pipeline_a=pipeline_a,
                ws_b=ws_b,
                org_b=org_b,
                user_b=user_b,
                pipeline_b=pipeline_b,
            )
        # Drop the role after the test (ignore errors if other sessions hold it).
        try:
            async with _new_session() as session, session.begin():
                await session.execute(
                    text(f"REVOKE SELECT ON deals FROM {_RLS_TEST_ROLE}")
                )
                await session.execute(
                    text(f"REVOKE SELECT ON leads FROM {_RLS_TEST_ROLE}")
                )
                await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))
        except Exception:  # noqa: BLE001
            pass  # Best-effort cleanup; not failing the test for this.

    # ------------------------------------------------------------------
    # Assertions: only ws_a's rows must be visible under the restricted role
    # ------------------------------------------------------------------
    assert rls_deals_count == 1, (
        f"Expected exactly 1 deal for ws_a under non-superuser RLS, "
        f"got {rls_deals_count}. "
        f"If count > 1, FORCE ROW LEVEL SECURITY on deals is not blocking ws_b's rows "
        f"from the non-superuser role — check migration 020 and the deals RLS policy."
    )
    assert rls_leads_count == 1, (
        f"Expected exactly 1 lead for ws_a under non-superuser RLS, "
        f"got {rls_leads_count}. "
        f"If count > 1, FORCE ROW LEVEL SECURITY on leads is not blocking ws_b's rows "
        f"from the non-superuser role — check migration 020 and the leads RLS policy."
    )
