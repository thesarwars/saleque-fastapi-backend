"""Search-index service helpers (EPIC-13 Global Search, T3).

Module-level enqueue functions — NOT a class — mirroring
``app.modules.notification.service.enqueue_fanout``.

These helpers are called POST-COMMIT by API/handler code (T4 wiring).
The Celery task is imported lazily inside each function to avoid circular
imports at module load time.  No cross-module ORM models are imported here.
"""

from __future__ import annotations

import uuid


def enqueue_search_index(
    kind: str,
    record_id: uuid.UUID | str,
    workspace_id: uuid.UUID | str,
    op: str,
) -> None:
    """Enqueue a single-record search-index Celery task.

    Parameters
    ----------
    kind:
        One of ``'lead'``, ``'account'``, ``'deal'``, ``'task'``,
        ``'activity'``.
    record_id:
        The PK of the source record (UUID or str).
    workspace_id:
        The workspace the record belongs to (UUID or str).
    op:
        ``'upsert'`` to project and write, ``'delete'`` to remove the row.

    Called one line after ``await session.commit()`` in API handlers (T4).
    The Celery task is imported lazily to avoid import cycles.
    """
    from app.workers.tasks.search import index_record  # noqa: PLC0415

    index_record.delay(kind, str(record_id), str(workspace_id), op)


def enqueue_search_index_bulk(
    record_ids: list[uuid.UUID | str],
    kind: str,
    workspace_id: uuid.UUID | str,
    op: str,
) -> None:
    """Enqueue a bulk search-index Celery task for multiple record ids.

    Enqueues ONE ``index_records_bulk`` task that processes all ids inside a
    single session/transaction.  Intended for bulk-lead imports, account bulk
    operations, and similar batch writes.

    Parameters
    ----------
    record_ids:
        List of source-record PKs (UUID or str).
    kind:
        One of ``'lead'``, ``'account'``, ``'deal'``, ``'task'``,
        ``'activity'``.
    workspace_id:
        The workspace the records belong to (UUID or str).
    op:
        ``'upsert'`` or ``'delete'``.
    """
    if not record_ids:
        return

    from app.workers.tasks.search import index_records_bulk  # noqa: PLC0415

    index_records_bulk.delay(
        [str(rid) for rid in record_ids],
        kind,
        str(workspace_id),
        op,
    )
