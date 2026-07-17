"""Integration tests for scheduled send + Bin lifecycle — EPIC-28 (STORY-082, T12).

Runs against a real Postgres session under RLS bypass (mirrors ``tests/
modules/mailbox/test_compose.py``'s approach — Bin/schedule transitions
hinge on the real ``mail_messages``/``mail_threads`` denorm rules, which
can't be faithfully proven with a fully-mocked session). SMTP is never
touched by any test in this file (all scenarios here stay in Drafts/
Scheduled/Bin — the "send now" branch of ``MailboxService`` is already
covered by ``test_compose.py``).

The 30-day mail Bin purge sweep (``app.workers.tasks.mail_bin_purge``) is
also exercised here rather than in a separate ``tests/workers/`` module —
this keeps it inside the directory the coordinator's test run targets
(``tests/modules/mailbox/``); it still runs against the same real DB and
worker code path (``worker_session_factory`` + RLS bypass) the worker uses
in production.

Test inventory
---------------
1.  test_mailbox_bin_schedule_routes_registered — DELETE/restore/empty-bin
    routes present in app.routes.
2.  test_compose_schedule_past_time_422 — a past ``scheduled_at`` -> 422
    E_VALIDATION; nothing persisted.
3.  test_compose_schedule_future_time_lands_in_scheduled — a future
    ``scheduled_at`` -> folder='scheduled', row persisted, no SMTP call.
4.  test_reschedule_existing_scheduled_message_updates_time — re-composing
    the same scheduled id with a new future time updates that SAME row's
    ``scheduled_at`` (no duplicate).
5.  test_cancel_schedule_converts_to_draft — re-composing a scheduled id
    with ``draft=true`` clears ``scheduled_at`` and moves it to Drafts.
5b. test_recompose_rejects_when_concurrently_already_sent — MINOR-4: an
    interactive re-save must not revert an already-sent message (fired by a
    concurrent scheduled-send sweep) back to Drafts/Scheduled.
6.  test_delete_bins_message_folder_and_read_state_preserved — first
    DELETE sets ``deleted_at``; ``folder``/``is_read`` untouched; thread
    denorms drop the message from the live count.
7.  test_delete_again_purges_then_idempotent_on_third_call — second DELETE
    (already binned) sets ``purged_at``; a third DELETE is a no-op (same
    ``purged_at`` timestamp), still succeeds.
8.  test_restore_returns_to_original_folder_read_intact — restore clears
    ``deleted_at``; ``folder``/``is_read`` unchanged; thread denorms
    recover.
9.  test_restore_on_purged_message_404 — a purged row can never be restored.
10. test_restore_on_never_binned_message_404 — restoring a live message
    (nothing to restore) is a 404.
11. test_empty_bin_purges_all_binned_rows_still_present_in_db — every
    binned row gets ``purged_at``; a still-live message is untouched; rows
    remain queryable (no hard delete, D4).
12. test_thread_denorms_recompute_across_bin_and_restore_two_message_thread
    — a 2-message thread's unread/message counts drop on bin and recover
    on restore.
13. test_bin_purge_sweep_31_days_purged_29_days_survives — the daily sweep
    purges a Bin row binned 31 days ago and leaves a 29-day-old one alone.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is
used only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import pytest
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.mailbox.models import MailMessage, MailThread
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.schemas import MailComposeIn
from app.modules.mailbox.service import MailboxService
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_BASE_URL = "/api/internal/mail"
_SEND_EMAIL_PATH = "app.modules.email_setup.service.EmailSetupService.send_email"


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
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """Insert user + org + workspace; return (org_id, ws_id, user_id, user_email)."""
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only, not an id
    user_email = f"{slug}@mbx-bin-test.example.com"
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
            "email": user_email,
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
    return org_id, ws_id, user_id, user_email


def _compose_payload(**overrides: object) -> MailComposeIn:
    defaults: dict[str, object] = {
        "to": ["recipient@example.com"],
        "cc": [],
        "bcc": [],
        "subject": "Hello there",
        "body_html": "<p>Hi</p>",
        "body_text": "Hi",
        "draft": False,
    }
    defaults.update(overrides)
    return MailComposeIn(**defaults)


# ===========================================================================
# 1. Route registration
# ===========================================================================


def test_mailbox_bin_schedule_routes_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    expected = [
        (f"{_BASE_URL}/messages/{{message_id}}", frozenset({"DELETE"})),
        (f"{_BASE_URL}/messages/{{message_id}}/restore", frozenset({"POST"})),
        (f"{_BASE_URL}/bin/empty", frozenset({"POST"})),
    ]
    for path, methods in expected:
        assert (path, methods) in route_set, f"Route {list(methods)[0]} {path!r} not registered"


# ===========================================================================
# 2. Past scheduled_at -> 422, nothing persisted
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_schedule_past_time_422() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="past-sched")
        svc = MailboxService(session)

        past = _now() - datetime.timedelta(minutes=5)
        with pytest.raises(AppError) as exc_info:
            await svc.compose(
                _compose_payload(scheduled_at=past),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        assert exc_info.value.code == "E_VALIDATION"
        assert exc_info.value.status_code == 422

        rows = (
            await session.execute(
                text("SELECT COUNT(*) FROM mail_messages WHERE owner_user_id = :u"),
                {"u": str(user_id)},
            )
        ).scalar_one()
        assert rows == 0, "nothing should be persisted for a rejected schedule"

        await session.rollback()


# ===========================================================================
# 3. Future scheduled_at -> Scheduled, no SMTP call
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_schedule_future_time_lands_in_scheduled() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="fut-sched")
        svc = MailboxService(session)

        future = _now() + datetime.timedelta(hours=1)
        with patch(_SEND_EMAIL_PATH, new=AsyncMock()) as send_mock:
            result = await svc.compose(
                _compose_payload(scheduled_at=future),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        send_mock.assert_not_called()

        assert result.folder == "scheduled"
        assert result.scheduled_at is not None
        row = await session.get(MailMessage, result.id)
        assert row is not None
        assert row.folder == "scheduled"
        assert row.rfc_message_id is None

        await session.rollback()


# ===========================================================================
# 4. Reschedule updates the SAME row's scheduled_at
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reschedule_existing_scheduled_message_updates_time() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="resched")
        svc = MailboxService(session)

        first_time = _now() + datetime.timedelta(hours=1)
        first = await svc.compose(
            _compose_payload(scheduled_at=first_time),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert first.folder == "scheduled"

        second_time = _now() + datetime.timedelta(hours=2)
        second = await svc.compose(
            _compose_payload(id=first.id, scheduled_at=second_time),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert second.id == first.id
        assert second.folder == "scheduled"
        assert abs((second.scheduled_at - second_time).total_seconds()) < 1

        count = (
            await session.execute(
                text("SELECT COUNT(*) FROM mail_messages WHERE owner_user_id = :u"),
                {"u": str(user_id)},
            )
        ).scalar_one()
        assert count == 1, "rescheduling must update the same row, not insert a new one"

        await session.rollback()


# ===========================================================================
# 5. Cancel-schedule converts to Drafts
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cancel_schedule_converts_to_draft() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="cancel")
        svc = MailboxService(session)

        scheduled = await svc.compose(
            _compose_payload(scheduled_at=_now() + datetime.timedelta(hours=1)),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert scheduled.folder == "scheduled"

        cancelled = await svc.compose(
            _compose_payload(id=scheduled.id, draft=True),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert cancelled.id == scheduled.id
        assert cancelled.folder == "drafts"
        assert cancelled.scheduled_at is None

        await session.rollback()


# ===========================================================================
# 5b. MINOR-4: re-save race with the scheduled-send sweep
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_recompose_rejects_when_concurrently_already_sent() -> None:
    """An interactive re-save of a scheduled message must not silently
    revert it back to Drafts/Scheduled if a concurrent sweep has already
    fired it. Simulates the race by pre-loading ``existing`` into the
    session's identity map at 'scheduled' (mirroring ``compose()``'s own
    initial read), then committing the "already sent" state via a raw-SQL
    UPDATE that bypasses the ORM identity map entirely (mirrors a genuinely
    separate transaction's commit landing between the two reads) — proving
    the guard's ``session.refresh()`` picks up the CURRENT row rather than
    trusting the now-stale identity-mapped object."""
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="race")
        svc = MailboxService(session)

        scheduled = await svc.compose(
            _compose_payload(scheduled_at=_now() + datetime.timedelta(hours=1)),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert scheduled.folder == "scheduled"

        preloaded = await MailboxRepository(session).get_message_for_owner(
            message_id=scheduled.id, owner_user_id=user_id
        )
        assert preloaded is not None
        assert preloaded.folder == "scheduled"

        await session.execute(
            text(
                "UPDATE mail_messages SET folder = 'sent', scheduled_at = NULL, "
                "sent_at = now(), rfc_message_id = :mid WHERE id = :id"
            ),
            {"id": str(scheduled.id), "mid": f"<race-{scheduled.id}@example.com>"},
        )

        with pytest.raises(AppError) as exc_info:
            await svc.compose(
                _compose_payload(id=scheduled.id, subject="Edited after send"),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        assert exc_info.value.code == "E_VALIDATION"
        assert exc_info.value.status_code == 422

        row = await session.get(MailMessage, scheduled.id, populate_existing=True)
        assert row is not None
        assert row.folder == "sent", "the already-sent row must remain sent, not reverted"
        assert row.subject != "Edited after send"

        await session.rollback()


# ===========================================================================
# 6. DELETE bins the message; folder + read state preserved
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_delete_bins_message_folder_and_read_state_preserved() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="bin-delete")
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Inbox Message",
            counterpart_email="them@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Inbox Message",
            snippet="Hi",
            is_read=True,
        )
        assert message is not None

        svc = MailboxService(session)
        result = await svc.delete_message(message.id, owner_user_id=user_id)

        assert result.folder == "inbox", "folder value must be preserved through the Bin move"
        assert result.is_read is True, "read state must be untouched"
        assert result.deleted_at is not None
        assert result.purged_at is None

        row = await session.get(MailMessage, message.id)
        assert row is not None
        assert row.deleted_at is not None
        assert row.folder == "inbox"

        thread_row = await session.get(MailThread, thread.id)
        assert thread_row is not None
        assert thread_row.message_count == 0, "binned message must drop out of thread denorms"
        assert thread_row.unread_count == 0

        await session.rollback()


# ===========================================================================
# 7. Second DELETE purges; third is an idempotent no-op
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_delete_again_purges_then_idempotent_on_third_call() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="bin-purge-item")
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Purge Me",
            counterpart_email="them@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Purge Me",
            snippet="Hi",
            is_read=True,
        )
        assert message is not None

        svc = MailboxService(session)
        first = await svc.delete_message(message.id, owner_user_id=user_id)
        assert first.deleted_at is not None
        assert first.purged_at is None

        second = await svc.delete_message(message.id, owner_user_id=user_id)
        assert second.purged_at is not None, "second DELETE on an already-binned row purges it"

        third = await svc.delete_message(message.id, owner_user_id=user_id)
        assert third.purged_at == second.purged_at, (
            "a repeat DELETE on an already-purged row must be a no-op (same timestamp)"
        )
        assert third.deleted_at == second.deleted_at

        await session.rollback()


# ===========================================================================
# 8. Restore returns to original folder, read state intact
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_restore_returns_to_original_folder_read_intact() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="restore-basic")
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Restore Me",
            counterpart_email="them@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Restore Me",
            snippet="Hi",
            is_read=False,
        )
        assert message is not None

        svc = MailboxService(session)
        binned = await svc.delete_message(message.id, owner_user_id=user_id)
        assert binned.deleted_at is not None

        restored = await svc.restore_message(message.id, owner_user_id=user_id)
        assert restored.folder == "inbox"
        assert restored.deleted_at is None
        assert restored.is_read is False, "read state must be untouched by restore"

        thread_row = await session.get(MailThread, thread.id)
        assert thread_row is not None
        assert thread_row.message_count == 1, "restored message must re-enter thread denorms"
        assert thread_row.unread_count == 1

        await session.rollback()


# ===========================================================================
# 9-10. Restore is 404 on a purged row, and on a never-binned row
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_restore_on_purged_message_404() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="restore-purged")
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Gone Forever",
            counterpart_email="them@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Gone Forever",
            snippet="Hi",
            is_read=True,
        )
        assert message is not None

        svc = MailboxService(session)
        await svc.delete_message(message.id, owner_user_id=user_id)  # -> Bin
        await svc.delete_message(message.id, owner_user_id=user_id)  # -> purged

        with pytest.raises(AppError) as exc_info:
            await svc.restore_message(message.id, owner_user_id=user_id)
        assert exc_info.value.code == "E_NOT_FOUND"
        assert exc_info.value.status_code == 404

        await session.rollback()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_restore_on_never_binned_message_404() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="restore-live")
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Still Alive",
            counterpart_email="them@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Still Alive",
            snippet="Hi",
            is_read=True,
        )
        assert message is not None

        svc = MailboxService(session)
        with pytest.raises(AppError) as exc_info:
            await svc.restore_message(message.id, owner_user_id=user_id)
        assert exc_info.value.code == "E_NOT_FOUND"

        await session.rollback()


# ===========================================================================
# 11. Empty Bin purges every binned row; rows remain in the DB
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_empty_bin_purges_all_binned_rows_still_present_in_db() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="empty-bin")
        repo = MailboxRepository(session)

        async def _seed(subject: str) -> MailMessage:
            thread = await repo.resolve_or_create_thread(
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=user_id,
                subject=subject,
                counterpart_email="them@example.com",
            )
            msg = await repo.insert_message(
                thread_id=thread.id,
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=user_id,
                direction="inbound",
                folder="inbox",
                from_email="them@example.com",
                subject=subject,
                snippet="Hi",
                is_read=True,
            )
            assert msg is not None
            return msg

        binned_a = await _seed("Binned A")
        binned_b = await _seed("Binned B")
        still_live = await _seed("Still Live")

        svc = MailboxService(session)
        await svc.delete_message(binned_a.id, owner_user_id=user_id)
        await svc.delete_message(binned_b.id, owner_user_id=user_id)

        result = await svc.empty_bin(owner_user_id=user_id)
        assert result.purged == 2

        row_a = await session.get(MailMessage, binned_a.id)
        row_b = await session.get(MailMessage, binned_b.id)
        row_live = await session.get(MailMessage, still_live.id)
        assert row_a is not None and row_a.purged_at is not None
        assert row_b is not None and row_b.purged_at is not None
        assert row_live is not None and row_live.purged_at is None and row_live.deleted_at is None

        await session.rollback()


# ===========================================================================
# 12. Thread denorms recompute across bin/restore on a 2-message thread
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_thread_denorms_recompute_across_bin_and_restore_two_message_thread() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="denorm-2msg")
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Two Message Thread",
            counterpart_email="them@example.com",
        )
        read_msg = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Two Message Thread",
            snippet="First",
            is_read=True,
        )
        unread_msg = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Two Message Thread",
            snippet="Second",
            is_read=False,
        )
        assert read_msg is not None and unread_msg is not None

        thread_row = await session.get(MailThread, thread.id)
        assert thread_row.message_count == 2
        assert thread_row.unread_count == 1

        svc = MailboxService(session)
        await svc.delete_message(unread_msg.id, owner_user_id=user_id)

        await session.refresh(thread_row)
        assert thread_row.message_count == 1
        assert thread_row.unread_count == 0

        await svc.restore_message(unread_msg.id, owner_user_id=user_id)

        await session.refresh(thread_row)
        assert thread_row.message_count == 2
        assert thread_row.unread_count == 1

        await session.rollback()


# ===========================================================================
# 13. 30-day Bin purge sweep: 31 days -> purged, 29 days -> survives
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bin_purge_sweep_31_days_purged_29_days_survives() -> None:
    from app.workers.tasks.mail_bin_purge import _purge_mail_bin_async

    async with _new_session() as session:
        await session.begin()
        await _set_bypass(session)
        org_id, ws_id, user_id, _ = await _insert_org_ws_user(session, label="purge-sweep")
        repo = MailboxRepository(session)

        async def _seed_binned(subject: str, *, deleted_days_ago: int) -> uuid.UUID:
            thread = await repo.resolve_or_create_thread(
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=user_id,
                subject=subject,
                counterpart_email="them@example.com",
            )
            msg = await repo.insert_message(
                thread_id=thread.id,
                organization_id=org_id,
                workspace_id=ws_id,
                owner_user_id=user_id,
                direction="inbound",
                folder="inbox",
                from_email="them@example.com",
                subject=subject,
                snippet="Hi",
                is_read=True,
            )
            assert msg is not None
            deleted_at = _now() - datetime.timedelta(days=deleted_days_ago)
            await session.execute(
                text("UPDATE mail_messages SET deleted_at = :d WHERE id = :id"),
                {"d": deleted_at, "id": str(msg.id)},
            )
            return msg.id

        old_id = await _seed_binned("Old Bin Row", deleted_days_ago=31)
        recent_id = await _seed_binned("Recent Bin Row", deleted_days_ago=29)

        # Commit (not rollback) so the worker's OWN session (a separate
        # connection) can see these rows — the sweep opens its own
        # worker_session_factory(). Cleaned up explicitly in `finally` below.
        await session.commit()

    try:
        result = await _purge_mail_bin_async()
        assert result["purged"] >= 1

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            old_row = await session.get(MailMessage, old_id)
            recent_row = await session.get(MailMessage, recent_id)
            assert old_row is not None and old_row.purged_at is not None, (
                "a 31-day-old Bin row must be purged by the sweep"
            )
            assert recent_row is not None and recent_row.purged_at is None, (
                "a 29-day-old Bin row must survive the sweep"
            )
            await session.rollback()
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await session.execute(
                text("DELETE FROM mail_messages WHERE owner_user_id = :u"), {"u": str(user_id)}
            )
            await session.execute(
                text("DELETE FROM mail_threads WHERE owner_user_id = :u"), {"u": str(user_id)}
            )
            await session.execute(text("DELETE FROM workspaces WHERE id = :w"), {"w": str(ws_id)})
            await session.execute(
                text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)}
            )
            await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})
