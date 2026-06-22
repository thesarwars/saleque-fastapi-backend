"""Search-index projection helpers (EPIC-13 Global Search, T2).

For each indexable record kind this module issues a raw SQL SELECT against the
source table and returns a dict that ``repository.upsert`` can accept directly.

IMPORTANT — cross-module import prohibition
--------------------------------------------
This module MUST NOT import ORM models from any other module
(``app.modules.lead``, ``app.modules.account``, etc.).  importlinter enforces
this in CI.  All source-table reads use raw ``text()`` statements so that only
the SQLAlchemy Core / asyncpg driver is involved — no ORM dependency on the
source modules.

Returned dict contract
-----------------------
Keys must match exactly what ``repository.upsert`` writes:

    id, workspace_id, record_kind, record_id, title,
    subtitle, body, owner_id, tags, updated_at

``tsv`` is a generated column; it must never appear in the returned dict.

Caller contract
---------------
``project_record`` returns ``None`` when the source row does not exist or is
soft-deleted; the caller should then call ``repository.delete_record``.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ---------------------------------------------------------------------------
# Public dispatcher
# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Any] = {}


def _handler(kind: str):  # noqa: ANN202
    """Register a per-kind projection coroutine."""

    def decorator(fn):  # noqa: ANN001, ANN202
        _HANDLERS[kind] = fn
        return fn

    return decorator


async def project_record(
    session: AsyncSession,
    kind: str,
    record_id: uuid.UUID,
) -> dict | None:
    """Project a single source record into a search_index-compatible dict.

    Parameters
    ----------
    session:
        An ``AsyncSession`` running under RLS bypass (the caller must have
        already set ``app.rls_bypass = 'true'`` for the current transaction).
    kind:
        One of ``'lead'``, ``'account'``, ``'deal'``, ``'task'``,
        ``'activity'``.
    record_id:
        The PK of the source row.

    Returns
    -------
    dict | None
        A dict ready for ``repository.upsert`` or ``None`` if the source row
        is absent or soft-deleted (caller should delete the search row).
    """
    fn = _HANDLERS.get(kind)
    if fn is None:
        raise ValueError(f"Unknown search record kind: {kind!r}")
    return await fn(session, record_id)


# ---------------------------------------------------------------------------
# Per-kind helpers
# ---------------------------------------------------------------------------


@_handler("lead")
async def _project_lead(
    session: AsyncSession,
    record_id: uuid.UUID,
) -> dict | None:
    """Project a ``leads`` row.

    Column mapping
    --------------
    title     <- full_name          (NOT NULL on source)
    subtitle  <- coalesce(company_name, email)  (both nullable)
    body      <- notes              (nullable)
    owner_id  <- owner_user_id
    """
    sql = text(
        """
        SELECT
            id,
            workspace_id,
            full_name                               AS title,
            coalesce(company_name, email)           AS subtitle,
            notes                                   AS body,
            owner_user_id                           AS owner_id,
            updated_at
        FROM leads
        WHERE id = :record_id
          AND deleted_at IS NULL
        """
    )
    result = await session.execute(sql, {"record_id": str(record_id)})
    row = result.fetchone()
    if row is None:
        return None

    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "record_kind": "lead",
        "record_id": row.id,
        "title": row.title,
        "subtitle": row.subtitle,
        "body": row.body,
        "owner_id": row.owner_id,
        "tags": [],
        "updated_at": row.updated_at,
    }


@_handler("account")
async def _project_account(
    session: AsyncSession,
    record_id: uuid.UUID,
) -> dict | None:
    """Project an ``accounts`` row.

    Column mapping
    --------------
    title     <- name
    subtitle  <- coalesce(industry, website)   (both nullable)
    body      <- address                       (nullable)
    owner_id  <- owner_user_id
    """
    sql = text(
        """
        SELECT
            id,
            workspace_id,
            name                                    AS title,
            coalesce(industry, website)             AS subtitle,
            address                                 AS body,
            owner_user_id                           AS owner_id,
            updated_at
        FROM accounts
        WHERE id = :record_id
          AND deleted_at IS NULL
        """
    )
    result = await session.execute(sql, {"record_id": str(record_id)})
    row = result.fetchone()
    if row is None:
        return None

    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "record_kind": "account",
        "record_id": row.id,
        "title": row.title,
        "subtitle": row.subtitle,
        "body": row.body,
        "owner_id": row.owner_id,
        "tags": [],
        "updated_at": row.updated_at,
    }


@_handler("deal")
async def _project_deal(
    session: AsyncSession,
    record_id: uuid.UUID,
) -> dict | None:
    """Project a ``deals`` row.

    Column mapping
    --------------
    title     <- name
    subtitle  <- contact_name       (nullable)
    body      <- close_reason       (nullable)
    owner_id  <- owner_user_id
    """
    sql = text(
        """
        SELECT
            id,
            workspace_id,
            name                                    AS title,
            contact_name                            AS subtitle,
            close_reason                            AS body,
            owner_user_id                           AS owner_id,
            updated_at
        FROM deals
        WHERE id = :record_id
          AND deleted_at IS NULL
        """
    )
    result = await session.execute(sql, {"record_id": str(record_id)})
    row = result.fetchone()
    if row is None:
        return None

    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "record_kind": "deal",
        "record_id": row.id,
        "title": row.title,
        "subtitle": row.subtitle,
        "body": row.body,
        "owner_id": row.owner_id,
        "tags": [],
        "updated_at": row.updated_at,
    }


@_handler("task")
async def _project_task(
    session: AsyncSession,
    record_id: uuid.UUID,
) -> dict | None:
    """Project a ``tasks`` row.

    Column mapping
    --------------
    title     <- name
    subtitle  <- priority           (NOT NULL on source — always set)
    body      <- description        (nullable, TipTap HTML/JSON)
    owner_id  <- owner_user_id
    """
    sql = text(
        """
        SELECT
            id,
            workspace_id,
            name                                    AS title,
            priority                                AS subtitle,
            description                             AS body,
            owner_user_id                           AS owner_id,
            updated_at
        FROM tasks
        WHERE id = :record_id
          AND deleted_at IS NULL
        """
    )
    result = await session.execute(sql, {"record_id": str(record_id)})
    row = result.fetchone()
    if row is None:
        return None

    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "record_kind": "task",
        "record_id": row.id,
        "title": row.title,
        "subtitle": row.subtitle,
        "body": row.body,
        "owner_id": row.owner_id,
        "tags": [],
        "updated_at": row.updated_at,
    }


@_handler("activity")
async def _project_activity(
    session: AsyncSession,
    record_id: uuid.UUID,
) -> dict | None:
    """Project an ``activities`` row.

    D4 fallback — title must never be NULL.  Resolution order:
        1. subject (nullable — email subjects, meeting titles)
        2. left(body, 120) (nullable — note/email body)
        3. initcap(kind) (NOT NULL — always present as final fallback)

    Column mapping
    --------------
    title     <- coalesce(subject, left(body, 120), initcap(kind))
    subtitle  <- kind
    body      <- body               (nullable)
    owner_id  <- actor_user_id      (nullable for system/inbound activities)
    """
    sql = text(
        """
        SELECT
            id,
            workspace_id,
            coalesce(
                subject,
                left(body, 120),
                initcap(kind)
            )                                       AS title,
            kind                                    AS subtitle,
            body                                    AS body,
            actor_user_id                           AS owner_id,
            updated_at
        FROM activities
        WHERE id = :record_id
          AND deleted_at IS NULL
        """
    )
    result = await session.execute(sql, {"record_id": str(record_id)})
    row = result.fetchone()
    if row is None:
        return None

    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "record_kind": "activity",
        "record_id": row.id,
        "title": row.title,
        "subtitle": row.subtitle,
        "body": row.body,
        "owner_id": row.owner_id,
        "tags": [],
        "updated_at": row.updated_at,
    }
