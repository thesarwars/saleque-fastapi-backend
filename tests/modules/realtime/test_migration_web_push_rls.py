"""Migration tests for EPIC-26 web_push_subscriptions RLS — STORY-069.

Verifies that after migration 025 is applied:
  - pg_class.relrowsecurity  is TRUE  (ENABLE ROW LEVEL SECURITY)
  - pg_class.relforcerowsecurity is TRUE  (FORCE ROW LEVEL SECURITY)
  - The policy 'web_push_subscriptions_user_access' exists and its
    USING expression references both 'app.rls_bypass' and 'app.user_id'.

These checks mirror the pattern used in
tests/modules/csvio/test_csvio_repository.py::test_rls_isolation_*
and tests/modules/search/test_search_repository.py.

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB URL — matches the convention used across integration tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

_TABLE = "web_push_subscriptions"
_POLICY = "web_push_subscriptions_user_access"


# ---------------------------------------------------------------------------
# Session helper (NullPool — no cross-event-loop pool issues)
# ---------------------------------------------------------------------------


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
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_web_push_subscriptions_rls_enabled() -> None:
    """pg_class.relrowsecurity must be TRUE for web_push_subscriptions."""
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text(
                "SELECT relrowsecurity "
                "FROM pg_class "
                "WHERE relname = :table"
            ),
            {"table": _TABLE},
        )
        result = row.scalar()
        assert result is True, (
            f"{_TABLE} must have ROW LEVEL SECURITY enabled "
            f"(got relrowsecurity={result!r})"
        )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_web_push_subscriptions_rls_forced() -> None:
    """pg_class.relforcerowsecurity must be TRUE for web_push_subscriptions."""
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text(
                "SELECT relforcerowsecurity "
                "FROM pg_class "
                "WHERE relname = :table"
            ),
            {"table": _TABLE},
        )
        result = row.scalar()
        assert result is True, (
            f"{_TABLE} must have FORCE ROW LEVEL SECURITY "
            f"(got relforcerowsecurity={result!r})"
        )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_web_push_subscriptions_policy_exists_and_references_settings() -> None:
    """The RLS policy must exist and reference both app.rls_bypass and app.user_id."""
    async with _new_session() as session, session.begin():
        # Use literal table name in the regclass cast — asyncpg cannot handle
        # :param::regclass in a single expression (mirrors csvio test pattern).
        row = await session.execute(
            text(
                "SELECT pg_get_expr(polqual, polrelid) "
                "FROM pg_policy "
                f"WHERE polrelid = '{_TABLE}'::regclass "
                "  AND polname = :policy"
            ),
            {"policy": _POLICY},
        )
        qual = row.scalar()
        assert qual is not None, (
            f"RLS policy '{_POLICY}' not found on table '{_TABLE}'"
        )
        assert "app.rls_bypass" in qual, (
            f"Policy USING clause is missing bypass disjunct: {qual}"
        )
        assert "app.user_id" in qual, (
            f"Policy USING clause is missing user_id filter: {qual}"
        )
