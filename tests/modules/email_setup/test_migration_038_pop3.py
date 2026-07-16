"""Migration tests for migration 038 — pop3_* columns on inoutbound_email_setup.

Verifies, after migration 038 is applied:
  - All five ``pop3_*`` columns exist on ``inoutbound_email_setup`` and are
    nullable (POP3 is a third INDEPENDENTLY OPTIONAL section — mirrors the
    ``smtp_*`` / ``imap_*`` groups from 037 exactly).
  - The CHECK constraint ``ck_inoutbound_email_setup_pop3_security`` exists
    (same 'ssl' | 'starttls' | 'none' domain as the SMTP/IMAP twins).

RLS itself is NOT re-verified here — 038 adds columns only, and the
table-level policy from 037 is column-agnostic; see
``test_migration_037_email_setup.py`` for the FORCE-RLS / isolation checks.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

_POP3_COLUMNS = {
    "pop3_host",
    "pop3_port",
    "pop3_username",
    "pop3_password_encrypted",
    "pop3_security",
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


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pop3_columns_exist_and_are_nullable() -> None:
    """Every pop3_* column from migration 038 must exist and be nullable."""
    async with _new_session() as session, session.begin():
        result = await session.execute(
            text(
                "SELECT column_name, is_nullable FROM information_schema.columns "
                "WHERE table_name = 'inoutbound_email_setup' "
                "AND column_name LIKE 'pop3\\_%'"
            )
        )
        rows = {r.column_name: r.is_nullable for r in result.all()}

    assert set(rows) == _POP3_COLUMNS, (
        f"Expected exactly {sorted(_POP3_COLUMNS)} on inoutbound_email_setup, "
        f"got {sorted(rows)}. See migration 038_email_setup_pop3."
    )
    not_nullable = {c for c, n in rows.items() if n != "YES"}
    assert not not_nullable, (
        f"pop3_* columns must all be nullable (POP3 is independently "
        f"optional), but these are NOT NULL: {sorted(not_nullable)}"
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pop3_security_check_constraint_exists() -> None:
    """``ck_inoutbound_email_setup_pop3_security`` must exist on the table."""
    async with _new_session() as session, session.begin():
        result = await session.execute(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE conname = 'ck_inoutbound_email_setup_pop3_security' "
                "AND conrelid = 'inoutbound_email_setup'::regclass "
                "AND contype = 'c'"
            )
        )
        rows = [r.conname for r in result.all()]

    assert rows == ["ck_inoutbound_email_setup_pop3_security"], (
        "Missing CHECK constraint ck_inoutbound_email_setup_pop3_security "
        "on inoutbound_email_setup — see migration 038_email_setup_pop3."
    )
