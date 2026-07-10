"""Trash HTTP API — EPIC-16, STORY-061, T8.

Endpoints
---------
GET  /api/internal/trash
    List soft-deleted records across all entity kinds (or filtered by ?kind=).
    Permission: read:lead:workspace  (workspace-level read gate, same as GET /leads).

POST /api/internal/trash/{kind}/{id}/restore
    Restore a single soft-deleted record (parent-only; independently-deleted
    children remain in trash).
    Permission: restore:trash:workspace  (admin, manager, member; NOT viewer).

DELETE /api/internal/trash/{kind}/{id}
    Permanently hard-delete a soft-deleted record (admin/owner only).
    Permission: delete:trash:org  (org-admin, added in T7).

The module is model-free: all data access goes through the five owning
services (lead/account/deal/task/activity) via TrashRepository.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_db
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.account.service import AccountService
from app.modules.activity.service import ActivityService
from app.modules.deal.service import DealService
from app.modules.lead.service import LeadService
from app.modules.task.service import TaskService
from app.modules.trash.repository import TrashRepository
from app.modules.trash.schemas import EmptyTrashOut, HardDeleteOut, RestoreOut, TrashKind, TrashListOut

router = APIRouter(prefix="/trash", tags=["trash"])

# ---------------------------------------------------------------------------
# Kind → service dispatch
# ---------------------------------------------------------------------------

_VALID_KINDS: frozenset[str] = frozenset(
    {"lead", "account", "deal", "task", "activity"}
)


def _get_service_cls(kind: str) -> type:
    """Return the service class for *kind*, looked up at call-time.

    Performing the lookup at call-time (rather than building a module-level
    dict at import time) allows tests to patch the individual service names in
    this module's namespace and have those patches take effect when the handler
    runs.
    """
    mapping: dict[str, type] = {
        "lead": LeadService,
        "account": AccountService,
        "deal": DealService,
        "task": TaskService,
        "activity": ActivityService,
    }
    return mapping[kind]


def _require_valid_kind(kind: str) -> None:
    """Raise E_BAD_REQUEST for unknown entity kinds."""
    if kind not in _VALID_KINDS:
        raise AppError(
            "E_BAD_REQUEST",
            f"Unknown trash kind {kind!r}. Must be one of: "
            + ", ".join(sorted(_VALID_KINDS)),
            status_code=400,
        )


# ---------------------------------------------------------------------------
# GET /trash — paged list of trashed items
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=TrashListOut,
    dependencies=[require("read:lead:workspace")],
)
async def list_trash(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    kind: Optional[TrashKind] = Query(default=None, description="Filter by entity kind"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> TrashListOut:
    """Return a paged list of soft-deleted records for the caller's workspace.

    When ``kind`` is omitted all entity kinds are merged and sorted by
    ``deleted_at`` descending.  Use ``limit`` and ``offset`` for pagination.
    """
    workspace_id = uuid.UUID(claims.workspace_id)
    repo = TrashRepository(session)
    return await repo.list_trash(workspace_id, kind=kind, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# POST /trash/{kind}/{id}/restore — restore a trashed record
# ---------------------------------------------------------------------------


@router.post(
    "/{kind}/{item_id}/restore",
    response_model=RestoreOut,
    dependencies=[require("restore:trash:workspace")],
)
async def restore_trash_item(
    kind: str,
    item_id: uuid.UUID,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> RestoreOut:
    """Restore a single soft-deleted record.

    Only the parent record's deleted_at is cleared (parent-only restore).
    Children that were independently deleted before the parent are intentionally
    left in the trash so that user-initiated deletes are not silently reversed.
    Returns ``{"restored": true}`` on success.  Raises 404 if the record
    does not exist in the trash for this workspace.
    """
    _require_valid_kind(kind)

    workspace_id = uuid.UUID(claims.workspace_id)
    organization_id = uuid.UUID(claims.org_id)
    actor_user_id = uuid.UUID(claims.sub)

    service_cls = _get_service_cls(kind)
    svc = service_cls(session)

    # Each service's restore() accepts (<entity>_id, workspace_id, organization_id, actor_user_id).
    # The first positional argument name differs per service but all accept it positionally.
    await svc.restore(
        item_id,
        workspace_id=workspace_id,
        organization_id=organization_id,
        actor_user_id=actor_user_id,
    )

    return RestoreOut(restored=True)


# ---------------------------------------------------------------------------
# DELETE /trash/{kind}/{id} — permanent hard-delete (admin/owner only)
# ---------------------------------------------------------------------------


@router.delete(
    "/{kind}/{item_id}",
    response_model=HardDeleteOut,
    dependencies=[require("delete:trash:org")],
)
async def hard_delete_trash_item(
    kind: str,
    item_id: uuid.UUID,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> HardDeleteOut:
    """Permanently delete a soft-deleted record (irreversible).

    Requires the ``delete:trash:org`` permission (org admin or owner only).
    The owning service writes an audit row and cascade-deletes child records
    (e.g. purging a lead also purges its activities) before removing the
    parent row.  Returns ``{"deleted": true}`` on success.
    """
    _require_valid_kind(kind)

    workspace_id = uuid.UUID(claims.workspace_id)
    organization_id = uuid.UUID(claims.org_id)
    actor_user_id = uuid.UUID(claims.sub)

    service_cls = _get_service_cls(kind)
    svc = service_cls(session)

    await svc.purge(
        item_id,
        workspace_id=workspace_id,
        organization_id=organization_id,
        actor_user_id=actor_user_id,
    )
    await session.commit()

    return HardDeleteOut(deleted=True)


# ---------------------------------------------------------------------------
# DELETE /trash — bulk empty (admin/owner only)
# ---------------------------------------------------------------------------


@router.delete(
    "",
    response_model=EmptyTrashOut,
    dependencies=[require("delete:trash:org")],
)
async def empty_trash(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    kind: Optional[TrashKind] = Query(default=None, description="Limit empty to one entity kind"),
) -> EmptyTrashOut:
    """Permanently delete every trashed record in the workspace (or one kind).

    Iterates all soft-deleted records in batches and calls each owning
    service's hard_delete() so that audit rows are written and children
    are cascade-deleted.  Requires the ``delete:trash:org`` permission
    (org admin or owner only).
    """
    workspace_id = uuid.UUID(claims.workspace_id)
    organization_id = uuid.UUID(claims.org_id)
    actor_user_id = uuid.UUID(claims.sub)
    repo = TrashRepository(session)
    deleted = 0
    batch = 100

    while True:
        result = await repo.list_trash(workspace_id, kind=kind, limit=batch, offset=0)
        if not result.items:
            break
        for item in result.items:
            service_cls = _get_service_cls(item.kind)
            svc = service_cls(session)
            await svc.purge(
                item.id,
                workspace_id=workspace_id,
                organization_id=organization_id,
                actor_user_id=actor_user_id,
            )
            deleted += 1
        await session.commit()

    return EmptyTrashOut(deleted=deleted)
