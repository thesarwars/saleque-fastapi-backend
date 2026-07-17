"""Migration tests for EPIC-28 (STORY-077) migration 039 — mail_threads,
mail_messages, mail_recipients, mail_sync_state RLS.

Verifies, after migration 039 is applied:
  - ``pg_class.relforcerowsecurity`` is TRUE for ALL FOUR tables (ENABLE
    alone is not enough — the app connects as the table-owner role
    ``saleque``, which bypasses RLS unless FORCE is also set).
  - All four tables are user-private (mirrors ``inoutbound_email_setup`` /
    ``calendar_connections`` EXACTLY): rows owned by user A are invisible
    when the session's ``app.user_id`` is set to user B, and a bypass
    session sees everything.

Why a non-superuser role is required for the live isolation check
---------------------------------------------------------------------
The ``saleque`` DB user is the table owner, which PostgreSQL treats as a
superuser for RLS purposes — superusers bypass FORCE ROW LEVEL SECURITY
unless the session explicitly issues ``SET LOCAL ROLE`` to a non-superuser.
This mirrors ``tests/modules/email_setup/test_migration_037_email_setup.py``
and ``tests/modules/calendar/test_migration_030_calendar.py`` exactly:
create the transient NOSUPERUSER role ``saleque_rls_verify_mailbox`` (skip
if the DB user lacks CREATEROLE), seed rows in bypass mode, then prove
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
_RLS_TEST_ROLE = "saleque_rls_verify_mailbox"
_MAIL_TABLES = ["mail_threads", "mail_messages", "mail_recipients", "mail_sync_state"]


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
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


# ---------------------------------------------------------------------------
# Seed helpers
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
            "email": f"{slug}@rls-mailbox-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org_ws(
    session: AsyncSession, *, label: str, owner_user_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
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
            "owner": str(owner_user_id),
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
    return org_id, ws_id


async def _insert_thread(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    owner_user_id: uuid.UUID,
) -> uuid.UUID:
    thread_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO mail_threads
                (id, organization_id, workspace_id, owner_user_id, subject,
                 subject_normalized, last_message_at, message_count, unread_count,
                 created_at, updated_at)
            VALUES
                (:id, :org, :ws, :owner, 'Test Subject', 'test subject', now(), 1, 1,
                 now(), now())
            """
        ),
        {
            "id": str(thread_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
        },
    )
    return thread_id


async def _insert_message(
    session: AsyncSession,
    *,
    thread_id: uuid.UUID,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    owner_user_id: uuid.UUID,
) -> uuid.UUID:
    message_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO mail_messages
                (id, thread_id, organization_id, workspace_id, owner_user_id,
                 direction, folder, from_email, subject, snippet, created_at, updated_at)
            VALUES
                (:id, :thread, :org, :ws, :owner,
                 'inbound', 'inbox', :from_email, 'Test Subject', 'snippet', now(), now())
            """
        ),
        {
            "id": str(message_id),
            "thread": str(thread_id),
            "org": str(org_id),
            "ws": str(ws_id),
            "owner": str(owner_user_id),
            "from_email": f"sender-{message_id}@rls-mailbox-test.example.com",
        },
    )
    return message_id


async def _insert_recipient(
    session: AsyncSession, *, message_id: uuid.UUID, owner_user_id: uuid.UUID
) -> uuid.UUID:
    recipient_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO mail_recipients
                (id, message_id, owner_user_id, kind, email, position, created_at)
            VALUES
                (:id, :message, :owner, 'to', :email, 0, now())
            """
        ),
        {
            "id": str(recipient_id),
            "message": str(message_id),
            "owner": str(owner_user_id),
            "email": f"to-{recipient_id}@rls-mailbox-test.example.com",
        },
    )
    return recipient_id


async def _insert_email_setup(session: AsyncSession, *, owner_user_id: uuid.UUID) -> uuid.UUID:
    setup_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO inoutbound_email_setup
                (id, user_id, email_address, is_enabled, created_at, updated_at)
            VALUES (:id, :user_id, :email, true, now(), now())
            """
        ),
        {
            "id": str(setup_id),
            "user_id": str(owner_user_id),
            "email": f"setup-{setup_id}@rls-mailbox-test.example.com",
        },
    )
    return setup_id


async def _insert_sync_state(
    session: AsyncSession, *, email_setup_id: uuid.UUID, owner_user_id: uuid.UUID
) -> uuid.UUID:
    state_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO mail_sync_state
                (id, email_setup_id, owner_user_id, protocol, created_at, updated_at)
            VALUES (:id, :setup, :owner, 'imap', now(), now())
            """
        ),
        {
            "id": str(state_id),
            "setup": str(email_setup_id),
            "owner": str(owner_user_id),
        },
    )
    return state_id


async def _seed_full_mailbox(
    session: AsyncSession, *, label: str
) -> dict[str, uuid.UUID]:
    """Seed org+ws+user + one thread/message/recipient + one email-setup/sync-state."""
    owner_user_id = await _insert_user(session, label=label)
    org_id, ws_id = await _insert_org_ws(session, label=label, owner_user_id=owner_user_id)
    thread_id = await _insert_thread(
        session, org_id=org_id, ws_id=ws_id, owner_user_id=owner_user_id
    )
    message_id = await _insert_message(
        session, thread_id=thread_id, org_id=org_id, ws_id=ws_id, owner_user_id=owner_user_id
    )
    recipient_id = await _insert_recipient(
        session, message_id=message_id, owner_user_id=owner_user_id
    )
    setup_id = await _insert_email_setup(session, owner_user_id=owner_user_id)
    sync_state_id = await _insert_sync_state(
        session, email_setup_id=setup_id, owner_user_id=owner_user_id
    )
    return {
        "user_id": owner_user_id,
        "org_id": org_id,
        "ws_id": ws_id,
        "thread_id": thread_id,
        "message_id": message_id,
        "recipient_id": recipient_id,
        "setup_id": setup_id,
        "sync_state_id": sync_state_id,
    }


async def _cleanup_mailbox(session: AsyncSession, seeded: dict[str, uuid.UUID]) -> None:
    await session.execute(
        text("DELETE FROM mail_recipients WHERE id = :id"), {"id": str(seeded["recipient_id"])}
    )
    await session.execute(
        text("DELETE FROM mail_messages WHERE id = :id"), {"id": str(seeded["message_id"])}
    )
    await session.execute(
        text("DELETE FROM mail_threads WHERE id = :id"), {"id": str(seeded["thread_id"])}
    )
    await session.execute(
        text("DELETE FROM mail_sync_state WHERE id = :id"),
        {"id": str(seeded["sync_state_id"])},
    )
    await session.execute(
        text("DELETE FROM inoutbound_email_setup WHERE id = :id"),
        {"id": str(seeded["setup_id"])},
    )
    await session.execute(
        text("DELETE FROM workspaces WHERE id = :id"), {"id": str(seeded["ws_id"])}
    )
    await session.execute(
        text("DELETE FROM organizations WHERE id = :id"), {"id": str(seeded["org_id"])}
    )
    await session.execute(
        text("DELETE FROM users WHERE id = :id"), {"id": str(seeded["user_id"])}
    )


# ---------------------------------------------------------------------------
# Non-superuser role management
# ---------------------------------------------------------------------------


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
# pg_class flags — ENABLE + FORCE ROW LEVEL SECURITY (all four tables)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("table_name", _MAIL_TABLES)
async def test_force_row_level_security_enabled(table_name: str) -> None:
    """pg_class.relforcerowsecurity must be TRUE for every mailbox table.

    Without FORCE, the table-owner role (``saleque``, used by the API and
    workers) bypasses the RLS policy entirely — see migration 039_mailbox.
    """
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
        assert forced is True, (
            f"{table_name} must have FORCE ROW LEVEL SECURITY "
            f"(got relforcerowsecurity={forced!r}). See migration 039_mailbox."
        )


# ---------------------------------------------------------------------------
# Partial UNIQUE index — ingest idempotency target
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_partial_unique_rfc_message_id_index_exists() -> None:
    """``uq_mail_messages_owner_rfc_message_id`` must exist (dedupe target)."""
    async with _new_session() as session, session.begin():
        result = await session.execute(
            text(
                "SELECT tablename, indexname FROM pg_indexes "
                "WHERE indexname = 'uq_mail_messages_owner_rfc_message_id'"
            )
        )
        rows = {(r.tablename, r.indexname) for r in result.all()}

    assert (
        "mail_messages",
        "uq_mail_messages_owner_rfc_message_id",
    ) in rows, "Missing partial UNIQUE index uq_mail_messages_owner_rfc_message_id"


# ---------------------------------------------------------------------------
# USER-scoped isolation under a non-superuser role — all four tables
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_mailbox_user_isolation() -> None:
    """A full mailbox (thread/message/recipient/sync-state) owned by user A
    must be completely invisible when app.user_id=B, and fully visible to
    both a bypass session and user A's own session.

    Setup
    -----
    user_a: one mail_threads row, one mail_messages row (in that thread),
    one mail_recipients row (on that message), one inoutbound_email_setup +
    mail_sync_state row.
    user_b: only used to supply a valid app.user_id context for the
    cross-user assertion — no mailbox rows of its own.
    """
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        seeded_a = await _seed_full_mailbox(session, label="rls-mbx-a")
        user_b = await _insert_user(session, label="rls-mbx-b")

    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session, tables=_MAIL_TABLES)
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup_mailbox(session, seeded_a)
            await session.execute(
                text("DELETE FROM users WHERE id = :id"), {"id": str(user_b)}
            )
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    cross_user_counts: dict[str, int] = {}
    same_user_counts: dict[str, int] = {}
    bypass_counts: dict[str, int] = {}

    try:
        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(user_b)
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            for table in _MAIL_TABLES:
                result = await session.execute(text(f"SELECT COUNT(*) FROM {table}"))
                cross_user_counts[table] = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.user_id', :uid, true)").bindparams(
                    uid=str(seeded_a["user_id"])
                )
            )
            await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))
            for table in _MAIL_TABLES:
                result = await session.execute(text(f"SELECT COUNT(*) FROM {table}"))
                same_user_counts[table] = int(result.scalar_one())

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            for table in _MAIL_TABLES:
                result = await session.execute(text(f"SELECT COUNT(*) FROM {table}"))
                bypass_counts[table] = int(result.scalar_one())

    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup_mailbox(session, seeded_a)
            await session.execute(
                text("DELETE FROM users WHERE id = :id"), {"id": str(user_b)}
            )
        try:
            async with _new_session() as session, session.begin():
                await _drop_rls_role(session, tables=_MAIL_TABLES)
        except Exception:  # noqa: BLE001
            pass

    for table in _MAIL_TABLES:
        assert cross_user_counts[table] == 0, (
            f"Cross-user isolation FAILED on {table}: expected 0 rows visible "
            f"when app.user_id=user_b (rows belong to user_a), got "
            f"{cross_user_counts[table]}. If count > 0, the {table}_user_access "
            f"policy is not DB-enforced for the table-owner role — verify FORCE "
            f"ROW LEVEL SECURITY is active (migration 039_mailbox)."
        )
        assert same_user_counts[table] == 1, (
            f"Sanity check FAILED on {table}: the seeded row should be visible "
            f"under its own user context (app.user_id=user_a), got "
            f"{same_user_counts[table]}. A 0 here means the policy is "
            f"over-restrictive, not just isolating."
        )
        assert bypass_counts[table] >= 1, (
            f"Bypass sanity check FAILED on {table}: app.rls_bypass='true' "
            f"should see the seeded row regardless of app.user_id, got "
            f"{bypass_counts[table]}."
        )
