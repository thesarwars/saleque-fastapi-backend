"""Celery tasks: inbound mail sync worker (EPIC-28 / STORY-081, T11).

Task inventory
--------------
mail.sync_sweep    — periodic beat task: enumerates every ENABLED
                      ``inoutbound_email_setup`` row with an IMAP or POP3
                      section configured (raw SQL under RLS bypass, no ORM
                      model loaded — mirrors ``recurring_tasks
                      .recurrence_due_sweep``'s enumeration phase) and
                      dispatches one ``mail.sync_account`` sub-task per
                      account, each with a small per-index countdown jitter
                      to avoid a thundering herd against provider IMAP/POP3
                      servers. Scheduled via ``app/workers/schedules.py``
                      (``mail-sync-inbound-every-3-minutes``).
mail.sync_account   — per-account sync: reads the account's
                      ``mail_sync_state`` watermark, calls
                      ``EmailSetupService.fetch_since`` (IMAP preferred, POP3
                      fallback), ingests every returned raw message via
                      ``MailboxService.ingest_inbound`` (protocol-free,
                      dedupes by ``(owner_user_id, rfc_message_id)``),
                      advances the watermark, and notifies the owner (bell +
                      WS) for each genuinely NEW message.

Per-account isolation
----------------------
Each account gets its OWN Celery task invocation (dispatched by
``mail.sync_sweep``, never inlined into one shared loop/transaction) — this
is a STRONGER isolation guarantee than a shared-session loop: one account's
crash cannot poison another account's DB transaction, matches
``recurring_tasks.recurrence_due_sweep`` -> ``spawn_next_occurrence``
precedent exactly. Within an account, each fetched message's ingest (and its
notification-create call) additionally runs under its own
``session.begin_nested()`` savepoint (mirrors ``csvio.import``'s per-row
savepoint) so one malformed message can never poison the rest of that
account's sweep or lose an already-parsed message.

Backoff (no hot retry loop)
-----------------------------
``mail_sync_state.consecutive_failures`` is incremented on a per-account
``fetch_since`` failure (connection/auth/protocol errors — NOT Celery-level
retries; these are deliberately swallowed and recorded rather than raised,
so Celery's own retry_backoff never hot-retries a persistently-failing
mailbox within the same beat cycle) and reset to 0 on success.
``mail.sync_sweep``'s enumeration query excludes any account whose
``consecutive_failures >= _CONSECUTIVE_FAILURE_SKIP_THRESHOLD`` — it is
simply not dispatched again until a future sweep (the backoff window is the
beat cadence itself, not a Celery countdown). An unexpected exception
OUTSIDE the ``fetch_since`` call (a genuine bug, not an expected mailbox
failure) still propagates to Celery's own ``retry_backoff`` via
``task.retry()``.

Repeated-auth-failure surface
--------------------------------
When a ``fetch_since`` failure's message looks auth-related (see
``_looks_like_auth_failure``) AND has now happened
``_AUTH_FAILURE_SURFACE_THRESHOLD`` times in a row, the account's
``inoutbound_email_setup.last_test_status`` is flipped to ``'failure'`` (a
single transient failure does not flip it — "repeated", per STORY-081's
acceptance criteria). No such setter exists on ``EmailSetupService`` today
(only ``test_connection``'s own persisted outcome), and this worker was
scoped to never edit files under ``app/modules/email_setup/**`` (a sibling
task was mid-flight there) — so this, and the ``last_synced_at`` bump on a
successful sync, are both done via a direct raw-SQL ``UPDATE`` against
``inoutbound_email_setup`` under RLS bypass, mirroring
``trash_purge.py``'s established "operational cross-cutting column bump via
raw SQL under bypass" pattern rather than reaching into the module's ORM
layer. A follow-up should add a proper ``EmailSetupService`` setter for
these two columns.

Worker RLS pattern (R4 — mirrors ``calendar_sync`` / ``recurring_tasks``)
------------------------------------------------------------------------------
- Uses ``worker_session_factory`` (NullPool) — NEVER the pooled web session
  factory.
- ``apply_session_rls(session, RlsContext(bypass=True))`` is called INSIDE
  ``session.begin()`` because ``SET LOCAL`` does not survive across the
  ``asyncio.run`` boundary (ADR-0005).
- Bypass is required because this worker enumerates/touches
  ``inoutbound_email_setup`` / ``mail_sync_state`` / ``mail_messages`` across
  MANY different owning users in one process — every query still filters
  explicitly by ``user_id`` (via ``EmailSetupService.fetch_since`` /
  ``MailboxRepository`` / ``MailboxService.ingest_inbound``, all of which
  take an explicit owner id) rather than relying on the disabled RLS policy.

Fan-out (POST-COMMIT only)
-----------------------------
``NotificationService.create()`` never enqueues Celery tasks itself; this
worker owns the transaction boundary and calls
``notification.service.enqueue_fanout(new_notification_ids)`` only AFTER
``async with session.begin()`` has exited (i.e. committed) — mirrors
``calendar_sync.py``'s ``poll_calendar_inbound`` / ``csvio.py``'s import
completion notification.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.modules.email_setup.service import (
    EmailSetupService,
    ImapFetchSinceResult,
    ImapWatermark,
    Pop3FetchSinceResult,
    Pop3Watermark,
)
from app.modules.mailbox.models import MailMessage
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.service import MailboxService
from app.workers.celery_app import celery_app

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)

# Accounts whose mail_sync_state.consecutive_failures has reached this count
# are excluded from the next sweep's dispatch entirely (no hot retry loop) —
# they are picked up again automatically once a success (or a fresh
# consecutive_failures reset) brings the count back below the threshold.
_CONSECUTIVE_FAILURE_SKIP_THRESHOLD = 5

# An auth-looking fetch_since failure only flips last_test_status='failure'
# once it has happened this many times IN A ROW ("repeated", per STORY-081's
# acceptance criteria) — a single transient failure never surfaces it.
_AUTH_FAILURE_SURFACE_THRESHOLD = 2

# Simple index*small_jitter per-account countdown (seconds) so a sweep with
# many accounts doesn't hammer every IMAP/POP3 provider in the same instant.
_JITTER_SECONDS_PER_ACCOUNT = 2

# Case-insensitive substrings that mark a fetch_since failure as auth-related
# rather than a generic connection/protocol error — imaplib/poplib raise
# generic exception types for both, there is no typed auth-error class to
# catch (unlike CalendarService's GoogleCalendarAuthError).
_AUTH_ERROR_HINTS = ("auth", "login", "password", "credential", "denied")


@dataclasses.dataclass(frozen=True)
class _AccountRef:
    """The ``(id, user_id)`` shape ``MailboxService.ingest_inbound`` reads off
    its ``account`` argument — duck-typed, so this small local dataclass
    stands in for an ``inoutbound_email_setup`` row without importing the ORM
    model (mirrors ``tests/modules/mailbox/test_ingest.py``'s
    ``SimpleNamespace(id=..., user_id=...)`` account shape)."""

    id: uuid.UUID
    user_id: uuid.UUID


def _looks_like_auth_failure(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in _AUTH_ERROR_HINTS)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


# ---------------------------------------------------------------------------
# mail.sync_sweep — periodic beat task: enumerate + dispatch
# ---------------------------------------------------------------------------


@celery_app.task(
    name="mail.sync_sweep",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def sync_sweep(self) -> dict:
    """Enumerate every enabled, inbound-configured email setup and dispatch
    one ``mail.sync_account`` sub-task per account. See the module docstring
    for the isolation/backoff/jitter rationale."""
    return asyncio.run(_sync_sweep_async(task=self))


async def _sync_sweep_async(*, task=None) -> dict:  # noqa: ANN001
    token = set_rls_bypass(True)
    candidates: list[tuple[uuid.UUID, uuid.UUID]] = []
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS INSIDE the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005).
            await apply_session_rls(session, RlsContext(bypass=True))

            stmt = text(
                """
                SELECT es.id, es.user_id
                FROM inoutbound_email_setup es
                LEFT JOIN mail_sync_state mss ON mss.email_setup_id = es.id
                WHERE es.is_enabled = true
                  AND es.deleted_at IS NULL
                  AND (es.imap_host IS NOT NULL OR es.pop3_host IS NOT NULL)
                  AND COALESCE(mss.consecutive_failures, 0) < :threshold
                ORDER BY es.id
                """
            )
            result = await session.execute(
                stmt, {"threshold": _CONSECUTIVE_FAILURE_SKIP_THRESHOLD}
            )
            for row in result.fetchall():
                candidates.append((uuid.UUID(str(row[0])), uuid.UUID(str(row[1]))))
    except Exception as exc:
        logger.exception("mail.sync_sweep: enumeration failed: %s", exc)
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        reset_rls_context(token)

    dispatched = 0
    for index, (email_setup_id, user_id) in enumerate(candidates):
        sync_account.apply_async(
            args=[str(email_setup_id), str(user_id)],
            countdown=index * _JITTER_SECONDS_PER_ACCOUNT,
        )
        dispatched += 1

    logger.info("mail.sync_sweep: dispatched=%d candidates", dispatched)
    return {"dispatched": dispatched}


# ---------------------------------------------------------------------------
# mail.sync_account — per-account sync
# ---------------------------------------------------------------------------


@celery_app.task(
    name="mail.sync_account",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def sync_account(self, email_setup_id: str, user_id: str) -> dict:
    """Sync ONE account (see module docstring). One account's failure never
    affects any other account's task (each is dispatched, and runs, wholly
    independently — no shared session/transaction)."""
    return asyncio.run(
        _sync_account_async(email_setup_id=email_setup_id, user_id=user_id, task=self)
    )


async def _sync_account_async(
    *,
    email_setup_id: str,
    user_id: str,
    settings: Settings | None = None,
    task=None,  # noqa: ANN001
) -> dict:
    setup_uuid = uuid.UUID(email_setup_id)
    user_uuid = uuid.UUID(user_id)
    token = set_rls_bypass(True)
    new_notification_ids: list[uuid.UUID] = []
    result: dict = {}
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS INSIDE the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005).
            await apply_session_rls(session, RlsContext(bypass=True))

            mail_repo = MailboxRepository(session)
            setup_svc = EmailSetupService(session, settings=settings)
            mailbox_svc = MailboxService(session)

            setup_read = await setup_svc.get(user_id=user_uuid)
            if (
                setup_read is None
                or not setup_read.is_enabled
                or not (setup_read.imap_host or setup_read.pop3_host)
            ):
                # Defensive only — the sweep's enumeration query already
                # filters to exactly this shape; a race (disabled/deleted
                # between enumeration and this task running) is a silent
                # no-op, not a failure.
                result = {"synced": False, "reason": "not_configured"}
                return result

            sync_state = await mail_repo.get_sync_state(email_setup_id=setup_uuid)
            use_imap = bool(setup_read.imap_host)
            protocol = "imap" if use_imap else "pop3"
            started_at = _utcnow()

            watermark: ImapWatermark | Pop3Watermark
            if use_imap:
                watermark = ImapWatermark(
                    uid_validity=sync_state.imap_uidvalidity if sync_state else None,
                    last_uid=(sync_state.imap_last_uid or 0) if sync_state else 0,
                )
            else:
                seen = (
                    frozenset(sync_state.pop3_seen_uidls)
                    if sync_state and sync_state.pop3_seen_uidls
                    else frozenset()
                )
                watermark = Pop3Watermark(seen_uidls=seen)

            try:
                fetch_result = await setup_svc.fetch_since(
                    user_id=user_uuid, watermark=watermark
                )
            except Exception as exc:  # noqa: BLE001 — per-account isolation, recorded below
                consecutive_failures = (
                    sync_state.consecutive_failures if sync_state else 0
                ) + 1
                await mail_repo.upsert_sync_state(
                    email_setup_id=setup_uuid,
                    owner_user_id=user_uuid,
                    protocol=protocol,
                    values={
                        "last_sync_started_at": started_at,
                        "last_sync_error": str(exc)[:2000],
                        "consecutive_failures": consecutive_failures,
                    },
                )
                if (
                    _looks_like_auth_failure(exc)
                    and consecutive_failures >= _AUTH_FAILURE_SURFACE_THRESHOLD
                ):
                    await session.execute(
                        text(
                            "UPDATE inoutbound_email_setup "
                            "SET last_test_status = 'failure', last_test_error = :err, "
                            "    updated_at = now() "
                            "WHERE id = :id"
                        ),
                        {"err": str(exc)[:2000], "id": str(setup_uuid)},
                    )
                logger.warning(
                    "mail.sync_account: fetch_since failed account=%s "
                    "consecutive_failures=%d: %s",
                    setup_uuid,
                    consecutive_failures,
                    exc,
                )
                result = {"synced": False, "error": str(exc)}
                return result

            account_ref = _AccountRef(id=setup_uuid, user_id=user_uuid)
            ingested = 0
            fetched = 0
            fetched_uids: list[int] = []
            fetched_uidls: list[str] = []
            # UIDs/UIDLs whose ingest_inbound call itself raised (its own
            # begin_nested savepoint rolled back) — the watermark must not
            # advance past these, or a failed message is marked "seen" and
            # never re-fetched, permanently losing it (MAJOR fix).
            failed_uids: list[int] = []
            failed_uidls: list[str] = []

            if use_imap:
                assert isinstance(fetch_result, ImapFetchSinceResult)
                fetched_messages: list[tuple[int, bytes]] = list(fetch_result.messages)
                fetched_uids = [uid_ for uid_, _raw in fetched_messages]
            else:
                assert isinstance(fetch_result, Pop3FetchSinceResult)
                fetched_messages = list(fetch_result.messages)
                fetched_uidls = [uidl for uidl, _raw in fetched_messages]

            for identifier, raw in fetched_messages:
                fetched += 1
                try:
                    async with session.begin_nested():
                        message = await mailbox_svc.ingest_inbound(raw, account_ref)
                except Exception:  # noqa: BLE001 — one malformed message must not lose the rest
                    logger.error(
                        "mail.sync_account: ingest failed account=%s uid=%s "
                        "(message skipped this sweep, watermark held back so it "
                        "is retried next sweep)",
                        setup_uuid,
                        identifier,
                        exc_info=True,
                    )
                    if use_imap:
                        failed_uids.append(identifier)
                    else:
                        failed_uidls.append(identifier)
                    continue
                if message is None:
                    continue  # duplicate (owner_user_id, rfc_message_id) — idempotent no-op
                ingested += 1

                try:
                    async with session.begin_nested():
                        notif_ids = await _create_message_notification(
                            session, message=message, user_id=user_uuid
                        )
                    new_notification_ids.extend(notif_ids)
                except Exception:  # noqa: BLE001 — best-effort; the message itself is kept
                    logger.exception(
                        "mail.sync_account: notification create failed for message=%s "
                        "(non-fatal)",
                        message.id,
                    )

            # Advance the watermark — but never past a message that failed to
            # ingest (MAJOR fix). On a UIDVALIDITY change the fetch already
            # covered the whole mailbox from UID 1 — the baseline resets to 0
            # rather than keeping the old (now-meaningless) last_uid.
            #
            # NOTE: consecutive_failures here tracks fetch_since (connection/
            # auth/protocol) failures only, and is deliberately reset to 0 on
            # ANY successful fetch — a per-message ingest failure is a
            # distinct, already-logged-at-ERROR-above concern (surfaced via
            # ingest_failed below) and must not feed the account-level
            # auth/connection backoff counter.
            sync_values: dict[str, object] = {
                "last_sync_started_at": started_at,
                "last_sync_completed_at": _utcnow(),
                "last_sync_error": None,
                "consecutive_failures": 0,
            }
            if use_imap:
                assert isinstance(fetch_result, ImapFetchSinceResult)
                baseline = (
                    0
                    if (sync_state is None or fetch_result.uid_validity_changed)
                    else (sync_state.imap_last_uid or 0)
                )
                sync_values["imap_uidvalidity"] = fetch_result.uid_validity
                sync_values["imap_last_uid"] = (
                    (min(failed_uids) - 1)
                    if failed_uids
                    else max([*fetched_uids, baseline])
                )
            else:
                previous_seen = (
                    set(sync_state.pop3_seen_uidls)
                    if sync_state and sync_state.pop3_seen_uidls
                    else set()
                )
                successful_uidls = set(fetched_uidls) - set(failed_uidls)
                sync_values["pop3_seen_uidls"] = sorted(previous_seen | successful_uidls)

            await mail_repo.upsert_sync_state(
                email_setup_id=setup_uuid,
                owner_user_id=user_uuid,
                protocol=protocol,
                values=sync_values,
            )

            await session.execute(
                text(
                    "UPDATE inoutbound_email_setup "
                    "SET last_synced_at = now(), updated_at = now() "
                    "WHERE id = :id"
                ),
                {"id": str(setup_uuid)},
            )

            ingest_failed = len(failed_uids) + len(failed_uidls)
            result = {
                "synced": True,
                "fetched": fetched,
                "ingested": ingested,
                "ingest_failed": ingest_failed,
            }
    except Exception as exc:
        logger.exception(
            "mail.sync_account: unexpected error account=%s: %s", setup_uuid, exc
        )
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        reset_rls_context(token)

    # POST-COMMIT: fan out only after the notification rows are durably
    # committed (async with session.begin() above has already exited/committed
    # by this point) — mirrors calendar_sync.py's poll_calendar_inbound.
    if new_notification_ids:
        from app.modules.notification.service import enqueue_fanout  # noqa: PLC0415

        enqueue_fanout(new_notification_ids)

    return result


async def _create_message_notification(
    session: AsyncSession, *, message: MailMessage, user_id: uuid.UUID
) -> list[uuid.UUID]:
    """Create exactly ONE ``mail.message_received`` notification for *message*'s
    owner — module boundary: ``NotificationService``, lazy import (mirrors
    ``csvio.py``'s import-completion notification)."""
    from app.modules.notification.service import NotificationService  # noqa: PLC0415

    return await NotificationService(session).create(
        event_kind="mail.message_received",
        payload={
            "subject": message.subject,
            "from_name": message.from_name,
            "from_email": message.from_email,
        },
        recipients=[user_id],
        channels=["in_app", "push"],
        dedup_key=f"mail.message_received:{message.id}",
        workspace_id=message.workspace_id,
        deep_link=f"/mail/inbox?thread={message.thread_id}",
    )
