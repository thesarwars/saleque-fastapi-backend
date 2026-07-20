"""Integration tests for app.modules.mailbox.repository — EPIC-28 (STORY-077).

Runs under RLS bypass throughout — cross-user RLS isolation itself is
already covered by ``test_migration_039_mailbox.py``; this file's job is
threading resolution, transactional denorm updates, dedupe idempotency,
bulk recipient insert, folder counts, and sync-state upsert correctness.

Test inventory
--------------
1. test_normalize_subject_strips_prefixes_and_casefolds
   Pure function: repeated re:/fwd:/fw: stripping + case-folding, no DB.

2. test_resolve_or_create_thread_no_match_creates_new_thread
   No explicit thread_id, no header match, no subject/counterpart match ->
   a brand-new MailThread row.

3. test_resolve_or_create_thread_explicit_thread_id_wins
   An explicit thread_id short-circuits the rest of the resolution order.

4. test_resolve_or_create_thread_references_header_joins_existing_thread
   A References header naming an existing rfc_message_id resolves to that
   message's thread, even with a different subject.

5. test_resolve_or_create_thread_subject_and_counterpart_fallback
   No explicit id, no header match -> normalized subject + counterpart
   address matches an existing thread.

6. test_insert_message_creates_thread_denorms
   insert_message() on a fresh thread sets message_count=1, snippet,
   last_message_at, and unread_count correctly (unread inbound message).

7. test_insert_message_duplicate_rfc_message_id_no_ops
   Same rfc_message_id ingested twice for one owner -> second call returns
   None and thread denorms are unchanged.

8. test_insert_message_bulk_inserts_recipients
   Passing recipients to insert_message() persists them via
   bulk_insert_recipients(), in order.

9. test_folder_counts_single_grouped_query
   folder_counts() returns correct total/unread per folder from one query.

10. test_sync_state_read_and_upsert
    get_sync_state() / upsert_sync_state() round-trip; a second upsert call
    updates the same row instead of inserting a duplicate.

11. test_list_threads_scheduled_row_exposes_real_scheduled_at
    A Scheduled-folder thread's list row carries the message's real future
    ``scheduled_at`` (not the compose-time ``last_message_at``) — STORY-082
    QA Finding 2.

12. test_list_threads_bin_folder_exposes_sender_snippet_and_count
    A fully-binned thread (every message ``deleted_at IS NOT NULL``) still
    exposes sender/paperclip/snippet + a non-zero folder-scoped count under
    ``folder=bin``, even though the stored ``snippet``/``message_count``
    denorms are cleared/zeroed — STORY-082 QA Finding 4.

13. test_list_threads_bin_folder_excludes_purged_message
    A purged (``purged_at IS NOT NULL``) message's thread drops out of the
    ``folder=bin`` listing entirely.

All ids use uuid.uuid7() per project convention (uuid.uuid4() is used only
for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.mailbox.models import MailMessage, MailRecipient, MailThread
from app.modules.mailbox.repository import MailboxRepository, normalize_subject
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert user + org + workspace; return (org_id, ws_id, user_id)."""
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only, not an id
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
            "email": f"{slug}@mbx-repo-test.example.com",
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


async def _insert_email_setup(session: AsyncSession, *, user_id: uuid.UUID) -> uuid.UUID:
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
            "user_id": str(user_id),
            "email": f"setup-{setup_id}@mbx-repo-test.example.com",
        },
    )
    return setup_id


# ===========================================================================
# Test 1: normalize_subject — pure function, no DB
# ===========================================================================


def test_normalize_subject_strips_prefixes_and_casefolds() -> None:
    assert normalize_subject("Re: Fwd: Re: Quarterly numbers") == "quarterly numbers"
    assert normalize_subject("FW: Hello") == "hello"
    assert normalize_subject("No prefix here") == "no prefix here"
    assert normalize_subject("") == ""
    assert normalize_subject("  Re:   Spaced Out  ") == "spaced out"


# ===========================================================================
# Test 2: resolve_or_create_thread — no match creates a new thread
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_or_create_thread_no_match_creates_new_thread() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="no-match")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Brand New Conversation",
            counterpart_email="nobody@example.com",
        )

        assert thread.id is not None
        assert uuid.UUID(str(thread.id)).version == 7
        assert thread.subject == "Brand New Conversation"
        assert thread.subject_normalized == "brand new conversation"
        assert thread.owner_user_id == user_id
        assert thread.message_count == 0
        assert thread.unread_count == 0

        await session.rollback()


# ===========================================================================
# Test 3: resolve_or_create_thread — explicit thread_id wins
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_or_create_thread_explicit_thread_id_wins() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="explicit-id")
        repo = MailboxRepository(session)

        existing = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Original Subject",
            counterpart_email="a@example.com",
        )

        resolved = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="A Completely Different Subject",
            counterpart_email="somebody-else@example.com",
            thread_id=existing.id,
        )

        assert resolved.id == existing.id, "Explicit thread_id must short-circuit resolution"

        await session.rollback()


# ===========================================================================
# Test 4: resolve_or_create_thread — References header joins existing thread
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_or_create_thread_references_header_joins_existing_thread() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="ref-header")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Deal Follow-up",
            counterpart_email="prospect@example.com",
        )
        original_rfc_id = f"<{uuid.uuid4().hex}@example.com>"
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="outbound",
            folder="sent",
            from_email="me@example.com",
            subject="Deal Follow-up",
            snippet="Hi there",
            rfc_message_id=original_rfc_id,
            is_read=True,
        )
        assert message is not None

        # A reply arrives referencing the original message-id, with a
        # DIFFERENT subject and no explicit thread_id — must still join.
        resolved = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Re: Deal Follow-up (webmail mangled this)",
            counterpart_email="prospect@example.com",
            in_reply_to=original_rfc_id,
        )

        assert resolved.id == thread.id, (
            "References/In-Reply-To match must join the existing thread"
        )

        await session.rollback()


# ===========================================================================
# Test 5: resolve_or_create_thread — subject + counterpart fallback
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_or_create_thread_subject_and_counterpart_fallback() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="subj-fallback")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Quarterly Numbers",
            counterpart_email="cfo@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="cfo@example.com",
            subject="Quarterly Numbers",
            snippet="See attached",
        )
        assert message is not None

        # No explicit thread_id, no rfc header match — falls back to
        # normalized subject ("re:" stripped) + same counterpart address.
        resolved = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Re: Quarterly Numbers",
            counterpart_email="cfo@example.com",
        )
        assert resolved.id == thread.id

        # A different counterpart address must NOT match — new thread.
        unrelated = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Re: Quarterly Numbers",
            counterpart_email="someone-else@example.com",
        )
        assert unrelated.id != thread.id

        await session.rollback()


# ===========================================================================
# Test 6: insert_message — creates correct thread denorms
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_insert_message_creates_thread_denorms() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="denorm")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="New Lead Inquiry",
            counterpart_email="lead@example.com",
        )
        assert thread.message_count == 0

        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="lead@example.com",
            subject="New Lead Inquiry",
            snippet="Interested in your product",
            is_read=False,
        )
        assert message is not None

        refreshed = await session.get(MailThread, thread.id)
        assert refreshed is not None
        assert refreshed.message_count == 1
        assert refreshed.unread_count == 1
        assert refreshed.snippet == "Interested in your product"
        assert refreshed.last_message_at is not None

        await session.rollback()


# ===========================================================================
# Test 7: insert_message — duplicate rfc_message_id no-ops
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_insert_message_duplicate_rfc_message_id_no_ops() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="dedupe")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Ingest Test",
            counterpart_email="sender@example.com",
        )
        rfc_id = f"<{uuid.uuid4().hex}@example.com>"

        first = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="sender@example.com",
            subject="Ingest Test",
            snippet="First pass",
            rfc_message_id=rfc_id,
            is_read=False,
        )
        assert first is not None

        second = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="sender@example.com",
            subject="Ingest Test",
            snippet="Re-ingested (should be ignored)",
            rfc_message_id=rfc_id,
            is_read=False,
        )
        assert second is None, "Duplicate rfc_message_id must no-op"

        # Only one message row exists, and thread denorms weren't bumped twice.
        count_result = await session.execute(
            select(MailMessage).where(MailMessage.thread_id == thread.id)
        )
        assert len(count_result.scalars().all()) == 1

        refreshed = await session.get(MailThread, thread.id)
        assert refreshed is not None
        assert refreshed.message_count == 1
        assert refreshed.unread_count == 1
        assert refreshed.snippet == "First pass"

        await session.rollback()


# ===========================================================================
# Test 8: insert_message — bulk-inserts recipients
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_insert_message_bulk_inserts_recipients() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="recipients")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Team Sync",
            counterpart_email="a@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="outbound",
            folder="sent",
            from_email="me@example.com",
            subject="Team Sync",
            snippet="Agenda attached",
            is_read=True,
            recipients=[
                {"kind": "to", "email": "a@example.com", "name": "Alice"},
                {"kind": "cc", "email": "b@example.com"},
                {"kind": "bcc", "email": "c@example.com"},
            ],
        )
        assert message is not None

        result = await session.execute(
            select(MailRecipient)
            .where(MailRecipient.message_id == message.id)
            .order_by(MailRecipient.position)
        )
        recipients = result.scalars().all()
        assert [r.kind for r in recipients] == ["to", "cc", "bcc"]
        assert [r.email for r in recipients] == [
            "a@example.com",
            "b@example.com",
            "c@example.com",
        ]
        assert recipients[0].name == "Alice"
        assert recipients[0].owner_user_id == user_id

        await session.rollback()


# ===========================================================================
# Test 9: folder_counts — single grouped query
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_folder_counts_single_grouped_query() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="folder-counts")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Folder Counts",
            counterpart_email="x@example.com",
        )

        # Two unread inbox messages, one read inbox message, one sent message.
        for i in range(2):
            await repo.insert_message(
                thread_id=thread.id,
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=user_id,
                direction="inbound",
                folder="inbox",
                from_email="x@example.com",
                subject="Folder Counts",
                snippet=f"unread {i}",
                rfc_message_id=f"<unread-{i}-{uuid.uuid4().hex}@example.com>",
                is_read=False,
            )
        await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="x@example.com",
            subject="Folder Counts",
            snippet="read",
            rfc_message_id=f"<read-{uuid.uuid4().hex}@example.com>",
            is_read=True,
        )
        await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="outbound",
            folder="sent",
            from_email="me@example.com",
            subject="Folder Counts",
            snippet="sent",
            is_read=True,
        )

        counts = await repo.folder_counts(owner_user_id=user_id)

        assert counts["inbox"] == {"total": 3, "unread": 2}
        assert counts["sent"] == {"total": 1, "unread": 0}
        assert "drafts" not in counts
        assert "scheduled" not in counts

        await session.rollback()


# ===========================================================================
# Test 10: sync-state read + upsert
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_state_read_and_upsert() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        _, _, user_id = await _insert_org_ws_user(session, label="sync-state")
        setup_id = await _insert_email_setup(session, user_id=user_id)
        repo = MailboxRepository(session)

        assert await repo.get_sync_state(email_setup_id=setup_id) is None

        first = await repo.upsert_sync_state(
            email_setup_id=setup_id,
            owner_user_id=user_id,
            protocol="imap",
            values={"imap_uidvalidity": 100, "imap_last_uid": 5},
        )
        assert first.protocol == "imap"
        assert first.imap_last_uid == 5
        assert first.consecutive_failures == 0

        second = await repo.upsert_sync_state(
            email_setup_id=setup_id,
            owner_user_id=user_id,
            protocol="imap",
            values={"imap_last_uid": 42, "consecutive_failures": 1},
        )
        assert second.id == first.id, (
            "Second upsert must update the same row, not insert a new one"
        )
        assert second.imap_last_uid == 42
        assert second.consecutive_failures == 1

        fetched = await repo.get_sync_state(email_setup_id=setup_id)
        assert fetched is not None
        assert fetched.id == first.id
        assert fetched.imap_last_uid == 42

        await session.rollback()


# ===========================================================================
# Test 11: list_threads — Scheduled row exposes the real scheduled_at
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_list_threads_scheduled_row_exposes_real_scheduled_at() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="sched-list")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Quarterly Numbers",
            counterpart_email="lead@example.com",
        )
        delivery_time = _now() + datetime.timedelta(days=5)
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="outbound",
            folder="scheduled",
            from_email="me@example.com",
            subject="Quarterly Numbers",
            snippet="Draft body",
            is_read=True,
            scheduled_at=delivery_time,
        )
        assert message is not None

        threads, total = await repo.list_threads(owner_user_id=user_id, folder="scheduled")

        assert total == 1
        assert len(threads) == 1
        row = threads[0]
        assert row.id == thread.id
        assert row.last_scheduled_at is not None
        assert abs((row.last_scheduled_at - delivery_time).total_seconds()) < 1
        # `last_message_at` is compose time (STORY-082 QA Finding 2) — it
        # must not be mistaken for the real delivery time above.
        assert abs((row.last_message_at - delivery_time).total_seconds()) > 1
        assert row.last_snippet == "Draft body"

        await session.rollback()


# ===========================================================================
# Test 12: list_threads — Bin row exposes sender/snippet/count even though
# the stored thread denorms are cleared once every message is binned
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_list_threads_bin_folder_exposes_sender_snippet_and_count() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bin-list")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Fully Binned Thread",
            counterpart_email="first@example.com",
        )
        first = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="first@example.com",
            from_name="First Sender",
            subject="Fully Binned Thread",
            snippet="First message",
            is_read=True,
        )
        second = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="second@example.com",
            from_name="Second Sender",
            subject="Fully Binned Thread",
            snippet="Second message",
            is_read=True,
        )
        assert first is not None
        assert second is not None
        # Force a deterministic created_at order (Postgres `now()` is fixed
        # for the whole transaction, so two inserts in the same test
        # transaction could otherwise tie) — the lateral picks the newest.
        first.created_at = _now() - datetime.timedelta(minutes=5)
        second.created_at = _now()
        second.has_attachments = True
        await session.flush()

        # Bin BOTH messages so no LIVE message remains for the thread —
        # exactly the STORY-082 Finding-4 scenario: the old hardcoded
        # `deleted_at IS NULL` lateral predicate matches nothing here.
        await repo.bin_or_purge_message(message_id=first.id, owner_user_id=user_id)
        await repo.bin_or_purge_message(message_id=second.id, owner_user_id=user_id)
        await repo.recompute_thread_denorms(thread_id=thread.id)

        refreshed_thread = await session.get(MailThread, thread.id)
        assert refreshed_thread is not None
        # Stored denorms are cleared/zeroed once a thread is fully binned
        # (recompute_thread_denorms, unchanged by this fix) — the new
        # transient fields must carry the real Bin-row data instead.
        assert refreshed_thread.snippet is None
        assert refreshed_thread.message_count == 0

        threads, total = await repo.list_threads(owner_user_id=user_id, folder="bin")

        assert total == 1
        assert len(threads) == 1
        row = threads[0]
        assert row.id == thread.id
        assert row.last_from_name == "Second Sender"
        assert row.last_from_email == "second@example.com"
        assert row.last_has_attachments is True
        assert row.last_snippet == "Second message"
        assert row.last_folder_message_count == 2

        await session.rollback()


# ===========================================================================
# Test 13: list_threads — a purged message's thread drops out of Bin
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_list_threads_bin_folder_excludes_purged_message() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bin-purge-list")
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Purged Thread",
            counterpart_email="only@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="only@example.com",
            from_name="Only Sender",
            subject="Purged Thread",
            snippet="Only message",
            is_read=True,
        )
        assert message is not None

        # First DELETE bins it; second DELETE purges it (bin_or_purge_message
        # is idempotently two-stage — see its docstring).
        await repo.bin_or_purge_message(message_id=message.id, owner_user_id=user_id)
        purged = await repo.bin_or_purge_message(message_id=message.id, owner_user_id=user_id)
        assert purged is not None
        assert purged.purged_at is not None
        await repo.recompute_thread_denorms(thread_id=thread.id)

        threads, total = await repo.list_threads(owner_user_id=user_id, folder="bin")

        assert total == 0
        assert threads == []

        await session.rollback()
