"""Celery task: purge mail Bin rows older than 30 days (EPIC-28 / STORY-082, T12).

Mirrors ``trash_purge.py``'s purge policy and semantics (30-day retention,
``purged_at`` only, no physical DELETE, dry-run mode) but is deliberately a
SEPARATE sweep rather than an extension of ``trash.purge``: that task's
phase-1/phase-2 shape is built around *workspace-scoped* entities (leads,
accounts, deals, tasks, activities — each has an owning ``(organization_id,
workspace_id)`` and workspace-keyed RLS), whereas ``mail_messages`` is
*user-private* RLS exactly like ``inoutbound_email_setup``/``mail_sync_state``
(policy keyed on ``owner_user_id``, not ``workspace_id``) — folding it into
``trash.purge``'s per-(org, ws) RLS-context loop would require inventing a
second, incompatible enumeration shape inside that task. A single RLS-bypass
pass here (mirroring ``mail_sync.py``'s worker RLS pattern) is simpler and
correct for a user-keyed table.

Purge policy
------------
``mail_messages`` rows whose ``deleted_at`` (Bin) is older than
``now() - 30 days`` and whose ``purged_at`` IS NULL get ``purged_at`` set.
No rows are ever physically deleted (D4) — a purged row is simply invisible
in the Bin (``bin`` folder predicate: ``deleted_at IS NOT NULL AND
purged_at IS NULL``) forever after.

Thread denorm recompute
------------------------
Every affected message's thread has its denorms (``message_count``/
``unread_count``/``last_message_at``/``snippet``) recomputed via
``MailboxRepository.recompute_thread_denorms`` in the SAME transaction. In
practice this purge never CHANGES those denorms (a message already excluded
from "currently visible" by ``deleted_at IS NOT NULL`` stays excluded once
``purged_at`` is also set) — it is a defensive reconciliation, consistent
with calling it on every bin/restore/purge transition per STORY-082, and
cheap (bounded by the number of distinct threads touched).

S3 / storage ordering
----------------------
Attachment object cleanup is intentionally NOT performed here — mirrors
``trash_purge.py``'s documented delegation to the existing ``attachments.
purge_orphans`` hourly sweep. That sweep only reaps ``Attachment`` rows
still flagged ``is_temporary`` past their TTL; it does not (today) reap
``attachment_links``/``Attachment`` rows left behind by a purged parent of
any kind (mail message, lead, deal, ...) — this purge is consistent with
every other purge path in the codebase, not a new gap.

Worker RLS pattern (mirrors ``mail_sync.py``)
------------------------------------------------
- Uses ``worker_session_factory`` (NullPool) — NEVER the pooled web session
  factory.
- ``apply_session_rls(session, RlsContext(bypass=True))`` is called INSIDE
  ``session.begin()`` because ``SET LOCAL`` does not survive across the
  ``asyncio.run`` boundary (ADR-0005).
- Bypass is required — this sweep purges Bin rows across MANY different
  owning users in one process.

Dry-run mode
------------
When ``dry_run=True`` (default ``False``): counts stale Bin rows and logs
what WOULD be purged. No DB writes.

Beat schedule: daily at 04:45 UTC — distinct from the existing :00, :30,
03:00, 04:15, */15, */10, 02:30, */3, and (T12's sibling) every-minute
scheduled-send entries.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid

from sqlalchemy import select

from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.modules.mailbox.models import MailMessage
from app.modules.mailbox.repository import MailboxRepository
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# Retention window: Bin rows older than this many days are purged.
_RETENTION_DAYS = 30


@celery_app.task(
    name="mail.bin_purge",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_mail_bin(self, *, dry_run: bool = False) -> dict:
    """Purge (set ``purged_at`` on) mail Bin rows binned more than 30 days
    ago, across all owners. No physical DELETE — rows remain in the
    database forever but are invisible in the Bin thereafter."""
    return asyncio.run(_purge_mail_bin_async(dry_run=dry_run, task=self))


async def _purge_mail_bin_async(*, dry_run: bool = False, task=None) -> dict:  # noqa: ANN001
    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=_RETENTION_DAYS)
    token = set_rls_bypass(True)
    purged = 0
    try:
        async with worker_session_factory() as session, session.begin():
            # CRITICAL: apply RLS INSIDE the transaction — SET LOCAL does not
            # survive across the asyncio.run() boundary (ADR-0005).
            await apply_session_rls(session, RlsContext(bypass=True))

            stale_stmt = select(MailMessage).where(
                MailMessage.deleted_at.isnot(None),
                MailMessage.deleted_at < cutoff,
                MailMessage.purged_at.is_(None),
            )

            if dry_run:
                rows = (await session.execute(stale_stmt)).scalars().all()
                logger.info(
                    "mail.bin_purge DRY-RUN: would purge %d Bin rows. cutoff=%s",
                    len(rows),
                    cutoff.isoformat(),
                )
                return {"dry_run": True, "would_purge": len(rows)}

            rows = (await session.execute(stale_stmt)).scalars().all()
            now = datetime.datetime.now(datetime.UTC)
            thread_ids: set[uuid.UUID] = set()
            for row in rows:
                row.purged_at = now
                row.updated_at = now
                thread_ids.add(row.thread_id)
                purged += 1

            repo = MailboxRepository(session)
            for thread_id in thread_ids:
                await repo.recompute_thread_denorms(thread_id=thread_id)
    except Exception as exc:
        logger.exception("mail.bin_purge: failed: %s", exc)
        if task is not None:
            raise task.retry(exc=exc) from exc
        raise
    finally:
        reset_rls_context(token)

    logger.info("mail.bin_purge: purged=%d cutoff=%s", purged, cutoff.isoformat())
    return {"purged": purged}
