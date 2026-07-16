"""Migration tests for migration 037 — inoutbound_email_setup (USER-scoped) RLS.

Verifies, after migration 037 is applied:
  - ``pg_class.relforcerowsecurity`` is TRUE — ENABLE alone is not enough
    (the app connects as the table-owner role ``saleque``, which bypasses
    RLS unless FORCE is also set).
  - The partial UNIQUE index ``uq_inoutbound_email_setup_user_active``
    exists — this is the ON CONFLICT upsert target the service layer relies
    on.
  - A setup row owned by user A is invisible when the session's
    ``app.user_id`` is set to user B (mirrors
    ``tests/modules/calendar/test_migration_030_calendar.py``'s
    ``calendar_connections`` isolation test EXACTLY — same USER-scoped-
    global RLS shape).

Why a non-superuser role is required for the live isolation check
---------------------------------------------------------------------
The ``saleque`` DB user is the table owner, which PostgreSQL treats as a
superuser for RLS purposes — superusers bypass FORCE ROW LEVEL SECURITY
unless the session explicitly issues ``SET LOCAL ROLE`` to a non-superuser.
This mirrors ``tests/modules/calendar/test_migration_030_calendar.py``
exactly: create the transient NOSUPERUSER role ``saleque_rls_verify_email``
(skip if the DB user lacks CREATEROLE), seed rows in bypass mode, then prove
isolation under the role.

All primary keys use ``uuid.uuid7()`` per project convention (``uuid.uuid4()``
is used only for random string suffixes, never as an id). Test cleanup
issues bypass-mode DELETEs for the transient rows it created — this does not
violate the "no hard deletes" application rule, which governs app
service/repository code, not throwaway test fixtures.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_RLS_TEST_ROLE = "saleque_rls_verify_email"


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
            "email": f"{slug}@rls-email-setup-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_setup(session: AsyncSession, *, user_id: uuid.UUID) -> uuid.UUID:
    setup_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO inoutbound_email_setup
                (id, user_id, email_address, smtp_host, smtp_port, smtp_username,
                 smtp_password_encrypted, smtp_security, imap_host, imap_port,
                 imap_username, imap_password_encrypted, imap_security,
                 is_enabled, created_at, updated_at)
            VALUES
                (:id, :user_id, :email, 'smtp.example.com', 587, :email,
                 'enc-smtp', 'starttls', 'imap.example.com', 993,
                 :email, 'enc-imap', 'ssl',
                 true, now(), now())
            """
        ),
        {
            "id": str(setup_id),
            "user_id": str(user_id),
            "email": f"setup-{user_id}@rls-email-setup-test.example.com",
        },
    )
    return setup_id


async def _ensure_rls_role(session: AsyncSession, *, tables: list[str]) -> None:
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
    for table in tables:
        await session.execute(text(f"GRANT SELECT ON {table} TO {_RLS_TEST_ROLE}"))


async def _drop_rls_role(session: AsyncSession, *, tables: list[str]) -> None:
    for table in tables:
        await session.execute(text(f"REVOKE SELECT ON {table} FROM {_RLS_TEST_ROLE}"))
    await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))


# ---------------------------------------------------------------------------
# pg_class flags — ENABLE + FORCE ROW LEVEL SECURITY
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_force_row_level_security_enabled() -> None:
    """pg_class.relforcerowsecurity must be TRUE for inoutbound_email_setup.

    Without FORCE, the table-owner role (``saleque``, used by the API) would
    bypass the RLS policy entirely — see migration 037_email_account_setup.
    """
    async with _new_session() as session, session.begin():
        row = await session.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity "
                "FROM pg_class WHERE relname = 'inoutbound_email_setup'"
            )
        )
        enabled, forced = row.one()
        assert enabled is True, "inoutbound_email_setup must have ROW LEVEL SECURITY enabled"
        assert forced is True, (
            f"inoutbound_email_setup must have FORCE ROW LEVEL SECURITY "
            f"(got relforcerowsecurity={forced!r}). See migration 037_email_account_setup."
        )


# ---------------------------------------------------------------------------
# Partial UNIQUE index — upsert conflict target
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_partial_unique_index_exists() -> None:
    """``uq_inoutbound_email_setup_user_active`` must exist (ON CONFLICT target)."""
    async with _new_session() as session, session.begin():
        result = await session.execute(
            text(
                "SELECT tablename, indexname FROM pg_indexes "
                "WHERE indexname = 'uq_inoutbound_email_setup_user_active'"
            )
        )
        rows = {(r.tablename, r.indexname) for r in result.all()}

    assert (
        "inoutbound_email_setup",
        "uq_inoutbound_email_setup_user_active",
    ) in rows, "Missing partial UNIQUE index uq_inoutbound_email_setup_user_active"


# ---------------------------------------------------------------------------
# USER-scoped isolation under a non-superuser role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_email_setup_user_isolation() -> None:
    """A setup row owned by user A must be invisible when app.user_id=B.

    Setup
    -----
    user_a has one inoutbound_email_setup row.
    user_b has none — only used to supply a valid app.user_id context for
    the cross-user assertion.

    Assertions under SET LOCAL ROLE (non-superuser, subject to FORCE RLS)
    ----------------------------------------------------------------------
    - app.user_id=user_b -> COUNT(*) on inoutbound_email_setup must be 0
      (the row belongs to user_a and must not leak into user_b's session).
    - app.user_id=user_a (sanity check) -> the seeded row IS visible,
      proving the zero count above is isolation, not an over-restrictive or
      broken policy.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        user_a = await _insert_user(session, label="rls-email-a")
        user_b = await _insert_user(session, label="rls-email-b")
        await _insert_setup(session, user_id=user_a)

    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session, tables=["inoutbound_email_setup"])
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text("DELETE FROM inoutbound_email_setup WHERE user_id = :u"),
                {"u": str(user_a)},
            )
            await session.execute(
                text("DELETE FROM users WHERE id = ANY(:ids)"),
                {"ids": [str(user_a), str(user_b)]},
            )
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    cross_user_count: int = -1
    same_user_count: int = -1

    try:
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM inoutbound_email_setup WHERE deleted_at IS NULL")
            )
            cross_user_count = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_a)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            result = await session.execute(
                text("SELECT COUNT(*) FROM inoutbound_email_setup WHERE deleted_at IS NULL")
            )
            same_user_count = int(result.scalar_one())

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text("DELETE FROM inoutbound_email_setup WHERE user_id = :u"),
                {"u": str(user_a)},
            )
            await session.execute(
                text("DELETE FROM users WHERE id = ANY(:ids)"),
                {"ids": [str(user_a), str(user_b)]},
            )
        try:
            async with _new_session() as session, session.begin():
                await _drop_rls_role(session, tables=["inoutbound_email_setup"])
        except Exception:  # noqa: BLE001
            pass

    assert cross_user_count == 0, (
        f"Cross-user isolation FAILED: expected 0 inoutbound_email_setup rows "
        f"visible when app.user_id=user_b (the row belongs to user_a), got "
        f"{cross_user_count}. If count > 0, inoutbound_email_setup_user_access "
        f"is not DB-enforced for the table-owner role — verify FORCE ROW "
        f"LEVEL SECURITY is active (migration 037_email_account_setup)."
    )
    assert same_user_count == 1, (
        f"Sanity check FAILED: the seeded setup row should be visible under "
        f"its own user context (app.user_id=user_a), got {same_user_count}. "
        f"A 0 here means the policy is over-restrictive, not just isolating."
    )
