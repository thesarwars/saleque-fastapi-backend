"""Celery task: purge records soft-deleted more than 30 days ago (EPIC-16, STORY-061, T9).

Purge policy
------------
Records in leads / accounts / deals / tasks / activities whose ``deleted_at``
is older than ``now() - 30 days`` and whose ``purged_at`` is NULL are purged.
No rows are ever physically deleted — purge sets ``purged_at`` so the record
is invisible in the trash but remains in the database forever.

Purge path
----------
For each stale record the task delegates to the owning service's ``purge()``
method, which sets ``purged_at`` and writes a per-record "<kind>.purged"
audit row in the same transaction.  An additional normalised "record.purged" audit
row is also written (as specified in STORY-061 T9) with::

    action="record.purged",
    organization_id=<record org>,
    user_id=None,
    metadata={"kind": kind, "id": str(record_id), "workspace_id": str(workspace_id)},

This results in two audit rows per record: one from the service (``<kind>.purged``)
and one normalised worker-level row (``record.purged``).  Both are written inside
the same ``session.begin()`` block so they commit atomically with the delete.

Worker RLS pattern (CRITICAL — matches analytics.py exactly)
------------------------------------------------------------
- Phase 1: Enumerate all (organization_id, workspace_id) pairs that have stale
  soft-deleted rows.  This phase uses a bare ``set_rls_bypass(True)`` + raw SQL
  across all five entity tables to discover (org, ws) groups without opening
  an RLS-scoped session.  No ORM models are loaded in phase 1.

- Phase 2: For each (org, ws) group, open a fresh ``worker_session_factory()``
  session (NullPool — Celery-safe), call ``apply_session_rls(session, RlsContext(
  org, ws, user_id=None, bypass=False))`` INSIDE ``session.begin()``, then call
  each service's ``hard_delete()`` within that transaction.  This is the same
  pattern used by other worker tasks that need per-tenant RLS-scoped sessions.

  ``set_rls_bypass(True)`` is set as a context-var for the duration of the
  outer coroutine so that inner calls that check the bypass flag in Python still
  see the correct state; ``reset_rls_context(token)`` is always called in the
  ``finally`` block.

S3 / storage ordering
---------------------
Attachment object cleanup is **fully delegated** to the existing
``attachments.purge_orphans`` worker.  When a hard-delete removes attachment_link
rows, those rows become orphans that the existing worker already prunes every hour.
No S3 deletes are issued here, avoiding duplication and ensuring the post-commit
ordering guarantee is already satisfied by the orphan-purge worker's design.

The code still contains the post-commit try/except hook as a documented insertion
point in case direct S3 cleanup is ever needed.

Dry-run mode
------------
When ``dry_run=True`` (default ``False``): counts stale rows per entity kind and
logs what WOULD be purged.  No DB deletes, no S3 deletes, no audit rows.

Beat schedule: daily at 04:15 UTC (distinct from existing :00, :30, 03:00 entries).

Manual invocation::

    # Dry-run — safe to run any time
    celery -A app.workers.celery_app call trash.purge --kwargs '{"dry_run": true}'

    # Real purge
    celery -A app.workers.celery_app call trash.purge

    # Python REPL (inside the running container / venv)
    import asyncio
    from app.workers.tasks.trash_purge import _purge_async
    asyncio.run(_purge_async(dry_run=True))
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid

from sqlalchemy import text

from app.db.rls import RlsContext, apply_session_rls, reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# Retention window: rows deleted more than this many days ago are purged.
_RETENTION_DAYS = 30

# Entity kinds and their source tables (for phase-1 enumeration).
_KIND_TABLE: dict[str, str] = {
    "lead": "leads",
    "account": "accounts",
    "deal": "deals",
    "task": "tasks",
    "activity": "activities",
}


# ---------------------------------------------------------------------------
# Celery task entry point
# ---------------------------------------------------------------------------


@celery_app.task(
    name="trash.purge",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_trash(self, *, dry_run: bool = False) -> dict:
    """Purge records soft-deleted more than 30 days ago across all workspaces.

    Sets purged_at on each stale record (no physical DELETE). Rows remain in
    the database forever but are invisible everywhere after purging.

    Parameters
    ----------
    dry_run:
        When True, only count and log stale rows — do NOT delete anything.
        Default is False.

    Returns a dict with per-kind counts: ``{"purged": {"lead": N, ...}, "total": N}``
    (or ``{"would_purge": {...}, "total": N, "dry_run": True}`` for dry-run).
    """
    return asyncio.run(_purge_async(dry_run=dry_run, task=self))


# ---------------------------------------------------------------------------
# Async implementation
# ---------------------------------------------------------------------------


async def _purge_async(*, dry_run: bool = False, task=None) -> dict:
    """Core purge logic.  Called by the Celery task and directly in tests."""
    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=_RETENTION_DAYS)

    # ------------------------------------------------------------------
    # Phase 1: enumerate (organization_id, workspace_id, kind, [ids])
    # across all entity tables under RLS bypass (no tenant filtering).
    # We do a single raw-SQL pass per table to collect stale row metadata.
    # No ORM model objects are loaded in this phase.
    # ------------------------------------------------------------------
    # Structure: {(org_id_str, ws_id_str): {kind: [record_id, ...]}}
    groups: dict[tuple[str, str], dict[str, list[uuid.UUID]]] = {}

    token = set_rls_bypass(True)
    try:
        async with worker_session_factory() as session, session.begin():
            for kind, table in _KIND_TABLE.items():
                stmt = text(
                    f"""
                    SELECT id, organization_id, workspace_id
                    FROM {table}
                    WHERE deleted_at IS NOT NULL
                      AND deleted_at < :cutoff
                      AND purged_at IS NULL
                    ORDER BY organization_id, workspace_id, id
                    """  # noqa: S608
                )
                result = await session.execute(stmt, {"cutoff": cutoff})
                rows = result.fetchall()

                for row in rows:
                    record_id = uuid.UUID(str(row[0]))
                    org_str = str(row[1])
                    ws_str = str(row[2])
                    key = (org_str, ws_str)
                    groups.setdefault(key, {}).setdefault(kind, []).append(record_id)

    finally:
        reset_rls_context(token)

    # ------------------------------------------------------------------
    # Dry-run: just report counts and return.
    # ------------------------------------------------------------------
    if dry_run:
        kind_counts: dict[str, int] = {kind: 0 for kind in _KIND_TABLE}
        total = 0
        for kind_map in groups.values():
            for kind, ids in kind_map.items():
                kind_counts[kind] += len(ids)
                total += len(ids)
        logger.info(
            "trash.purge DRY-RUN: would purge %d records across %d workspaces. "
            "Breakdown: %s  cutoff=%s",
            total,
            len(groups),
            kind_counts,
            cutoff.isoformat(),
        )
        return {"dry_run": True, "would_purge": kind_counts, "total": total}

    # ------------------------------------------------------------------
    # Phase 2: for each (org, ws) group, open a fresh RLS-scoped session
    # and hard-delete each stale record via the owning service.
    # Each (org, ws) group is its own transaction — a failure in one group
    # does not roll back other groups.
    # ------------------------------------------------------------------
    kind_purged: dict[str, int] = {kind: 0 for kind in _KIND_TABLE}
    total_purged = 0

    for (org_str, ws_str), kind_map in groups.items():
        org_id = uuid.UUID(org_str)
        ws_id = uuid.UUID(ws_str)

        token = set_rls_bypass(True)
        try:
            async with worker_session_factory() as session, session.begin():
                # CRITICAL: apply RLS inside the transaction — SET LOCAL does not
                # survive across asyncio.run boundaries (ADR-0005).
                rls_ctx = RlsContext(
                    organization_id=org_id,
                    workspace_id=ws_id,
                    user_id=None,
                    bypass=False,
                )
                await apply_session_rls(session, rls_ctx)

                # Lazy-import services inside the session scope (consistent with
                # the approach used throughout other worker tasks).
                from app.modules.account.service import AccountService
                from app.modules.activity.service import ActivityService
                from app.modules.audit_log.service import AuditLogService
                from app.modules.deal.service import DealService
                from app.modules.lead.service import LeadService
                from app.modules.task.service import TaskService

                _svc_map = {
                    "lead": LeadService(session),
                    "account": AccountService(session),
                    "deal": DealService(session),
                    "task": TaskService(session),
                    "activity": ActivityService(session),
                }
                audit_svc = AuditLogService(session)

                for kind, record_ids in kind_map.items():
                    svc = _svc_map[kind]
                    for record_id in record_ids:
                        try:
                            # purge sets purged_at and writes <kind>.purged audit.
                            # Never issues a physical DELETE — rows stay in DB forever.
                            await svc.purge(
                                record_id,
                                workspace_id=ws_id,
                                organization_id=org_id,
                                actor_user_id=None,
                            )

                            # Normalised worker-level audit row (spec: action="record.purged").
                            # This is IN ADDITION to the service's own "<kind>.purged" row.
                            await audit_svc.record(
                                action="record.purged",
                                organization_id=org_id,
                                user_id=None,
                                resource_type=kind,
                                resource_id=str(record_id),
                                metadata={
                                    "kind": kind,
                                    "id": str(record_id),
                                    "workspace_id": str(ws_id),
                                },
                            )

                            kind_purged[kind] += 1
                            total_purged += 1
                            logger.debug(
                                "trash.purge: purged (set purged_at) kind=%s id=%s ws=%s org=%s",
                                kind,
                                record_id,
                                ws_id,
                                org_id,
                            )

                        except Exception as record_exc:  # noqa: BLE001
                            # Log and skip — do not let one bad record abort the
                            # entire (org, ws) transaction.  The next scheduled
                            # run will retry records that failed.
                            logger.warning(
                                "trash.purge: failed to hard-delete kind=%s id=%s "
                                "ws=%s org=%s: %r",
                                kind,
                                record_id,
                                ws_id,
                                org_id,
                                record_exc,
                            )

        except Exception as group_exc:  # noqa: BLE001
            logger.exception(
                "trash.purge: error processing org=%s ws=%s: %r — skipping group",
                org_str,
                ws_str,
                group_exc,
            )
        finally:
            reset_rls_context(token)

        # ------------------------------------------------------------------
        # Post-commit hook: S3 / storage cleanup.
        #
        # DECISION: S3 object cleanup is fully delegated to the existing
        # ``attachments.purge_orphans`` worker (runs hourly).  When hard_delete
        # removes attachment_link rows the orphan-purge worker will detect and
        # remove the corresponding S3 objects on its next run.  This avoids
        # duplication and keeps the post-commit ordering guarantee.
        #
        # If direct S3 cleanup is ever needed here, add it inside the try/except
        # below so that storage failures do NOT roll back the already-committed
        # DB deletes.
        # ------------------------------------------------------------------
        try:
            pass  # storage cleanup delegated to attachments.purge_orphans
        except Exception as s3_exc:  # noqa: BLE001
            logger.warning(
                "trash.purge: post-commit storage cleanup failed ws=%s: %r (non-fatal)",
                ws_str,
                s3_exc,
            )

    logger.info(
        "trash.purge: completed. total_purged=%d breakdown=%s cutoff=%s",
        total_purged,
        kind_purged,
        cutoff.isoformat(),
    )
    return {"purged": kind_purged, "total": total_purged}
