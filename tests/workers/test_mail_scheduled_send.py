"""Tests for the scheduled-send sweep worker (EPIC-28 / STORY-082, T12).

All DB-touching tests connect to the real Postgres instance (mirrors
``tests/workers/test_mail_sync.py``) — the SKIP LOCKED idempotency
guarantee hinges on real Postgres row locks, which cannot be faithfully
proven with a fully-mocked session.

``EmailSetupService.send_email`` (the only network-touching call) is always
mocked at the class boundary (mirrors ``tests/modules/mailbox/
test_compose.py``) — no real SMTP connection is ever made.

Covers
------
- Idempotency under two overlapping sweeps: a row locked by one sweep
  (``FOR UPDATE SKIP LOCKED``, held open via a second, still-uncommitted
  session) is invisible to a concurrent sweep — no double send. Once the
  lock is released, a later sweep fires it exactly once.
- SMTP failure at fire time -> the message moves back to Drafts with
  ``send_error`` set, and exactly one ``mail.scheduled_send_failed``
  notification is created and fanned out strictly POST-COMMIT (proven the
  same way ``test_mail_sync.py`` proves it: making ``enqueue_fanout`` raise,
  and showing the DB rows are still durably committed despite that).
- Happy path: a due message is sent via the owner's SMTP with its stored
  threading headers (``in_reply_to``/``references``) and lands in Sent with
  ``rfc_message_id``/``is_read``/``sent_at`` set.
- Beat wiring: celery_app carries the sweep's beat entry and task name.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is used
only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import pytest
from app.modules.mailbox.models import MailMessage
from app.modules.mailbox.repository import MailboxRepository
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_SEND_EMAIL_PATH = "app.modules.email_setup.service.EmailSetupService.send_email"


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool session — a genuinely separate DB connection each time
    (needed to prove real row-lock behavior across "concurrent" sweeps)."""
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


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for a random suffix only, not an id
    user_email = f"{slug}@mail-sched-test.example.com"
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


async def _insert_email_setup(
    session: AsyncSession, *, user_id: uuid.UUID, email_address: str
) -> uuid.UUID:
    setup_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO inoutbound_email_setup
                (id, user_id, email_address, display_name, smtp_host, smtp_port,
                 smtp_username, smtp_password_encrypted, smtp_security, is_enabled,
                 created_at, updated_at)
            VALUES (:id, :user_id, :email, :display_name, :smtp_host, :smtp_port,
                    :smtp_username, :smtp_password, :smtp_security, true, now(), now())
            """
        ),
        {
            "id": str(setup_id),
            "user_id": str(user_id),
            "email": email_address,
            "display_name": "Scheduled Sender",
            "smtp_host": "smtp.mail-sched-test.example.com",
            "smtp_port": 587,
            "smtp_username": "smtpuser",
            "smtp_password": "ciphertext",
            "smtp_security": "starttls",
        },
    )
    return setup_id


class _Fixture:
    def __init__(self) -> None:
        self.org_id: uuid.UUID
        self.ws_id: uuid.UUID
        self.user_id: uuid.UUID
        self.user_email: str
        self.setup_id: uuid.UUID


async def _cleanup(fx: _Fixture) -> None:
    async with _new_session() as session:
        await session.begin()
        await _set_bypass(session)
        await session.execute(
            text("DELETE FROM notifications WHERE user_id = :u"), {"u": str(fx.user_id)}
        )
        await session.execute(
            text("DELETE FROM mail_messages WHERE owner_user_id = :u"), {"u": str(fx.user_id)}
        )
        await session.execute(
            text("DELETE FROM mail_threads WHERE owner_user_id = :u"), {"u": str(fx.user_id)}
        )
        await session.execute(
            text("DELETE FROM inoutbound_email_setup WHERE user_id = :u"), {"u": str(fx.user_id)}
        )
        await session.execute(
            text("DELETE FROM workspaces WHERE id = :ws"), {"ws": str(fx.ws_id)}
        )
        await session.execute(
            text("DELETE FROM organizations WHERE id = :o"), {"o": str(fx.org_id)}
        )
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(fx.user_id)})
        await session.commit()


@contextlib.asynccontextmanager
async def _seeded_account(label: str) -> AsyncGenerator[_Fixture]:
    fx = _Fixture()
    async with _new_session() as session:
        await session.begin()
        await _set_bypass(session)
        fx.org_id, fx.ws_id, fx.user_id, fx.user_email = await _insert_org_ws_user(
            session, label=label
        )
        fx.setup_id = await _insert_email_setup(
            session, user_id=fx.user_id, email_address=fx.user_email
        )
        await session.commit()
    try:
        yield fx
    finally:
        await _cleanup(fx)


async def _seed_scheduled_message(
    fx: _Fixture,
    *,
    scheduled_at: datetime.datetime,
    subject: str = "Scheduled Message",
    to: str = "recipient@example.com",
    in_reply_to: str | None = None,
    references_header: str | None = None,
) -> uuid.UUID:
    """Insert a live ``folder='scheduled'`` row directly via the repository
    (NOT ``MailboxService.compose`` — that enforces future-only scheduling,
    which a "due" seed row must deliberately violate)."""
    async with _new_session() as session:
        await session.begin()
        await _set_bypass(session)
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=fx.org_id,
            workspace_id=fx.ws_id,
            owner_user_id=fx.user_id,
            subject=subject,
            counterpart_email=to,
        )
        message = await repo.save_outbound_message(
            message_id=None,
            thread_id=thread.id,
            organization_id=fx.org_id,
            workspace_id=fx.ws_id,
            owner_user_id=fx.user_id,
            folder="scheduled",
            from_email=fx.user_email,
            from_name="Scheduled Sender",
            subject=subject,
            body_html="<p>Hi</p>",
            body_text="Hi",
            snippet="Hi",
            rfc_message_id=None,
            in_reply_to=in_reply_to,
            references_header=references_header,
            email_setup_id=fx.setup_id,
            sent_at=None,
            scheduled_at=scheduled_at,
            send_error=None,
            recipients=[{"kind": "to", "email": to, "position": 0}],
        )
        assert message is not None
        await session.commit()
        return message.id


async def _fetch_message(message_id: uuid.UUID) -> MailMessage:
    async with _new_session() as session:
        await session.begin()
        await _set_bypass(session)
        row = await session.get(MailMessage, message_id)
        assert row is not None
        await session.commit()
        return row


# ===========================================================================
# Idempotency: a lock held by one sweep hides the row from a concurrent one
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_concurrent_sweeps_skip_locked_no_double_send() -> None:
    from app.workers.tasks.mail_scheduled_send import _scheduled_send_sweep_async

    async with _seeded_account("concurrent") as fx:
        due_at = _utcnow() - datetime.timedelta(minutes=1)
        message_id = await _seed_scheduled_message(fx, scheduled_at=due_at)

        send_mock = AsyncMock(return_value="<concurrent-send@example.com>")

        # Session A row-locks the due message and HOLDS the lock open (no
        # commit yet) — simulates a first sweep still mid-flight.
        async with _new_session() as locker_session:
            await locker_session.begin()
            await _set_bypass(locker_session)
            await locker_session.execute(
                text("SELECT id FROM mail_messages WHERE id = :id FOR UPDATE SKIP LOCKED"),
                {"id": str(message_id)},
            )

            # A concurrent sweep (its own, separate DB session/transaction)
            # must SKIP the locked row entirely — no send, no changes.
            with patch(_SEND_EMAIL_PATH, send_mock):
                result_concurrent = await _scheduled_send_sweep_async()
            assert result_concurrent == {"sent": 0, "failed": 0}
            send_mock.assert_not_called()

            await locker_session.commit()  # releases the row lock

        # Now that the lock is released, a later sweep picks the row up and
        # fires it exactly once.
        with patch(_SEND_EMAIL_PATH, send_mock):
            result_later = await _scheduled_send_sweep_async()
        assert result_later == {"sent": 1, "failed": 0}
        send_mock.assert_called_once()

        row = await _fetch_message(message_id)
        assert row.folder == "sent"
        assert row.rfc_message_id == "<concurrent-send@example.com>"


# ===========================================================================
# SMTP failure at fire time -> Drafts + send_error + notification (post-commit)
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_smtp_failure_at_fire_moves_to_drafts_with_send_error_and_notifies() -> None:
    from app.workers.tasks.mail_scheduled_send import _scheduled_send_sweep_async

    async with _seeded_account("smtp-fail") as fx:
        due_at = _utcnow() - datetime.timedelta(minutes=1)
        message_id = await _seed_scheduled_message(
            fx, scheduled_at=due_at, subject="Will Fail At Fire"
        )

        with (
            patch(_SEND_EMAIL_PATH, AsyncMock(side_effect=ConnectionRefusedError("smtp down"))),
            patch(
                "app.modules.notification.service.enqueue_fanout",
                side_effect=RuntimeError("simulated broker failure"),
            ) as mock_enqueue,
            pytest.raises(RuntimeError, match="simulated broker failure"),
        ):
            await _scheduled_send_sweep_async()

        # The fan-out call happens strictly AFTER the worker's own
        # transaction has committed — proven functionally, not just by call
        # order: enqueue_fanout is made to RAISE, and since that call sits
        # entirely outside the worker's `session.begin()` block, the raise
        # can only propagate after that block already committed. So the
        # message + notification rows below must still be durably persisted
        # despite the "broker failure".
        mock_enqueue.assert_called_once()
        (fanned_ids,), _kwargs = mock_enqueue.call_args
        assert len(fanned_ids) == 1

        row = await _fetch_message(message_id)
        assert row.folder == "drafts", "an SMTP failure must never lose the message"
        assert row.send_error is not None
        assert row.scheduled_at is None

        async with _new_session() as session:
            await session.begin()
            await _set_bypass(session)
            notif = (
                await session.execute(
                    text(
                        "SELECT event_kind FROM notifications "
                        "WHERE user_id = :u AND event_kind = 'mail.scheduled_send_failed'"
                    ),
                    {"u": str(fx.user_id)},
                )
            ).one()
            assert notif.event_kind == "mail.scheduled_send_failed"
            await session.commit()


# ===========================================================================
# Happy path: due message fires with threading headers, lands in Sent
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_happy_path_fires_due_message_lands_in_sent_with_threading() -> None:
    from app.workers.tasks.mail_scheduled_send import _scheduled_send_sweep_async

    async with _seeded_account("happy-path") as fx:
        due_at = _utcnow() - datetime.timedelta(minutes=1)
        message_id = await _seed_scheduled_message(
            fx,
            scheduled_at=due_at,
            subject="Scheduled Reply",
            in_reply_to="<source@example.com>",
            references_header="<source@example.com>",
        )

        send_mock = AsyncMock(return_value="<fired@example.com>")
        with patch(_SEND_EMAIL_PATH, send_mock):
            result = await _scheduled_send_sweep_async()

        assert result == {"sent": 1, "failed": 0}
        send_mock.assert_called_once()
        _args, kwargs = send_mock.call_args
        assert kwargs["in_reply_to"] == "<source@example.com>"
        assert kwargs["references"] == ["<source@example.com>"]
        assert kwargs["to"] == ["recipient@example.com"]

        row = await _fetch_message(message_id)
        assert row.folder == "sent"
        assert row.rfc_message_id == "<fired@example.com>"
        assert row.is_read is True
        assert row.sent_at is not None
        assert row.scheduled_at is None


# ===========================================================================
# Beat wiring
# ===========================================================================


def test_beat_wiring_registered() -> None:
    import app.workers.tasks.mail_scheduled_send  # noqa: F401
    from app.workers.celery_app import celery_app

    assert "mail-scheduled-send-every-minute" in celery_app.conf.beat_schedule
    entry = celery_app.conf.beat_schedule["mail-scheduled-send-every-minute"]
    assert entry["task"] == "mail.scheduled_send_sweep"
    assert "mail.scheduled_send_sweep" in celery_app.tasks
