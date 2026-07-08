"""Migration tests for EPIC-15 (STORY-057) migration 035 — credit_balances,
credit_ledger tables.

Verifies:
  - The 035 -> 034 -> 035 upgrade/downgrade cycle runs clean (no leftover
    policies/indexes tripping up a re-upgrade).
  - pg_class.relrowsecurity / relforcerowsecurity are TRUE for both tables
    (ENABLE + FORCE ROW LEVEL SECURITY).
  - Each table's policy exists and its USING expression references both
    'app.rls_bypass' and 'app.organization_id' (mirrors
    tests/modules/subscription/test_migration_033_billing.py).
  - Live DB-enforced isolation on `credit_balances` under a non-superuser
    role (mirrors test_migration_033_billing.py exactly): an org-A-scoped
    session can insert+read its own balance row, an org-B-scoped session
    cannot see it, and a bypass session can read across both orgs.

Why a non-superuser role is required for the live isolation test
------------------------------------------------------------------
See test_migration_033_billing.py's module docstring — identical reasoning
applies here (the `saleque` DB user is the table owner and bypasses FORCE
ROW LEVEL SECURITY unless the session explicitly downgrades its role).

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

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"
_RLS_TEST_ROLE = "saleque_rls_verify_credits"

_TABLES = ("credit_balances", "credit_ledger")
_POLICIES = {
    "credit_balances": "credit_balances_organization_access",
    "credit_ledger": "credit_ledger_organization_access",
}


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
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


# ---------------------------------------------------------------------------
# Migration upgrade/downgrade cycle
# ---------------------------------------------------------------------------


def test_migration_035_upgrade_downgrade_cycle_is_clean() -> None:
    """035 -> 034 -> 035 must run without error and leave the DB at head."""
    cfg = Config(str(_ALEMBIC_INI))
    try:
        command.downgrade(cfg, "-1")
    finally:
        command.upgrade(cfg, "head")


# ---------------------------------------------------------------------------
# Static RLS checks — pg_class flags + policy expression text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", _TABLES)
async def test_credit_tables_rls_enabled_and_forced(table_name: str) -> None:
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :table"),
            {"table": table_name},
        )
        enabled, forced = row.one()
        assert enabled is True, f"{table_name} must have ROW LEVEL SECURITY enabled"
        assert forced is True, f"{table_name} must have FORCE ROW LEVEL SECURITY"


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", _TABLES)
async def test_credit_tables_policy_references_org_and_bypass(table_name: str) -> None:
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
            "email": f"{slug}@rls-credits-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org(session: AsyncSession, *, label: str) -> tuple[uuid.UUID, uuid.UUID]:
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


async def _insert_balance(session: AsyncSession, *, org_id: uuid.UUID) -> None:
    await session.execute(
        text(
            """
            INSERT INTO credit_balances
                (organization_id, monthly_free_total, cycle_reset_at, updated_at)
            VALUES (:org, 600, now() + interval '30 days', now())
            """
        ),
        {"org": str(org_id)},
    )


async def _cleanup(
    session: AsyncSession, *, org_ids: list[uuid.UUID], user_ids: list[uuid.UUID]
) -> None:
    for org_id in org_ids:
        await session.execute(
            text("DELETE FROM credit_ledger WHERE organization_id = :o"), {"o": str(org_id)}
        )
        await session.execute(
            text("DELETE FROM credit_balances WHERE organization_id = :o"), {"o": str(org_id)}
        )
    for org_id in org_ids:
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)})
    for user_id in user_ids:
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


# ---------------------------------------------------------------------------
# Non-superuser role management
# ---------------------------------------------------------------------------


async def _ensure_rls_role(session: AsyncSession) -> None:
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
    await session.execute(text(f"GRANT SELECT, INSERT ON credit_balances TO {_RLS_TEST_ROLE}"))


# ---------------------------------------------------------------------------
# Live cross-organization isolation under a non-superuser role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_credit_balances_force_rls_cross_org_isolation() -> None:
    """An org-A-scoped session can insert+read its own balance row; an
    org-B-scoped session cannot see it; a bypass session sees both.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_a, user_a = await _insert_org(session, label="rls-credit-a")
        org_b, user_b = await _insert_org(session, label="rls-credit-b")
        # Seed org_b's own balance too, so the bypass assertion proves real
        # cross-org visibility rather than just seeing org_a alone.
        await _insert_balance(session, org_id=org_b)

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

    same_org_count = -1
    cross_org_count = -1
    bypass_count = -1

    try:
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.organization_id', :org, true)").bindparams(
                    org=str(org_a)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            await _insert_balance(session, org_id=org_a)
            result = await session.execute(
                text("SELECT COUNT(*) FROM credit_balances WHERE organization_id = :o"),
                {"o": str(org_a)},
            )
            same_org_count = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.organization_id', :org, true)").bindparams(
                    org=str(org_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM credit_balances WHERE organization_id = :o"),
                {"o": str(org_a)},
            )
            cross_org_count = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text(
                    "SELECT COUNT(*) FROM credit_balances WHERE organization_id IN (:a, :b)"
                ),
                {"a": str(org_a), "b": str(org_b)},
            )
            bypass_count = int(result.scalar_one())

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(session, org_ids=[org_a, org_b], user_ids=[user_a, user_b])
        try:
            async with _new_session() as session, session.begin():
                await session.execute(text(f"REVOKE ALL ON credit_balances FROM {_RLS_TEST_ROLE}"))
                await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))
        except Exception:  # noqa: BLE001
            pass

    assert same_org_count == 1, (
        f"Own-org insert+read FAILED: expected the org-A session to insert "
        f"and read back its own credit_balances row, got count={same_org_count}."
    )
    assert cross_org_count == 0, (
        f"Cross-org isolation FAILED: expected 0 rows visible to org-B "
        f"session for org-A's credit_balances row, got {cross_org_count}. If "
        f"> 0, credit_balances_organization_access is not DB-enforced for "
        f"the table-owner role — verify FORCE ROW LEVEL SECURITY is active."
    )
    assert bypass_count == 2, (
        f"Bypass session FAILED: expected both org-A and org-B credit_balances "
        f"rows visible under app.rls_bypass=true, got {bypass_count}."
    )
