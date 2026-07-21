"""Integration tests for bulk thread actions — EPIC-28 (list-view multi-select).

Runs against a real Postgres session under RLS bypass, mirroring
``tests/modules/mailbox/test_bin_schedule.py`` — every scenario here hinges
on the real ``mail_messages``/``mail_threads`` denorm + Bin-lifecycle rules,
which a fully-mocked session can't prove. SMTP is never touched (no scenario
sends).

Test inventory
---------------
1.  test_bulk_route_registered — POST /mail/threads/bulk present in app.routes.
2.  test_bulk_read_marks_selected_threads_read — every unread message in the
    selected threads flips to read; thread ``unread_count`` recomputes to 0.
3.  test_bulk_unread_marks_selected_threads_unread — the reverse; already-read
    rows count as changed exactly once (no double-count), already-unread ones
    aren't recounted.
4.  test_bulk_important_then_not_important_round_trip — flagging via the Inbox
    selection and clearing via the Important-folder selection.
5.  test_bulk_delete_is_folder_scoped — deleting an Inbox selection bins only
    the inbox-side messages; the same thread's Sent copy is untouched.
6.  test_bulk_delete_in_bin_purges — a selection made in the Bin (already
    binned) is purged rather than re-binned.
7.  test_bulk_restore_in_bin_returns_messages_to_folder — restore clears
    ``deleted_at``; ``folder``/``is_read`` intact; denorms recover.
8.  test_bulk_restore_outside_bin_422 — restore is Bin-only.
9.  test_bulk_action_ignores_other_users_threads — another user's thread id
    matches nothing and their message is untouched (no cross-user write).

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is used
only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.mailbox.models import MailMessage, MailThread
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.service import MailboxService
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_BASE_URL = "/api/internal/mail"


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
            "email": f"{slug}@mbx-bulk-test.example.com",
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
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "name": f"{label} WS", "slug": f"ws-{slug}"},
    )
    return org_id, ws_id, user_id


async def _thread_with_message(
    repo: MailboxRepository,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    subject: str,
    folder: str = "inbox",
    is_read: bool = False,
    is_important: bool = False,
) -> tuple[MailThread, MailMessage]:
    """One thread carrying a single message in *folder*."""
    thread = await repo.resolve_or_create_thread(
        organization_id=org_id,
        workspace_id=ws_id,
        owner_user_id=user_id,
        subject=subject,
        counterpart_email=None,
    )
    message = await repo.insert_message(
        thread_id=thread.id,
        organization_id=org_id,
        workspace_id=ws_id,
        owner_user_id=user_id,
        direction="inbound" if folder == "inbox" else "outbound",
        folder=folder,
        from_email="them@example.com",
        subject=subject,
        snippet=subject,
        is_read=is_read,
        is_important=is_important,
    )
    assert message is not None
    return thread, message


# ===========================================================================
# 1. Route registration
# ===========================================================================


def test_bulk_route_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    assert (f"{_BASE_URL}/threads/bulk", frozenset({"POST"})) in route_set


# ===========================================================================
# 2. Bulk mark-read
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_read_marks_selected_threads_read() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-read")
        repo = MailboxRepository(session)
        thread_a, msg_a = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Alpha"
        )
        thread_b, msg_b = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Beta"
        )

        result = await MailboxService(session).bulk_thread_action(
            thread_ids=[thread_a.id, thread_b.id],
            owner_user_id=user_id,
            folder="inbox",
            action="read",
        )

        assert result.threads == 2
        assert result.messages == 2
        for message in (msg_a, msg_b):
            row = await session.get(MailMessage, message.id)
            assert row is not None
            assert row.is_read is True
        for thread in (thread_a, thread_b):
            thread_row = await session.get(MailThread, thread.id)
            assert thread_row is not None
            assert thread_row.unread_count == 0, "thread unread denorm must recompute"

        await session.rollback()


# ===========================================================================
# 3. Bulk mark-unread (already-unread rows aren't counted twice)
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_unread_marks_selected_threads_unread() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-unread")
        repo = MailboxRepository(session)
        thread_read, msg_read = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Was read", is_read=True
        )
        thread_unread, _ = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Was unread", is_read=False
        )

        result = await MailboxService(session).bulk_thread_action(
            thread_ids=[thread_read.id, thread_unread.id],
            owner_user_id=user_id,
            folder="inbox",
            action="unread",
        )

        assert result.threads == 2
        assert result.messages == 1, "the already-unread message must not count as changed"
        row = await session.get(MailMessage, msg_read.id)
        assert row is not None
        assert row.is_read is False
        thread_row = await session.get(MailThread, thread_read.id)
        assert thread_row is not None
        assert thread_row.unread_count == 1

        await session.rollback()


# ===========================================================================
# 4. Bulk important -> not_important round trip
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_important_then_not_important_round_trip() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-important")
        repo = MailboxRepository(session)
        thread, message = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Flag me"
        )
        svc = MailboxService(session)

        flagged = await svc.bulk_thread_action(
            thread_ids=[thread.id],
            owner_user_id=user_id,
            folder="inbox",
            action="important",
        )
        assert flagged.messages == 1
        row = await session.get(MailMessage, message.id)
        assert row is not None
        assert row.is_important is True

        # Cleared from the Important folder's own selection — that folder is a
        # cross-cutting predicate (is_important), not a `folder` column value.
        cleared = await svc.bulk_thread_action(
            thread_ids=[thread.id],
            owner_user_id=user_id,
            folder="important",
            action="not_important",
        )
        assert cleared.messages == 1
        await session.refresh(row)
        assert row.is_important is False

        await session.rollback()


# ===========================================================================
# 5. Bulk delete is folder-scoped
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_delete_is_folder_scoped() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-del-scope")
        repo = MailboxRepository(session)
        thread, inbox_msg = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Mixed thread"
        )
        sent_msg = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="outbound",
            folder="sent",
            from_email="me@example.com",
            subject="Mixed thread",
            snippet="My reply",
            is_read=True,
        )
        assert sent_msg is not None

        result = await MailboxService(session).bulk_thread_action(
            thread_ids=[thread.id],
            owner_user_id=user_id,
            folder="inbox",
            action="delete",
        )

        assert result.messages == 1, "only the inbox-side message may be binned"
        inbox_row = await session.get(MailMessage, inbox_msg.id)
        assert inbox_row is not None
        assert inbox_row.deleted_at is not None
        assert inbox_row.purged_at is None
        assert inbox_row.folder == "inbox", "folder preserved so restore knows where it came from"
        sent_row = await session.get(MailMessage, sent_msg.id)
        assert sent_row is not None
        assert sent_row.deleted_at is None, "the same thread's Sent copy must survive"

        await session.rollback()


# ===========================================================================
# 6. Bulk delete inside the Bin purges
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_delete_in_bin_purges() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-del-bin")
        repo = MailboxRepository(session)
        thread, message = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Already binned"
        )
        svc = MailboxService(session)
        await svc.delete_message(message.id, owner_user_id=user_id)

        result = await svc.bulk_thread_action(
            thread_ids=[thread.id],
            owner_user_id=user_id,
            folder="bin",
            action="delete",
        )

        assert result.messages == 1
        row = await session.get(MailMessage, message.id)
        assert row is not None
        assert row.purged_at is not None, "a Bin selection deletes forever"

        await session.rollback()


# ===========================================================================
# 7. Bulk restore from the Bin
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_restore_in_bin_returns_messages_to_folder() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-restore")
        repo = MailboxRepository(session)
        thread, message = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Restore me"
        )
        svc = MailboxService(session)
        await svc.delete_message(message.id, owner_user_id=user_id)

        result = await svc.bulk_thread_action(
            thread_ids=[thread.id],
            owner_user_id=user_id,
            folder="bin",
            action="restore",
        )

        assert result.messages == 1
        row = await session.get(MailMessage, message.id)
        assert row is not None
        assert row.deleted_at is None
        assert row.folder == "inbox"
        assert row.is_read is False, "read state must be untouched by restore"
        thread_row = await session.get(MailThread, thread.id)
        assert thread_row is not None
        assert thread_row.message_count == 1, "thread denorms must recover"
        assert thread_row.unread_count == 1

        await session.rollback()


# ===========================================================================
# 8. Restore outside the Bin -> 422
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_restore_outside_bin_422() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="bulk-restore-bad")
        repo = MailboxRepository(session)
        thread, _ = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Live message"
        )

        with pytest.raises(AppError) as exc_info:
            await MailboxService(session).bulk_thread_action(
                thread_ids=[thread.id],
                owner_user_id=user_id,
                folder="inbox",
                action="restore",
            )
        assert exc_info.value.code == "E_VALIDATION"
        assert exc_info.value.status_code == 422

        await session.rollback()


# ===========================================================================
# 9. Another user's thread ids match nothing
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_action_ignores_other_users_threads() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, owner_id = await _insert_org_ws_user(session, label="bulk-owner")
        _, _, other_id = await _insert_org_ws_user(session, label="bulk-other")
        repo = MailboxRepository(session)
        victim_thread, victim_msg = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=owner_id, subject="Not yours"
        )

        result = await MailboxService(session).bulk_thread_action(
            thread_ids=[victim_thread.id],
            owner_user_id=other_id,
            folder="inbox",
            action="delete",
        )

        assert result.threads == 0
        assert result.messages == 0
        row = await session.get(MailMessage, victim_msg.id)
        assert row is not None
        assert row.deleted_at is None, "a bulk action must never touch another user's message"

        await session.rollback()
