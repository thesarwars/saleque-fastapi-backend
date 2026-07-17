"""Celery task: scheduled-send sweep (EPIC-28 / STORY-082, T12).

Task inventory
--------------
mail.scheduled_send_sweep — periodic beat task (every minute): finds every
                      due ``mail_messages`` row (``folder='scheduled' AND
                      scheduled_at <= now() AND deleted_at IS NULL AND
                      purged_at IS NULL`` — the exact predicate the partial
                      index ``ix_mail_messages_scheduled_sweep`` covers, so
                      the query no-ops cheaply when nothing is due), row-locks
                      each with ``SELECT ... FOR UPDATE SKIP LOCKED``, and
                      fires it via ``MailboxService.fire_scheduled_send``
                      (which reuses ``_finalize_outbound`` — the same
                      SMTP-send + threading + Sent-persistence path
                      compose/reply/forward use).

Idempotency under concurrent sweeps (FOR UPDATE SKIP LOCKED)
--------------------------------------------------------------
The enumeration query and every message's fire both happen inside the SAME
transaction (``worker_session_factory() as session, session.begin()``) — the
row lock acquired by the enumeration ``SELECT ... FOR UPDATE`` is held for
the rest of that transaction. If a second beat tick starts a sweep while the
first is still mid-flight (a slow SMTP send, a beat misfire, etc.), its own
``FOR UPDATE SKIP LOCKED`` query simply SKIPS any row already locked by the
first sweep — it can never see, let alone fire, the same due message twice.
Once the first sweep's transaction commits (message now ``folder='sent'`` or
``folder='drafts'``, no longer matching the due predicate), the lock is
released and there is nothing left for a later sweep to pick up.

Per-message isolation
----------------------
Each fired message's processing runs inside its own ``session.
begin_nested()`` savepoint (mirrors ``mail_sync.py``'s per-message ingest
savepoint) — an unexpected bug while firing one message cannot poison the
rest of the batch or roll back an already-successful send earlier in the
same sweep. ``MailboxService.fire_scheduled_send`` itself never raises for
an expected failure (SMTP error, or the owner's SMTP config having been
removed/disabled since scheduling) — both persist the message back to
Drafts with ``send_error`` set instead, so a scheduled message is never
silently lost either way; the savepoint only guards against a genuine bug
in this worker's own code (e.g. a notification-create failure).

Fan-out (POST-COMMIT only)
-----------------------------
On a fire that lands in Drafts (send failure), one ``mail.
scheduled_send_failed`` notification is created for the owner in the same
transaction; ``notification.service.enqueue_fanout(...)`` is called only
AFTER ``async with session.begin()`` has exited (committed) — mirrors
``mail_sync.py``'s ``_sync_account_async`` / ``calendar_sync.py``'s
``poll_calendar_inbound``.

Worker RLS pattern (R4 — mirrors ``mail_sync.py`` exactly)
------------------------------------------------------------
- Uses ``worker_session_factory`` (NullPool) — NEVER the pooled web session
  factory.
- ``apply_session_rls(session, RlsContext(bypass=True))`` is called INSIDE
  ``session.begin()`` because ``SET LOCAL`` does not survive across the
  ``asyncio.run`` boundary (ADR-0005).
- Bypass is required because this sweep touches ``mail_messages`` across
  MANY different owning users in one process; every query still filters
  explicitly by ``owner_user_id`` (via ``MailboxService``/``MailboxRepository``,
  both of which take an explicit owner id) rather than relying on the
  disabled RLS policy.

Beat schedule: every minute (``crontab(minute="*")``, distinct cadence from
the existing entries — see ``app/workers/schedules.py``); the due-query
hits the partial ``ix_mail_messages_scheduled_sweep`` index and is a cheap
no-op when nothing is due (architect-approved cadence).
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.modules.mailbox.models import MailMessage
from app.modules.mailbox.service import MailboxService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


@celery_app.task(
    name="mail.scheduled_send_sweep",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def scheduled_send_sweep(self) -> dict:
    """Fire every due ``folder='scheduled'`` message. See the module
    docstring for the SKIP LOCKED idempotency / savepoint / fan-out
    rationale."""
    return asyncio.run(_scheduled_send_sweep_async(task=self))


async def _scheduled_send_sweep_async(*, task=None) -> dict:  # noqa: ANN001
    token = set_rls_bypass(True)
    sent = 0
    failed = 0
    new_notification_ids: list[uuid.UUID] = []
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS INSIDE the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005).
            await apply_session_rls(session, RlsContext(bypass=True))

            now = _utcnow()
            stmt = text(
                """
                SELECT id, owner_user_id
                FROM mail_messages
                WHERE folder = 'scheduled'
                  AND scheduled_at <= :now
                  AND deleted_at IS NULL
                  AND purged_at IS NULL
                ORDER BY scheduled_at
                FOR UPDATE SKIP LOCKED
                """
            )
            result = await session.execute(stmt, {"now": now})
            due = [(uuid.UUID(str(row[0])), uuid.UUID(str(row[1]))) for row in result.fetchall()]

            mailbox_svc = MailboxService(session)
            for message_id, owner_user_id in due:
                try:
                    async with session.begin_nested():
                        out = await mailbox_svc.fire_scheduled_send(
                            message_id, owner_user_id=owner_user_id
                        )
                except Exception:  # noqa: BLE001 — one message must not poison the batch
                    logger.exception(
                        "mail.scheduled_send_sweep: fire failed message=%s "
                        "(left scheduled, retried next sweep)",
                        message_id,
                    )
                    failed += 1
                    continue

                if out is None:
                    continue  # no longer a live due row (race) — nothing to do

                if out.folder == "sent":
                    sent += 1
                    continue

                # out.folder == "drafts" — SMTP failure or config removed at fire time.
                failed += 1
                row = await session.get(MailMessage, message_id)
                if row is None:
                    continue
                try:
                    async with session.begin_nested():
                        notif_ids = await _create_send_failed_notification(
                            session, message=row, owner_user_id=owner_user_id
                        )
                    new_notification_ids.extend(notif_ids)
                except Exception:  # noqa: BLE001 — best-effort; the message itself is kept
                    logger.exception(
                        "mail.scheduled_send_sweep: notification create failed for "
                        "message=%s (non-fatal)",
                        message_id,
                    )
    except Exception as exc:
        logger.exception("mail.scheduled_send_sweep: sweep failed: %s", exc)
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        reset_rls_context(token)

    # POST-COMMIT: fan out only after the notification rows are durably
    # committed (async with session.begin() above has already exited/committed
    # by this point) — mirrors mail_sync.py's _sync_account_async.
    if new_notification_ids:
        from app.modules.notification.service import enqueue_fanout  # noqa: PLC0415

        enqueue_fanout(new_notification_ids)

    logger.info("mail.scheduled_send_sweep: sent=%d failed=%d", sent, failed)
    return {"sent": sent, "failed": failed}


async def _create_send_failed_notification(
    session: AsyncSession, *, message: MailMessage, owner_user_id: uuid.UUID
) -> list[uuid.UUID]:
    """Create exactly ONE ``mail.scheduled_send_failed`` notification for
    *message*'s owner — module boundary: ``NotificationService``, lazy
    import (mirrors ``mail_sync.py``'s ``_create_message_notification``).
    The dedup key includes a fresh timestamp — unlike inbound ingestion,
    the SAME message row can be rescheduled and fail again later, and each
    such failure is a genuinely new event the owner should be told about."""
    from app.modules.notification.service import NotificationService  # noqa: PLC0415

    return await NotificationService(session).create(
        event_kind="mail.scheduled_send_failed",
        payload={"subject": message.subject, "send_error": message.send_error},
        recipients=[owner_user_id],
        channels=["in_app", "push"],
        dedup_key=f"mail.scheduled_send_failed:{message.id}:{_utcnow().isoformat()}",
        workspace_id=message.workspace_id,
        deep_link=f"/mail/drafts?message={message.id}",
    )
