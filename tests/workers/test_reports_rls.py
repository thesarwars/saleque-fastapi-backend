"""DB-level RLS enforcement tests for the reports table — EPIC-21, STORY-074, T9.

Proves that the ``reports_access`` policy correctly enforces:

(a) Cross-workspace isolation — a report in workspace A is invisible when
    ``app.workspace_id`` is set to workspace B.

(b) Private visibility — a ``visibility='private'`` report owned by user X is
    invisible to a different user Y in the *same* workspace (set
    ``app.user_id=Y``).

(c) Workspace visibility — a ``visibility='workspace'`` report IS visible to
    any user in the workspace (even one who is not the owner).

Why a non-superuser role is required
-------------------------------------
The saleque DB user is the database *owner*, which PostgreSQL treats as a
superuser.  Superusers bypass FORCE ROW LEVEL SECURITY unless the session
explicitly issues ``SET LOCAL ROLE`` to a non-superuser.  All three assertions
here connect as saleque, then switch to a transient NOSUPERUSER role inside a
transaction so that the RLS policy on reports is actually enforced.

Non-superuser role
------------------
The role ``saleque_rls_verify`` (NOSUPERUSER NOLOGIN) is created idempotently
before the test and dropped on cleanup.  If the DB user lacks CREATEROLE
privilege the test is skipped.

Seeding
-------
All primary keys use ``uuid.uuid7()`` per project convention.  Rows are
inserted in bypass mode (``app.rls_bypass='true'``) and cleaned up in the
same mode after the test.

Reports policy (from migration 027_epic21_reports)
---------------------------------------------------
    USING (
        current_setting('app.rls_bypass', true) = 'true'
        OR (
            workspace_id = current_setting('app.workspace_id', true)::uuid
            AND (
                visibility = 'workspace'
                OR owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            )
        )
    )
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection — same as existing rls tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_RLS_TEST_ROLE = "saleque_rls_verify"


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool session — no RLS GUCs set, no bypass."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    """Enable RLS bypass for setup/teardown transactions."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    """Insert a bare user row; return its id (uuid7)."""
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
            "email": f"{slug}@rls-reports-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert org + workspace + user; return (org_id, ws_id, user_id)."""
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = await _insert_user(session, label=label)
    slug = f"{label}-{uuid.uuid4().hex[:8]}"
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


async def _insert_report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    visibility: str,
    name: str,
) -> uuid.UUID:
    """Insert a report row; return its id (uuid7)."""
    report_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO reports (
                id, organization_id, workspace_id, owner_user_id,
                name, definition, visibility, created_at, updated_at
            )
            VALUES (
                :id, :org, :ws, :owner,
                :name, CAST(:definition AS jsonb), :visibility, now(), now()
            )
            """
        ),
        {
            "id": str(report_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
            "name": name,
            "definition": '{"kind": "deal", "dimensions": ["owner"], "measures": ["count"]}',
            "visibility": visibility,
        },
    )
    return report_id


async def _cleanup(
    session: AsyncSession,
    *,
    ws_ids: list[uuid.UUID],
    org_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    """Delete all seeded rows in dependency order."""
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM reports WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)}
        )
    for org_id in org_ids:
        await session.execute(
            text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)}
        )
    for user_id in user_ids:
        await session.execute(
            text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)}
        )


# ---------------------------------------------------------------------------
# Non-superuser role management
# ---------------------------------------------------------------------------


async def _ensure_rls_role(session: AsyncSession) -> None:
    """Create the non-superuser role and grant SELECT on reports (idempotent)."""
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
    await session.execute(text(f"GRANT SELECT ON reports TO {_RLS_TEST_ROLE}"))


# ---------------------------------------------------------------------------
# The rls_strict test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_reports_rls_policy() -> None:
    """Prove all three reports_access policy rules under a non-superuser role.

    Setup
    -----
    Workspace A has:
      - user_x  (report owner)
      - user_y  (another user; not the owner of any report)
      - report_private  (visibility='private', owner=user_x)
      - report_ws       (visibility='workspace', owner=user_x)

    Workspace B has:
      - user_b  (used only to supply a valid app.user_id for the cross-ws
                 assertion — the report is in ws_a, so it must be invisible)

    Assertions under SET LOCAL ROLE (non-superuser, subject to FORCE RLS)
    ----------------------------------------------------------------------
    (a) Cross-workspace isolation:
        app.workspace_id=ws_b, app.user_id=user_b →
        COUNT(*) on reports must be 0 (ws_a's reports invisible in ws_b context).

    (b) Private visibility, different user in same workspace:
        app.workspace_id=ws_a, app.user_id=user_y →
        COUNT(*) on reports must be 1
        (only the 'workspace' report; the 'private' one is invisible to user_y).

    (c) Workspace visibility, non-owner user can see shared report,
        and private-owner user sees both:
        app.workspace_id=ws_a, app.user_id=user_x (the owner) →
        COUNT(*) on reports must be 2
        (private report owned by user_x + workspace report both visible).
    """
    # -----------------------------------------------------------------------
    # Seed
    # -----------------------------------------------------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)

        # Workspace A — two users, one private + one workspace report
        org_a, ws_a, user_x = await _insert_org_ws_user(session, label="rls-rpt-a")
        user_y = await _insert_user(session, label="rls-rpt-ay")

        report_private_id = await _insert_report(
            session,
            org_id=org_a,
            ws_id=ws_a,
            owner_user_id=user_x,
            visibility="private",
            name="Private Report (owner=user_x)",
        )
        report_ws_id = await _insert_report(
            session,
            org_id=org_a,
            ws_id=ws_a,
            owner_user_id=user_x,
            visibility="workspace",
            name="Workspace Report",
        )

        # Workspace B — only needed to provide a valid workspace context for (a)
        org_b, ws_b, user_b = await _insert_org_ws_user(session, label="rls-rpt-b")

    # -----------------------------------------------------------------------
    # Create the non-superuser role (idempotent; skip if not permitted)
    # -----------------------------------------------------------------------
    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session)
    except Exception as exc:  # noqa: BLE001
        # Cleanup seeded data before skipping
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_ids=[ws_a, ws_b],
                org_ids=[org_a, org_b],
                user_ids=[user_x, user_y, user_b],
            )
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    # Capture results from the three assertions
    cross_ws_count: int = -1
    visible_to_user_y: int = -1
    visible_to_user_x: int = -1

    try:
        # -------------------------------------------------------------------
        # Assertion (a): Cross-workspace isolation
        # Set app.workspace_id=ws_b; all seeded reports are in ws_a — must
        # be completely invisible in ws_b context.
        # -------------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)").bindparams(
                    ws=str(ws_b)
                )
            )
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM reports WHERE deleted_at IS NULL")
            )
            cross_ws_count = int(result.scalar_one())

        # -------------------------------------------------------------------
        # Assertion (b): Private visibility — user_y (non-owner) in ws_a
        # sees only the 'workspace'-visibility report; the 'private' one is
        # blocked because owner_user_id != user_y.
        # -------------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)").bindparams(
                    ws=str(ws_a)
                )
            )
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_y)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM reports WHERE deleted_at IS NULL")
            )
            visible_to_user_y = int(result.scalar_one())

        # -------------------------------------------------------------------
        # Assertion (c): Workspace visibility — user_x (owner) in ws_a sees
        # BOTH reports: the private one (owned by user_x) and the workspace
        # one (visible to any workspace user).
        # -------------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)").bindparams(
                    ws=str(ws_a)
                )
            )
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_x)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM reports WHERE deleted_at IS NULL")
            )
            visible_to_user_x = int(result.scalar_one())

    finally:
        # -------------------------------------------------------------------
        # Cleanup — always runs even if assertions fail
        # -------------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_ids=[ws_a, ws_b],
                org_ids=[org_a, org_b],
                user_ids=[user_x, user_y, user_b],
            )
        # Drop the transient role (best-effort)
        try:
            async with _new_session() as session, session.begin():
                await session.execute(
                    text(f"REVOKE SELECT ON reports FROM {_RLS_TEST_ROLE}")
                )
                await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))
        except Exception:  # noqa: BLE001
            pass

    # -----------------------------------------------------------------------
    # (a) Cross-workspace isolation
    # -----------------------------------------------------------------------
    assert cross_ws_count == 0, (
        f"Cross-workspace isolation FAILED: expected 0 reports visible when "
        f"app.workspace_id=ws_b (reports live in ws_a), got {cross_ws_count}. "
        f"If count > 0, the reports_access policy is not enforcing "
        f"'workspace_id = current_setting(\"app.workspace_id\")::uuid'. "
        f"Verify that FORCE ROW LEVEL SECURITY is active (migration 027_epic21_reports)."
    )

    # -----------------------------------------------------------------------
    # (b) Private visibility — invisible to non-owner in the same workspace
    # -----------------------------------------------------------------------
    assert visible_to_user_y == 1, (
        f"Private visibility isolation FAILED: user_y (non-owner) in ws_a "
        f"should see exactly 1 report (the 'workspace'-visibility one only), "
        f"got {visible_to_user_y}. "
        f"If visible_to_user_y == 2, the 'private' report is leaking to "
        f"user_y — the policy clause "
        f"'owner_user_id = nullif(current_setting(\"app.user_id\"), \"\")::uuid' "
        f"is not blocking the non-owner read. "
        f"If visible_to_user_y == 0, the workspace-visibility branch is broken."
    )

    # -----------------------------------------------------------------------
    # (c) Workspace visibility — owner sees both (private + workspace reports)
    # -----------------------------------------------------------------------
    assert visible_to_user_x == 2, (
        f"Workspace visibility FAILED: user_x (the owner) in ws_a should see "
        f"both reports (1 private owned by user_x + 1 workspace-visibility), "
        f"got {visible_to_user_x}. "
        f"If visible_to_user_x == 1, the private report is not returning for "
        f"its own owner — the 'owner_user_id = app.user_id' branch is broken. "
        f"If visible_to_user_x == 0, both branches of the policy have failed."
    )
