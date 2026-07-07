"""Migration tests for EPIC-15 (STORY-056) migration 033 — subscriptions,
billing_methods, invoices tables.

Verifies:
  - The 033 -> 032 -> 033 upgrade/downgrade cycle runs clean (no leftover
    policies/indexes tripping up a re-upgrade).
  - pg_class.relrowsecurity / relforcerowsecurity are TRUE for all three
    tables (ENABLE + FORCE ROW LEVEL SECURITY).
  - Each table's policy exists and its USING expression references both
    'app.rls_bypass' and 'app.organization_id' (mirrors
    tests/modules/realtime/test_migration_web_push_rls.py).
  - Live DB-enforced isolation on `subscriptions` under a non-superuser
    role (mirrors tests/modules/task/test_migration_029_recurrence.py):
    an org-A-scoped session can insert+read its own subscription, an
    org-B-scoped session cannot see it, and a bypass session can read
    across both orgs.

Why a non-superuser role is required for the live isolation test
------------------------------------------------------------------
The `saleque` DB user is the table owner, which PostgreSQL treats as a
superuser for RLS purposes — superusers bypass FORCE ROW LEVEL SECURITY
unless the session explicitly issues `SET LOCAL ROLE` to a non-superuser.
This mirrors `tests/workers/test_reports_rls.py` and
`tests/modules/task/test_migration_029_recurrence.py` exactly: create the
transient NOSUPERUSER role `saleque_rls_verify` (skip if the DB user lacks
CREATEROLE), seed rows in bypass mode, then prove isolation under the role.

All ids use uuid.uuid7() per project convention. Test cleanup issues
bypass-mode DELETEs for the transient rows it created — this does not
violate the "no hard deletes" application rule, which governs app
service/repository code, not throwaway test fixtures.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB URL / alembic config — match existing migration test conventions
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"
_RLS_TEST_ROLE = "saleque_rls_verify"

_TABLES = ("subscriptions", "billing_methods", "invoices")
_POLICIES = {
    "subscriptions": "subscriptions_organization_access",
    "billing_methods": "billing_methods_organization_access",
    "invoices": "invoices_organization_access",
}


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


async def _set_bypass(session: AsyncSession) -> None:
    """Enable RLS bypass for setup/teardown transactions."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


# ---------------------------------------------------------------------------
# Migration upgrade/downgrade cycle
# ---------------------------------------------------------------------------


def test_migration_033_upgrade_downgrade_cycle_is_clean() -> None:
    """033 -> 032 -> 033 must run without error and leave the DB at head.

    Runs the alembic commands synchronously (matches app/db/migrate.py's
    use of the sync `alembic.command` API) — never nested inside an async
    event loop.
    """
    cfg = Config(str(_ALEMBIC_INI))
    try:
        command.downgrade(cfg, "-1")
    finally:
        # Always restore head, even if the downgrade itself raised, so the
        # shared DB is never left mid-migration for other tests/engineers.
        command.upgrade(cfg, "head")


# ---------------------------------------------------------------------------
# Static RLS checks — pg_class flags + policy expression text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", _TABLES)
async def test_billing_tables_rls_enabled_and_forced(table_name: str) -> None:
    """pg_class.relrowsecurity and relforcerowsecurity must both be TRUE."""
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity "
                "FROM pg_class WHERE relname = :table"
            ),
            {"table": table_name},
        )
        enabled, forced = row.one()
        assert enabled is True, f"{table_name} must have ROW LEVEL SECURITY enabled"
        assert forced is True, f"{table_name} must have FORCE ROW LEVEL SECURITY"


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", _TABLES)
async def test_billing_tables_policy_references_org_and_bypass(table_name: str) -> None:
    """The policy USING expression must reference app.rls_bypass and
    app.organization_id (organization-scoped, not workspace-scoped)."""
    policy = _POLICIES[table_name]
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text(
                "SELECT pg_get_expr(polqual, polrelid) "
                "FROM pg_policy "
                f"WHERE polrelid = '{table_name}'::regclass "
                "  AND polname = :policy"
            ),
            {"policy": policy},
        )
        qual = row.scalar()
        assert qual is not None, f"RLS policy '{policy}' not found on '{table_name}'"
        assert "app.rls_bypass" in qual, f"Policy USING clause is missing bypass disjunct: {qual}"
        assert "app.organization_id" in qual, (
            f"Policy USING clause must be organization-scoped: {qual}"
        )


# ---------------------------------------------------------------------------
# Seed helpers for the live isolation test
# ---------------------------------------------------------------------------


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    """Insert a bare user row; return its id (uuid7)."""
    user_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only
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
            "email": f"{slug}@rls-billing-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org(session: AsyncSession, *, label: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a user + organization; return (org_id, user_id)."""
    org_id = uuid.uuid7()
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
    return org_id, user_id


async def _insert_subscription(
    session: AsyncSession, *, org_id: uuid.UUID, label: str
) -> uuid.UUID:
    """Insert a minimal subscription row for org_id; return its id."""
    sub_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO subscriptions
                (id, organization_id, stripe_subscription_id, stripe_customer_id,
                 plan_id, cycle, status, current_period_start, current_period_end,
                 created_at, updated_at)
            VALUES
                (:id, :org, :stripe_sub, :stripe_cust, 'gold', 'monthly', 'active',
                 now(), now() + interval '30 days', now(), now())
            """
        ),
        {
            "id": str(sub_id),
            "org": str(org_id),
            "stripe_sub": f"sub_{label}_{uuid.uuid4().hex[:8]}",
            "stripe_cust": f"cus_{label}_{uuid.uuid4().hex[:8]}",
        },
    )
    return sub_id


async def _cleanup(
    session: AsyncSession, *, org_ids: list[uuid.UUID], user_ids: list[uuid.UUID]
) -> None:
    """Delete all seeded rows in FK dependency order."""
    for org_id in org_ids:
        await session.execute(
            text("DELETE FROM subscriptions WHERE organization_id = :o"),
            {"o": str(org_id)},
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
    """Create the non-superuser role and grant SELECT/INSERT on subscriptions
    (idempotent)."""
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
    await session.execute(
        text(f"GRANT SELECT, INSERT ON subscriptions TO {_RLS_TEST_ROLE}")
    )


# ---------------------------------------------------------------------------
# Live cross-organization isolation under a non-superuser role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_subscriptions_force_rls_cross_org_isolation() -> None:
    """An org-A-scoped session can insert+read its own subscription; an
    org-B-scoped session cannot see it; a bypass session sees both.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_a, user_a = await _insert_org(session, label="rls-bill-a")
        org_b, user_b = await _insert_org(session, label="rls-bill-b")
        # Seed org_b's own subscription too, so the bypass assertion proves
        # real cross-org visibility rather than just seeing org_a alone.
        sub_b = await _insert_subscription(session, org_id=org_b, label="b")

    # -------------------------------------------------------------------
    # Create the non-superuser role (idempotent; skip if not permitted)
    # -------------------------------------------------------------------
    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session)
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, org_ids=[org_a, org_b], user_ids=[user_a, user_b])
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    sub_a_id: uuid.UUID | None = None
    same_org_count = -1
    cross_org_count = -1
    bypass_count = -1

    try:
        # -----------------------------------------------------------------
        # org-A-scoped session: INSERT + read its own subscription.
        # -----------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.organization_id', :org, true)").bindparams(
                    org=str(org_a)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            sub_a_id = await _insert_subscription(session, org_id=org_a, label="a")
            result = await session.execute(
                text(
                    "SELECT COUNT(*) FROM subscriptions WHERE id = :id"
                ),
                {"id": str(sub_a_id)},
            )
            same_org_count = int(result.scalar_one())

        # -----------------------------------------------------------------
        # org-B-scoped session: must NOT see org_a's subscription.
        # -----------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.organization_id', :org, true)").bindparams(
                    org=str(org_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM subscriptions WHERE id = :id"),
                {"id": str(sub_a_id)},
            )
            cross_org_count = int(result.scalar_one())

        # -----------------------------------------------------------------
        # Bypass session: sees both org_a's and org_b's subscriptions.
        # -----------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text(
                    "SELECT COUNT(*) FROM subscriptions WHERE id IN (:a, :b)"
                ),
                {"a": str(sub_a_id), "b": str(sub_b)},
            )
            bypass_count = int(result.scalar_one())

    finally:
        # -----------------------------------------------------------------
        # Cleanup — always runs even if assertions fail
        # -----------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, org_ids=[org_a, org_b], user_ids=[user_a, user_b])
        try:
            async with _new_session() as session, session.begin():
                await session.execute(
                    text(f"REVOKE ALL ON subscriptions FROM {_RLS_TEST_ROLE}")
                )
                await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))
        except Exception:  # noqa: BLE001
            pass

    assert same_org_count == 1, (
        f"Own-org insert+read FAILED: expected the org-A session to insert "
        f"and read back its own subscription, got count={same_org_count}."
    )
    assert cross_org_count == 0, (
        f"Cross-org isolation FAILED: expected 0 rows visible to org-B "
        f"session for org-A's subscription, got {cross_org_count}. If > 0, "
        f"subscriptions_organization_access is not DB-enforced for the "
        f"table-owner role — verify FORCE ROW LEVEL SECURITY is active."
    )
    assert bypass_count == 2, (
        f"Bypass session FAILED: expected both org-A and org-B subscriptions "
        f"visible under app.rls_bypass=true, got {bypass_count}."
    )
