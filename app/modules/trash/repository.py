"""Trash repository — read-only orchestrator that delegates to owning module services.

MODULE BOUNDARY RULES (enforced by importlinter):
- This file must NOT import any other module's models.py or repository.py.
- This file must NOT write raw SQL against other modules' tables.
- All data access goes through the owning module's service layer only.
- Reading attribute values off entity objects returned by a service is allowed;
  it does not constitute a model import.

T6 actual service signatures (offset-based):
    await <Service>(session).list_trash(
        workspace_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[<Entity>], int]          # (rows, total)

Each entity row exposes the following label fields:
    lead     → row.full_name
    account  → row.name
    deal     → row.name
    task     → row.name
    activity → row.subject (may be None → fall back to row.kind)

The repository maps these raw rows to TrashItem objects so the API layer
only sees clean schema types.
"""

from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.account.service import AccountService
from app.modules.activity.service import ActivityService
from app.modules.deal.service import DealService
from app.modules.lead.service import LeadService
from app.modules.task.service import TaskService
from app.modules.trash.schemas import TrashItem, TrashListOut

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

# Map each kind string to (service class, label-extractor callable).
# Label extractors receive the raw entity row and return a human-readable str.
_KIND_CONFIG: dict[str, tuple[type, object]] = {
    "lead": (LeadService, lambda row: getattr(row, "full_name", None) or str(row.id)),
    "account": (AccountService, lambda row: getattr(row, "name", None) or str(row.id)),
    "deal": (DealService, lambda row: getattr(row, "name", None) or str(row.id)),
    "task": (TaskService, lambda row: getattr(row, "name", None) or str(row.id)),
    "activity": (
        ActivityService,
        lambda row: getattr(row, "subject", None) or getattr(row, "kind", None) or str(row.id),
    ),
}

_ALL_KINDS: tuple[str, ...] = ("lead", "account", "deal", "task", "activity")


def _row_to_trash_item(kind: str, row: object, label_fn: object) -> TrashItem:
    """Convert a raw entity row into a TrashItem."""
    return TrashItem(
        kind=kind,  # type: ignore[arg-type]
        id=row.id,  # type: ignore[attr-defined]
        label=label_fn(row),  # type: ignore[operator]
        deleted_at=row.deleted_at,  # type: ignore[attr-defined]
        workspace_id=row.workspace_id,  # type: ignore[attr-defined]
    )


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


class TrashRepository:
    """Read-only orchestrator: delegates to owning module services.

    No SQL, no ORM model imports.  Each owning service receives the same
    AsyncSession so that row-level security policies apply uniformly.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_trash(
        self,
        workspace_id: uuid.UUID,
        *,
        kind: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> TrashListOut:
        """Return a paged list of soft-deleted records.

        Parameters
        ----------
        workspace_id:
            Scope all queries to this workspace (RLS also enforced at the
            session level).
        kind:
            When provided, restrict results to a single entity kind
            (lead / account / deal / task / activity).
            When None, all kinds are queried; offset/limit apply globally
            after merging and sorting by deleted_at descending.
        limit:
            Maximum number of items per page.
        offset:
            Number of items to skip (for pagination).
        """
        if kind is not None:
            return await self._list_single_kind(
                workspace_id, kind=kind, limit=limit, offset=offset
            )
        return await self._list_all_kinds(workspace_id, limit=limit, offset=offset)

    async def _list_single_kind(
        self,
        workspace_id: uuid.UUID,
        *,
        kind: str,
        limit: int,
        offset: int,
    ) -> TrashListOut:
        """Delegate to the owning service for a single kind."""
        config = _KIND_CONFIG.get(kind)
        if config is None:
            return TrashListOut(items=[], total=0, limit=limit, offset=offset)

        service_cls, label_fn = config
        svc = service_cls(self._session)
        rows, total = await svc.list_trash(workspace_id, limit=limit, offset=offset)
        items = [_row_to_trash_item(kind, row, label_fn) for row in rows]
        return TrashListOut(items=items, total=total, limit=limit, offset=offset)

    async def _list_all_kinds(
        self,
        workspace_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
    ) -> TrashListOut:
        """Query each kind independently, merge, sort, then apply offset+limit.

        Each kind is fetched with a large internal limit so we can perform
        global pagination across all entity types.  The merged total is the
        sum of per-kind totals.
        """
        # Fetch enough rows from each kind to support global pagination.
        # We over-fetch (offset + limit) per kind; after merge + sort we
        # apply the global offset and limit.
        per_kind_limit = offset + limit

        all_items: list[TrashItem] = []
        total = 0

        for kind_key in _ALL_KINDS:
            service_cls, label_fn = _KIND_CONFIG[kind_key]
            svc = service_cls(self._session)
            rows, kind_total = await svc.list_trash(
                workspace_id, limit=per_kind_limit, offset=0
            )
            for row in rows:
                all_items.append(_row_to_trash_item(kind_key, row, label_fn))
            total += kind_total

        # Sort merged items by (deleted_at DESC, id DESC) for a stable composite key.
        # Rows with identical deleted_at across kinds are ordered by id DESC so that
        # pages are consistent between requests (matches per-kind ORDER BY in repos).
        all_items.sort(key=lambda it: (it.deleted_at, it.id), reverse=True)

        # Apply global offset + limit.
        paged = all_items[offset : offset + limit]

        return TrashListOut(items=paged, total=total, limit=limit, offset=offset)
