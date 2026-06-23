"""Celery tasks for search-index maintenance (EPIC-13 Global Search, T3/T6).

Task inventory
--------------
search.index_record        — project + upsert/delete a single source record.
search.index_records_bulk  — same but loops over a list inside one transaction.
search.reconcile           — daily drift-correction + orphan-prune across all
                             workspaces (runs at 03:00 via beat schedule).

Architecture notes
------------------
- All tasks open ``async_session_factory()`` under RLS bypass, exactly
  mirroring ``app.workers.tasks.notifications``.
- ``op == "upsert"``:  call ``projection.project_record()``.  If it returns
  None (source soft-deleted / missing) → call ``repository.delete_record()``
  so the search row stays consistent.
- ``op == "delete"``:  call ``repository.delete_record()`` directly.
- ``reset_rls_context()`` is always called in the ``finally`` block.
- No cross-module ORM models are imported; projection uses raw SQL.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from app.db.rls import reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory as async_session_factory
from app.modules.search import projection, repository
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# index_record — single-record task
# ---------------------------------------------------------------------------


@celery_app.task(
    name="search.index_record",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def index_record(
    self,
    kind: str,
    record_id: str,
    workspace_id: str,
    op: str,
) -> dict:
    """Project and upsert / delete a single source record in search_index."""
    return asyncio.run(_index_record_async(kind, record_id, workspace_id, op, task=self))


async def _index_record_async(
    kind: str,
    record_id: str,
    workspace_id: str,
    op: str,
    *,
    task,
) -> dict:
    token = set_rls_bypass(True)
    try:
        async with async_session_factory() as session, session.begin():
            rid = uuid.UUID(record_id)

            if op == "delete":
                await repository.delete_record(session, rid)
                logger.info(
                    "search.index_record: deleted kind=%s record_id=%s",
                    kind,
                    record_id,
                )
                return {"op": "delete", "record_id": record_id}

            # op == "upsert"
            row = await projection.project_record(session, kind, rid)
            if row is None:
                # Source is soft-deleted or missing — remove the search row.
                await repository.delete_record(session, rid)
                logger.info(
                    "search.index_record: source gone → deleted kind=%s record_id=%s",
                    kind,
                    record_id,
                )
                return {"op": "delete_on_missing", "record_id": record_id}

            await repository.upsert(session, row)
            logger.info(
                "search.index_record: upserted kind=%s record_id=%s",
                kind,
                record_id,
            )
            return {"op": "upsert", "record_id": record_id}

    except Exception as exc:
        logger.exception(
            "search.index_record: error kind=%s record_id=%s op=%s: %s",
            kind,
            record_id,
            op,
            exc,
        )
        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)


# ---------------------------------------------------------------------------
# index_records_bulk — batch task
# ---------------------------------------------------------------------------


@celery_app.task(
    name="search.index_records_bulk",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def index_records_bulk(
    self,
    record_ids: list[str],
    kind: str,
    workspace_id: str,
    op: str,
) -> dict:
    """Project and upsert / delete multiple source records in one transaction."""
    return asyncio.run(
        _index_records_bulk_async(record_ids, kind, workspace_id, op, task=self)
    )


async def _index_records_bulk_async(
    record_ids: list[str],
    kind: str,
    workspace_id: str,
    op: str,
    *,
    task,
) -> dict:
    token = set_rls_bypass(True)
    upserted = 0
    deleted = 0
    try:
        async with async_session_factory() as session, session.begin():
            for raw_id in record_ids:
                rid = uuid.UUID(raw_id)

                if op == "delete":
                    await repository.delete_record(session, rid)
                    deleted += 1
                    continue

                # op == "upsert"
                row = await projection.project_record(session, kind, rid)
                if row is None:
                    await repository.delete_record(session, rid)
                    deleted += 1
                else:
                    await repository.upsert(session, row)
                    upserted += 1

        logger.info(
            "search.index_records_bulk: kind=%s upserted=%d deleted=%d",
            kind,
            upserted,
            deleted,
        )
        return {"upserted": upserted, "deleted": deleted}

    except Exception as exc:
        logger.exception(
            "search.index_records_bulk: error kind=%s op=%s: %s",
            kind,
            op,
            exc,
        )
        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)


# ---------------------------------------------------------------------------
# reconcile — daily drift-correction + orphan-prune (T6)
# ---------------------------------------------------------------------------

# Mapping of search record_kind → (source table, soft-delete column)
# All five indexable kinds use ``deleted_at`` as their soft-delete column.
_KIND_SOURCE: dict[str, tuple[str, str]] = {
    "lead": ("leads", "deleted_at"),
    "account": ("accounts", "deleted_at"),
    "deal": ("deals", "deleted_at"),
    "task": ("tasks", "deleted_at"),
    "activity": ("activities", "deleted_at"),
}


@celery_app.task(
    name="search.reconcile",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def reconcile(self) -> dict:
    """Daily reconcile: re-project drifted rows and prune orphan search_index rows.

    Step 1 — re-project drifted rows:
        For each kind, enumerate all live source-table record ids and call
        ``projection.project_record`` + ``repository.upsert`` so that any stale
        title/subtitle/body/owner/updated_at in search_index is corrected.

    Step 2 — prune orphans:
        Delete any search_index row whose record_id no longer exists (or is
        soft-deleted) in the source table for that kind.  Executed as a single
        set-based DELETE … NOT EXISTS per kind for efficiency.

    Runs under RLS bypass so it covers all workspaces without tenant filtering.
    """
    return asyncio.run(_reconcile_async(task=self))


async def _reconcile_async(*, task) -> dict:
    token = set_rls_bypass(True)
    upserted = 0
    pruned = 0
    try:
        async with async_session_factory() as session, session.begin():
            from sqlalchemy import text  # noqa: PLC0415  (avoids top-level import clash)

            # ----------------------------------------------------------------
            # Step 1: re-project every live source record into search_index
            # ----------------------------------------------------------------
            for kind, (table, _soft_col) in _KIND_SOURCE.items():
                live_ids_sql = text(
                    f"SELECT id FROM {table} WHERE deleted_at IS NULL"  # noqa: S608
                )
                result = await session.execute(live_ids_sql)
                ids = [row[0] for row in result.fetchall()]

                for raw_id in ids:
                    rid = uuid.UUID(str(raw_id))
                    row = await projection.project_record(session, kind, rid)
                    if row is not None:
                        await repository.upsert(session, row)
                        upserted += 1

            # ----------------------------------------------------------------
            # Step 2: prune orphan search_index rows (set-based per kind)
            # ----------------------------------------------------------------
            for kind, (table, soft_col) in _KIND_SOURCE.items():
                prune_sql = text(
                    f"""
                    DELETE FROM search_index si
                    WHERE si.record_kind = :kind
                      AND NOT EXISTS (
                          SELECT 1 FROM {table} src
                          WHERE src.id = si.record_id
                            AND src.{soft_col} IS NULL
                      )
                    """  # noqa: S608
                )
                del_result = await session.execute(prune_sql, {"kind": kind})
                pruned += del_result.rowcount

        logger.info(
            "search.reconcile: upserted=%d pruned=%d",
            upserted,
            pruned,
        )
        return {"upserted": upserted, "pruned": pruned}

    except Exception as exc:
        logger.exception("search.reconcile: error: %s", exc)
        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)
