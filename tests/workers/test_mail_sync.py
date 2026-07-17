"""Tests for the inbound mail sync worker (EPIC-28 / STORY-081, T11).

All DB-touching tests connect to the real Postgres instance (mirrors
``tests/workers/test_recurring_tasks.py`` / ``tests/modules/mailbox/
test_ingest.py``) — the watermark/dedupe guarantees hinge on the real
``mail_sync_state`` unique index and ``mail_messages``'s partial unique
``(owner_user_id, rfc_message_id)`` index, which cannot be faithfully proven
with a fully-mocked session.

``EmailSetupService.fetch_since`` (the only network-touching call) is always
mocked at the class boundary (mirrors ``tests/workers/test_trash_purge.py``'s
``patch("app.modules.lead.service.LeadService.hard_delete", ...)`` style) —
no real IMAP/POP3 connection is ever made. Raw ``.eml`` bytes come from
``tests/fixtures/mailbox/`` (shared with ``tests/modules/mailbox/
test_ingest.py``).

Covers
------
- IMAP watermark (uidvalidity + last_uid) advances after a successful sync.
- POP3 watermark (seen_uidls) unions in the newly-fetched UIDLs.
- UIDVALIDITY change -> controlled re-scan; dedupe prevents a duplicate row.
- Per-account isolation: one account's fetch failure never affects another.
- Repeated (not single) auth-looking failures surface
  inoutbound_email_setup.last_test_status='failure'.
- consecutive_failures increments on failure, resets on success, and the
  sweep's enumeration query skips an over-threshold account.
- The sweep dispatches one sub-task per eligible account with an
  index*jitter countdown, skipping disabled/unconfigured accounts.
- Exactly one notification per new message, fanned out only POST-COMMIT.
- Beat wiring: celery_app.conf.beat_schedule carries the sweep entry and
  both task names are registered.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is used
only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.modules.email_setup.service import (
    ImapFetchSinceResult,
    Pop3FetchSinceResult,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB connection — same as existing worker/RLS tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mailbox"
_FETCH_SINCE_TARGET = "app.modules.email_setup.service.EmailSetupService.fetch_since"


def _raw(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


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
# Seed helpers — mirrors tests/modules/mailbox/test_ingest.py's scaffold
# ---------------------------------------------------------------------------


async def _member_role_id(session: AsyncSession) -> uuid.UUID:
    result = await session.execute(
        text("SELECT id FROM roles WHERE organization_id IS NULL LIMIT 1")
    )
    return result.scalar_one()


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Full scaffold ``OrganizationService.resolve_default_context`` (invoked
    transitively by ``MailboxService.ingest_inbound``) needs. Returns
    (org_id, ws_id, user_id)."""
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for a random suffix only, not an id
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
            "email": f"{slug}@mail-sync-test.example.com",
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
        {"id": str(org_id), "name": f"{label} Org", "slug": f"org-{slug}", "owner": str(user_id)},
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces
                (id, organization_id, name, slug, is_default, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, true, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "name": f"{label} WS", "slug": f"ws-{slug}"},
    )
    role_id = await _member_role_id(session)
    await session.execute(
        text(
            """
            INSERT INTO memberships
                (id, user_id, organization_id, role_id, status, joined_at, created_at, updated_at)
            VALUES (:id, :user_id, :org_id, :role_id, 'active', now(), now(), now())
            """
        ),
        {
            "id": str(uuid.uuid7()),
            "user_id": str(user_id),
            "org_id": str(org_id),
            "role_id": str(role_id),
        },
    )
    return org_id, ws_id, user_id


async def _insert_email_setup(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    is_enabled: bool = True,
    imap_host: str | None = "imap.example.com",
    pop3_host: str | None = None,
) -> uuid.UUID:
    """Minimal ``inoutbound_email_setup`` row — real IMAP/POP3 credentials are
    never needed since ``EmailSetupService.fetch_since`` is always mocked at
    the class boundary in these tests; only ``imap_host``/``pop3_host``
    presence and ``is_enabled`` are read by the worker itself."""
    setup_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO inoutbound_email_setup
                (id, user_id, email_address, display_name, is_enabled,
                 imap_host, pop3_host, created_at, updated_at)
            VALUES (:id, :user_id, :email, :display_name, :is_enabled,
                    :imap_host, :pop3_host, now(), now())
            """
        ),
        {
            "id": str(setup_id),
            "user_id": str(user_id),
            "email": "me@mail-sync-test.example.com",
            "display_name": "Mail Sync Test",
            "is_enabled": is_enabled,
            "imap_host": imap_host,
            "pop3_host": pop3_host,
        },
    )
    return setup_id


async def _fetch_setup_row(session: AsyncSession, setup_id: uuid.UUID):
    result = await session.execute(
        text(
            "SELECT last_synced_at, last_test_status, last_test_error "
            "FROM inoutbound_email_setup WHERE id = :id"
        ),
        {"id": str(setup_id)},
    )
    return result.one()


async def _fetch_sync_state(session: AsyncSession, setup_id: uuid.UUID):
    result = await session.execute(
        text(
            "SELECT imap_uidvalidity, imap_last_uid, pop3_seen_uidls, "
            "       consecutive_failures, last_sync_error, last_sync_completed_at "
            "FROM mail_sync_state WHERE email_setup_id = :id"
        ),
        {"id": str(setup_id)},
    )
    return result.one_or_none()


async def _count_messages(session: AsyncSession, *, owner_user_id: uuid.UUID) -> int:
    result = await session.execute(
        text("SELECT COUNT(*) FROM mail_messages WHERE owner_user_id = :owner"),
        {"owner": str(owner_user_id)},
    )
    return int(result.scalar_one())


async def _count_notifications(session: AsyncSession, *, user_id: uuid.UUID) -> int:
    result = await session.execute(
        text(
            "SELECT COUNT(*) FROM notifications "
            "WHERE user_id = :user AND event_kind = 'mail.message_received'"
        ),
        {"user": str(user_id)},
    )
    return int(result.scalar_one())


async def _cleanup(
    session: AsyncSession,
    *,
    ws_ids: list[uuid.UUID],
    org_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    for user_id in user_ids:
        await session.execute(
            text("DELETE FROM notifications WHERE user_id = :u"), {"u": str(user_id)}
        )
    for ws_id in ws_ids:
        await session.execute(
            text("DELETE FROM mail_messages WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
        await session.execute(
            text("DELETE FROM mail_threads WHERE workspace_id = :ws"), {"ws": str(ws_id)}
        )
    for user_id in user_ids:
        await session.execute(
            text("DELETE FROM mail_sync_state WHERE owner_user_id = :u"), {"u": str(user_id)}
        )
        await session.execute(
            text("DELETE FROM inoutbound_email_setup WHERE user_id = :u"), {"u": str(user_id)}
        )
    for org_id in org_ids:
        await session.execute(
            text("DELETE FROM memberships WHERE organization_id = :o"), {"o": str(org_id)}
        )
    for ws_id in ws_ids:
        await session.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(ws_id)})
    for org_id in org_ids:
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)})
    for user_id in user_ids:
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


class _Fixture:
    def __init__(self) -> None:
        self.org_id: uuid.UUID
        self.ws_id: uuid.UUID
        self.user_id: uuid.UUID
        self.setup_id: uuid.UUID


@contextlib.asynccontextmanager
async def _seeded_account(
    label: str,
    *,
    is_enabled: bool = True,
    imap_host: str | None = "imap.example.com",
    pop3_host: str | None = None,
) -> AsyncGenerator[_Fixture]:
    fx = _Fixture()
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        fx.org_id, fx.ws_id, fx.user_id = await _insert_org_ws_user(session, label=label)
        fx.setup_id = await _insert_email_setup(
            session,
            user_id=fx.user_id,
            is_enabled=is_enabled,
            imap_host=imap_host,
            pop3_host=pop3_host,
        )
    try:
        yield fx
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                ws_ids=[fx.ws_id],
                org_ids=[fx.org_id],
                user_ids=[fx.user_id],
            )


# ===========================================================================
# IMAP watermark advances after a successful sync
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_imap_watermark_advances_after_successful_sync() -> None:
    from app.workers.tasks.mail_sync import _sync_account_async

    async with _seeded_account("imap-watermark") as fx:
        fetch_result = ImapFetchSinceResult(
            uid_validity=100,
            uid_validity_changed=False,
            messages=[(5, _raw("fresh_thread.eml"))],
        )
        with patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)):
            result = await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        assert result == {
            "synced": True,
            "fetched": 1,
            "ingested": 1,
            "ingest_failed": 0,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.imap_uidvalidity == 100
            assert state.imap_last_uid == 5
            assert state.consecutive_failures == 0
            assert state.last_sync_error is None
            assert state.last_sync_completed_at is not None

            setup_row = await _fetch_setup_row(session, fx.setup_id)
            assert setup_row.last_synced_at is not None

            assert await _count_messages(session, owner_user_id=fx.user_id) == 1
            await session.rollback()


# ===========================================================================
# MAJOR fix: watermark must not advance past a message that failed to ingest
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_imap_watermark_held_back_past_failed_ingest_and_retried_next_sweep() -> None:
    """A message whose ``ingest_inbound`` call raises must not be marked
    "seen" by the watermark — it is retried (and cleanly dedupes) on the
    next sweep. An already-successfully-ingested message in the SAME batch
    is not lost either, though it too is conservatively re-delivered next
    sweep (a dedupe no-op) since the watermark holds back to before the
    EARLIEST failure in the batch, per the fix's documented trade-off."""
    from app.modules.mailbox.service import MailboxService
    from app.workers.tasks.mail_sync import _sync_account_async

    original_ingest_inbound = MailboxService.ingest_inbound
    fail_raw = _raw("reply_thread.eml")  # uid=1 this sweep — will fail

    async def _flaky_ingest_inbound(self, raw_bytes, account):
        if raw_bytes == fail_raw:
            raise RuntimeError("simulated ingest failure")
        return await original_ingest_inbound(self, raw_bytes, account)

    async with _seeded_account("watermark-ingest-failure") as fx:
        fetch_result = ImapFetchSinceResult(
            uid_validity=1,
            uid_validity_changed=False,
            messages=[(1, fail_raw), (2, _raw("fresh_thread.eml"))],
        )
        with (
            patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)),
            patch.object(MailboxService, "ingest_inbound", _flaky_ingest_inbound),
        ):
            result = await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        assert result == {
            "synced": True,
            "fetched": 2,
            "ingested": 1,
            "ingest_failed": 1,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            # Held back to right before the earliest failed uid (1) — NOT
            # advanced to 2, even though uid=2's message ingested fine.
            assert state.imap_last_uid == 0
            assert state.consecutive_failures == 0, (
                "a per-message ingest failure is distinct from the "
                "fetch_since-level auth/connection backoff counter"
            )
            assert await _count_messages(session, owner_user_id=fx.user_id) == 1
            await session.rollback()

        # Next sweep: since the watermark never advanced past 0, the provider
        # re-delivers BOTH messages. This time nothing fails: uid=1 is a
        # genuinely new message; uid=2 dedupes cleanly against the row
        # already ingested last sweep (same rfc_message_id).
        fetch_result_2 = ImapFetchSinceResult(
            uid_validity=1,
            uid_validity_changed=False,
            messages=[(1, fail_raw), (2, _raw("fresh_thread.eml"))],
        )
        with patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result_2)):
            result_2 = await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        assert result_2 == {
            "synced": True,
            "fetched": 2,
            "ingested": 1,
            "ingest_failed": 0,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.imap_last_uid == 2
            assert await _count_messages(session, owner_user_id=fx.user_id) == 2, (
                "the previously-failed message is now stored; the "
                "already-ingested one deduped rather than duplicating"
            )
            await session.rollback()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pop3_watermark_excludes_failed_uidl() -> None:
    """POP3 leg of the same fix: a UIDL whose ingest fails must not be added
    to ``pop3_seen_uidls`` — only the successfully-ingested UIDL is."""
    from app.modules.mailbox.service import MailboxService
    from app.workers.tasks.mail_sync import _sync_account_async

    original_ingest_inbound = MailboxService.ingest_inbound
    fail_raw = _raw("reply_thread.eml")

    async def _flaky_ingest_inbound(self, raw_bytes, account):
        if raw_bytes == fail_raw:
            raise RuntimeError("simulated ingest failure")
        return await original_ingest_inbound(self, raw_bytes, account)

    async with _seeded_account(
        "pop3-watermark-failure", imap_host=None, pop3_host="pop3.example.com"
    ) as fx:
        fetch_result = Pop3FetchSinceResult(
            messages=[
                ("uidl-fail", fail_raw),
                ("uidl-ok", _raw("fresh_thread.eml")),
            ]
        )
        with (
            patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)),
            patch.object(MailboxService, "ingest_inbound", _flaky_ingest_inbound),
        ):
            result = await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        assert result == {
            "synced": True,
            "fetched": 2,
            "ingested": 1,
            "ingest_failed": 1,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert set(state.pop3_seen_uidls) == {"uidl-ok"}, (
                "the failed uidl must NOT be marked seen (must be retried "
                "next sweep); the successful one still is"
            )
            assert await _count_messages(session, owner_user_id=fx.user_id) == 1
            await session.rollback()


# ===========================================================================
# POP3 watermark unions in newly-fetched UIDLs
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pop3_watermark_unions_seen_uidls() -> None:
    from app.modules.mailbox.repository import MailboxRepository
    from app.workers.tasks.mail_sync import _sync_account_async

    async with _seeded_account(
        "pop3-watermark", imap_host=None, pop3_host="pop3.example.com"
    ) as fx:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await MailboxRepository(session).upsert_sync_state(
                email_setup_id=fx.setup_id,
                owner_user_id=fx.user_id,
                protocol="pop3",
                values={"pop3_seen_uidls": ["uidl-old"]},
            )

        fetch_result = Pop3FetchSinceResult(messages=[("uidl-new", _raw("fresh_thread.eml"))])
        with patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)):
            result = await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        assert result == {
            "synced": True,
            "fetched": 1,
            "ingested": 1,
            "ingest_failed": 0,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert set(state.pop3_seen_uidls) == {"uidl-old", "uidl-new"}
            await session.rollback()


# ===========================================================================
# UIDVALIDITY change -> controlled re-scan; dedupe prevents a duplicate row
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_uidvalidity_reset_triggers_rescan_and_dedupes() -> None:
    from app.modules.mailbox.repository import MailboxRepository
    from app.workers.tasks.mail_sync import _sync_account_async

    async with _seeded_account("uidvalidity-reset") as fx:
        # Simulate a message already ingested under the OLD uidvalidity.
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            repo = MailboxRepository(session)
            thread = await repo.resolve_or_create_thread(
                organization_id=fx.org_id,
                workspace_id=fx.ws_id,
                owner_user_id=fx.user_id,
                subject="Totally unrelated topic",
                counterpart_email="prospect@example.com",
            )
            existing = await repo.insert_message(
                thread_id=thread.id,
                organization_id=fx.org_id,
                workspace_id=fx.ws_id,
                owner_user_id=fx.user_id,
                direction="inbound",
                folder="inbox",
                from_email="prospect@example.com",
                subject="Totally unrelated topic",
                snippet="Hello, this is a fresh topic",
                rfc_message_id="<fresh-subject-001@example.com>",
            )
            assert existing is not None
            await repo.upsert_sync_state(
                email_setup_id=fx.setup_id,
                owner_user_id=fx.user_id,
                protocol="imap",
                values={"imap_uidvalidity": 100, "imap_last_uid": 10},
            )

        # A UIDVALIDITY change re-delivers the WHOLE mailbox from UID 1,
        # including the same message (same rfc_message_id) under a new UID.
        fetch_result = ImapFetchSinceResult(
            uid_validity=200,
            uid_validity_changed=True,
            messages=[(1, _raw("fresh_thread.eml"))],
        )
        with patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)):
            result = await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        # ingested=0 — the fetched message is a dedupe no-op, not a new row.
        assert result == {
            "synced": True,
            "fetched": 1,
            "ingested": 0,
            "ingest_failed": 0,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            assert await _count_messages(session, owner_user_id=fx.user_id) == 1, (
                "the controlled re-scan must not create a duplicate row"
            )
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.imap_uidvalidity == 200
            assert state.imap_last_uid == 1
            await session.rollback()


# ===========================================================================
# Per-account isolation
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_per_account_isolation_one_failure_does_not_block_others() -> None:
    from app.workers.tasks.mail_sync import _sync_account_async

    async with _seeded_account("isolation-a") as fx_a, _seeded_account("isolation-b") as fx_b:
        with patch(
            _FETCH_SINCE_TARGET, AsyncMock(side_effect=ConnectionError("connection refused"))
        ):
            result_a = await _sync_account_async(
                email_setup_id=str(fx_a.setup_id), user_id=str(fx_a.user_id)
            )
        assert result_a["synced"] is False

        fetch_result = ImapFetchSinceResult(
            uid_validity=1,
            uid_validity_changed=False,
            messages=[(1, _raw("fresh_thread.eml"))],
        )
        with patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)):
            result_b = await _sync_account_async(
                email_setup_id=str(fx_b.setup_id), user_id=str(fx_b.user_id)
            )
        assert result_b == {
            "synced": True,
            "fetched": 1,
            "ingested": 1,
            "ingest_failed": 0,
        }

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state_a = await _fetch_sync_state(session, fx_a.setup_id)
            assert state_a is not None
            assert state_a.consecutive_failures == 1
            assert state_a.last_sync_error is not None

            state_b = await _fetch_sync_state(session, fx_b.setup_id)
            assert state_b is not None
            assert state_b.consecutive_failures == 0
            assert state_b.last_sync_error is None
            assert await _count_messages(session, owner_user_id=fx_b.user_id) == 1
            await session.rollback()


# ===========================================================================
# Repeated auth failures surface last_test_status='failure'
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_auth_failure_surfaces_last_test_status_after_repeated_failures() -> None:
    from app.workers.tasks.mail_sync import _sync_account_async

    async with _seeded_account("auth-failure") as fx:
        auth_error = AsyncMock(
            side_effect=Exception("IMAP4.error: b'AUTHENTICATIONFAILED login rejected'")
        )
        with patch(_FETCH_SINCE_TARGET, auth_error):
            await _sync_account_async(email_setup_id=str(fx.setup_id), user_id=str(fx.user_id))

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            setup_row = await _fetch_setup_row(session, fx.setup_id)
            # ONE auth failure is not yet "repeated" — must not surface yet.
            assert setup_row.last_test_status is None
            await session.rollback()

        with patch(_FETCH_SINCE_TARGET, auth_error):
            await _sync_account_async(email_setup_id=str(fx.setup_id), user_id=str(fx.user_id))

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.consecutive_failures == 2

            setup_row = await _fetch_setup_row(session, fx.setup_id)
            assert setup_row.last_test_status == "failure"
            assert setup_row.last_test_error is not None
            await session.rollback()


# ===========================================================================
# consecutive_failures increments / resets / over-threshold sweep skip
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_consecutive_failures_increments_resets_and_sweep_skips_over_threshold() -> None:
    from app.workers.tasks.mail_sync import _sync_account_async, _sync_sweep_async

    async with _seeded_account("backoff") as fx:
        with patch(
            _FETCH_SINCE_TARGET, AsyncMock(side_effect=TimeoutError("connection timed out"))
        ):
            for _ in range(5):
                await _sync_account_async(
                    email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
                )

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.consecutive_failures == 5
            await session.rollback()

        with patch("app.workers.tasks.mail_sync.sync_account.apply_async") as mock_dispatch:
            await _sync_sweep_async()
        dispatched_setup_ids = {call.kwargs["args"][0] for call in mock_dispatch.call_args_list}
        assert str(fx.setup_id) not in dispatched_setup_ids, (
            "an account at/over the failure threshold must not be re-dispatched"
        )

        # A subsequent SUCCESS resets the counter back to 0.
        fetch_result = ImapFetchSinceResult(
            uid_validity=1, uid_validity_changed=False, messages=[]
        )
        with patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)):
            await _sync_account_async(email_setup_id=str(fx.setup_id), user_id=str(fx.user_id))

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.consecutive_failures == 0
            await session.rollback()

        with patch("app.workers.tasks.mail_sync.sync_account.apply_async") as mock_dispatch:
            await _sync_sweep_async()
        dispatched_setup_ids = {call.kwargs["args"][0] for call in mock_dispatch.call_args_list}
        assert str(fx.setup_id) in dispatched_setup_ids, (
            "a recovered account must be dispatched again on the next sweep"
        )


# ===========================================================================
# Sweep dispatch: jitter countdown, skips disabled/unconfigured
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sweep_dispatches_with_jitter_and_skips_disabled_and_unconfigured() -> None:
    from app.workers.tasks.mail_sync import _sync_sweep_async

    async with (
        _seeded_account("sweep-a") as fx_a,
        _seeded_account("sweep-b") as fx_b,
        _seeded_account("sweep-disabled", is_enabled=False) as fx_disabled,
        _seeded_account("sweep-unconfigured", imap_host=None, pop3_host=None) as fx_unconfigured,
    ):
        with patch("app.workers.tasks.mail_sync.sync_account.apply_async") as mock_dispatch:
            result = await _sync_sweep_async()

        dispatched = {
            call.kwargs["args"][0]: call.kwargs["countdown"]
            for call in mock_dispatch.call_args_list
        }
        assert str(fx_a.setup_id) in dispatched
        assert str(fx_b.setup_id) in dispatched
        assert str(fx_disabled.setup_id) not in dispatched
        assert str(fx_unconfigured.setup_id) not in dispatched
        assert result["dispatched"] == len(dispatched)

        # Jitter: distinct countdowns, index * _JITTER_SECONDS_PER_ACCOUNT.
        countdowns = sorted({dispatched[str(fx_a.setup_id)], dispatched[str(fx_b.setup_id)]})
        assert countdowns == [0, 2]


# ===========================================================================
# Notification: one per new message, fanned out only POST-COMMIT
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_notification_created_once_per_new_message_fanout_post_commit() -> None:
    """Exactly one notification per new message, and the fan-out call happens
    strictly AFTER the worker's own transaction has committed.

    Proven functionally (not just via mock call-order): ``enqueue_fanout`` is
    made to RAISE. Since the real call site sits entirely OUTSIDE
    ``_sync_account_async``'s ``async with worker_session_factory() ...
    session.begin()`` block, that raise can only propagate AFTER the block
    has already exited/committed — so the message + notification rows must
    still be durably persisted despite the "broker failure", proving the
    call is POST-COMMIT (a call made *inside* the transaction would instead
    roll back those same rows when it raised).
    """
    from app.workers.tasks.mail_sync import _sync_account_async

    async with _seeded_account("notify") as fx:
        fetch_result = ImapFetchSinceResult(
            uid_validity=1,
            uid_validity_changed=False,
            messages=[
                (1, _raw("fresh_thread.eml")),
                (2, _raw("reply_thread.eml")),
            ],
        )

        with (
            patch(_FETCH_SINCE_TARGET, AsyncMock(return_value=fetch_result)),
            patch(
                "app.modules.notification.service.enqueue_fanout",
                side_effect=RuntimeError("simulated broker failure"),
            ) as mock_enqueue,pytest.raises(RuntimeError, match="simulated broker failure")
        ):
            await _sync_account_async(
                email_setup_id=str(fx.setup_id), user_id=str(fx.user_id)
            )

        mock_enqueue.assert_called_once()
        (fanned_ids,), _kwargs = mock_enqueue.call_args
        assert len(fanned_ids) == 2, "one notification id per new message"

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            assert await _count_messages(session, owner_user_id=fx.user_id) == 2, (
                "messages must remain committed even though the later "
                "post-commit fanout call failed"
            )
            assert await _count_notifications(session, user_id=fx.user_id) == 2
            state = await _fetch_sync_state(session, fx.setup_id)
            assert state is not None
            assert state.consecutive_failures == 0, (
                "the sync itself succeeded — only the post-commit fanout failed"
            )
            await session.rollback()


# ===========================================================================
# Beat wiring
# ===========================================================================


def test_beat_wiring_registered() -> None:
    """celery_app must actually carry the sweep beat entry and both
    mail_sync Celery task names must be registered — mirrors
    ``tests/workers/test_recurring_tasks.py::test_beat_wiring_registered``."""
    import app.workers.tasks.mail_sync  # noqa: F401
    from app.workers.celery_app import celery_app

    assert "mail-sync-inbound-every-3-minutes" in celery_app.conf.beat_schedule
    entry = celery_app.conf.beat_schedule["mail-sync-inbound-every-3-minutes"]
    assert entry["task"] == "mail.sync_sweep"

    assert "mail.sync_sweep" in celery_app.tasks
    assert "mail.sync_account" in celery_app.tasks
