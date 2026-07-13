from __future__ import annotations

import datetime
import logging
import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.custom_field.service import CustomFieldService
from app.modules.deal.events import (
    DEAL_CREATED,
    DEAL_DELETED,
    DEAL_LOST,
    DEAL_STAGE_CHANGED,
    DEAL_UPDATED,
    DEAL_WON,
)
from app.modules.deal.schemas import (
    BoardOut,
    DealCreateIn,
    DealListOut,
    DealOut,
    DealUpdateIn,
    LoseIn,
    WinIn,
)
from app.modules.deal.service import DealService
from app.modules.notification.service import enqueue_fanout
from app.modules.search.service import enqueue_search_index

logger = logging.getLogger(__name__)


def _enqueue_integration_event(
    workspace_id: uuid.UUID,
    organization_id: uuid.UUID,
    event_kind: str,
    deal: DealOut,
) -> None:
    """Fire-and-forget: enqueue an integration dispatch event post-commit.

    Uses `.delay(...)` so the Celery task runs asynchronously and the web
    request is never blocked on Slack delivery.  Any enqueue failure is
    swallowed — integration delivery must never fail a deal mutation.
    """
    try:
        from app.workers.tasks.integrations import dispatch_event

        dispatch_event.delay(
            str(workspace_id),
            str(organization_id),
            event_kind,
            {
                "deal_id": str(deal.id),
                "deal_name": deal.name,
                "amount_cents": deal.amount_cents,
                "currency": deal.currency,
                "owner_user_id": str(deal.owner_user_id),
                "stage_id": str(deal.stage_id),
            },
        )
    except Exception:
        logger.debug(
            "integration: failed to enqueue dispatch_event for deal=%s event=%s",
            getattr(deal, "id", None),
            event_kind,
            exc_info=True,
        )

router = APIRouter(prefix="/deals", tags=["deals"])


async def _publish_deal_update(
    workspace_id: uuid.UUID,
    deal_id: uuid.UUID | str,
    action: str,
    *,
    stage_id: uuid.UUID | None = None,
) -> None:
    """Best-effort realtime fan-out so other tabs/users see the change live.

    Publishes a ``record_update`` event onto the per-workspace channel
    (EPIC-26 / STORY-069) — e.g. so a deal another user drags on the Kanban
    updates in your tab.  Never raises: a realtime hiccup must not fail a
    mutation that already committed.  Runs in the web process, so it uses the
    web-bound ``get_redis()`` singleton (the default).
    """
    from app.modules.realtime import pubsub

    try:
        await pubsub.publish(
            pubsub.workspace_channel(workspace_id),
            {
                "type": "record_update",
                "entity": "deal",
                "id": str(deal_id),
                "action": action,
                "stage_id": str(stage_id) if stage_id else None,
            },
        )
    except Exception:
        logger.debug(
            "realtime: failed to publish deal record_update for %s", deal_id,
            exc_info=True,
        )


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    deal_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type="deal",
        resource_id=str(deal_id),
        metadata=metadata,
    )


def _parse_if_match(if_match: str | None) -> datetime.datetime | None:
    """Parse If-Match header value (ISO datetime string) to datetime."""
    if if_match is None:
        return None
    try:
        return datetime.datetime.fromisoformat(if_match)
    except (ValueError, TypeError) as exc:
        raise AppError(
            "E_INVALID_IF_MATCH",
            "If-Match header must be a valid ISO 8601 datetime string",
            status_code=400,
        ) from exc


def _is_manager(claims: AccessClaims) -> bool:
    return has_permission(claims.roles, "update:deal:workspace")


@router.get(
    "",
    response_model=DealListOut,
    dependencies=[require("read:deal:workspace")],
)
async def list_deals(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    stage_id: Optional[uuid.UUID] = Query(default=None),
    pipeline_id: Optional[uuid.UUID] = Query(default=None),
    owner_user_id: Optional[uuid.UUID] = Query(default=None),
    priority: Optional[str] = Query(default=None),
    source: Optional[str] = Query(default=None),
    tag_id: Optional[uuid.UUID] = Query(default=None),
    close_date_from: Optional[datetime.date] = Query(default=None),
    close_date_to: Optional[datetime.date] = Query(default=None),
    # Analytics "Deals Closed" drill-down: deals won (closed_at) within a range.
    won_from: Optional[datetime.datetime] = Query(default=None),
    won_to: Optional[datetime.datetime] = Query(default=None),
    q: Optional[str] = Query(default=None),
    cursor: Optional[str] = Query(default=None),
    # Numbered-page pagination: 0-based row offset. Mutually exclusive with cursor.
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> DealListOut:
    workspace_id = uuid.UUID(claims.workspace_id)

    # Resolve the workspace's win stages once, only when the won filter is used,
    # so the list reproduces the analytics won_count (win stage + closed_at range).
    won_stage_ids: frozenset[uuid.UUID] | None = None
    if won_from is not None or won_to is not None:
        from app.modules.pipeline.service import PipelineService

        won_stage_ids = frozenset(await PipelineService(session).win_stage_ids(workspace_id))

    svc = DealService(session)
    return await svc.list(
        workspace_id=workspace_id,
        stage_id=stage_id,
        pipeline_id=pipeline_id,
        owner_user_id=owner_user_id,
        priority=priority,
        source=source,
        tag_id=tag_id,
        close_date_from=close_date_from,
        close_date_to=close_date_to,
        won_stage_ids=won_stage_ids,
        won_from=won_from,
        won_to=won_to,
        q=q,
        cursor=cursor,
        offset=offset,
        limit=limit,
    )


@router.post(
    "",
    response_model=DealOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:deal")],
)
async def create_deal(
    payload: DealCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> DealOut:
    svc = DealService(session)
    deal = await svc.create(
        payload,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        owner_user_id=user.id,
    )
    await CustomFieldService(session).apply_for_create(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind="deal",
        record_id=deal.id,
        supplied=payload.custom_fields,
    )
    await _audit(session, claims, user, DEAL_CREATED, deal.id, {"name": deal.name})
    await session.commit()
    enqueue_search_index("deal", deal.id, uuid.UUID(claims.workspace_id), "upsert")
    return DealOut.model_validate(deal)


@router.get(
    "/board",
    response_model=BoardOut,
    dependencies=[require("read:deal:workspace")],
)
async def get_board(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    pipeline_id: Optional[uuid.UUID] = Query(default=None),
) -> BoardOut:
    svc = DealService(session)
    return await svc.board(
        workspace_id=uuid.UUID(claims.workspace_id),
        pipeline_id=pipeline_id,
    )


@router.get(
    "/{deal_id}",
    response_model=DealOut,
    dependencies=[require("read:deal:workspace")],
)
async def get_deal(
    deal_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> DealOut:
    svc = DealService(session)
    deal = await svc.get(deal_id, workspace_id=uuid.UUID(claims.workspace_id))
    return DealOut.model_validate(deal)


@router.patch(
    "/{deal_id}",
    response_model=DealOut,
    responses={
        200: {"description": "Deal updated"},
        409: {
            "description": "Conflict — deal was updated by another request. "
            "Fetch the current version and retry with its updated_at as If-Match.",
        },
    },
    dependencies=[require("update:deal:own")],
)
async def update_deal(
    deal_id: uuid.UUID,
    payload: DealUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    if_match: Annotated[Optional[str], Header(alias="If-Match")] = None,
) -> DealOut:
    ws = uuid.UUID(claims.workspace_id)
    svc = DealService(session)
    parsed_if_match = _parse_if_match(if_match)

    old_updates = payload.model_dump(exclude_unset=True)
    stage_changed = "stage_id" in old_updates

    deal, new_notif_ids = await svc.update(
        deal_id,
        payload,
        workspace_id=ws,
        if_match=parsed_if_match,
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )

    action = DEAL_STAGE_CHANGED if stage_changed else DEAL_UPDATED
    await _audit(
        session, claims, user, action, deal_id,
        {"fields": sorted(old_updates.keys())},
    )
    await session.refresh(deal)
    await session.commit()
    # Enqueue fan-out AFTER commit so the worker sees the committed rows —
    # same seam as the integration/realtime post-commit calls below.
    enqueue_fanout(new_notif_ids)
    enqueue_search_index("deal", deal_id, ws, "upsert")
    await _publish_deal_update(ws, deal_id, action, stage_id=deal.stage_id)
    deal_out = DealOut.model_validate(deal)
    if stage_changed:
        _enqueue_integration_event(ws, uuid.UUID(claims.org_id), DEAL_STAGE_CHANGED, deal_out)
    return deal_out


@router.delete(
    "/{deal_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:deal:own")],
)
async def delete_deal(
    deal_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = DealService(session)
    await svc.delete(
        deal_id,
        workspace_id=uuid.UUID(claims.workspace_id),
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )
    await _audit(session, claims, user, DEAL_DELETED, deal_id)
    await session.commit()
    enqueue_search_index("deal", deal_id, uuid.UUID(claims.workspace_id), "delete")


@router.post(
    "/{deal_id}/win",
    response_model=DealOut,
    responses={
        200: {"description": "Deal marked as won"},
        409: {
            "description": "Conflict — deal was updated by another request.",
        },
    },
    dependencies=[require("update:deal:own")],
)
async def win_deal(
    deal_id: uuid.UUID,
    payload: WinIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    if_match: Annotated[Optional[str], Header(alias="If-Match")] = None,
) -> DealOut:
    ws = uuid.UUID(claims.workspace_id)
    svc = DealService(session)
    parsed_if_match = _parse_if_match(if_match)

    deal = await svc.win(
        deal_id,
        payload,
        workspace_id=ws,
        if_match=parsed_if_match,
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )
    await _audit(
        session, claims, user, DEAL_WON, deal_id,
        {"close_reason": payload.close_reason},
    )
    # MEDIUM-4: win always transitions to a terminal stage — audit the stage change too
    await _audit(
        session, claims, user, DEAL_STAGE_CHANGED, deal_id,
        {"fields": ["stage_id", "closed_at"]},
    )
    await session.commit()
    enqueue_search_index("deal", deal_id, ws, "upsert")
    await _publish_deal_update(ws, deal_id, DEAL_WON, stage_id=deal.stage_id)
    deal_out = DealOut.model_validate(deal)
    _enqueue_integration_event(ws, uuid.UUID(claims.org_id), DEAL_WON, deal_out)
    return deal_out


@router.post(
    "/{deal_id}/lose",
    response_model=DealOut,
    responses={
        200: {"description": "Deal marked as lost"},
        409: {
            "description": "Conflict — deal was updated by another request.",
        },
    },
    dependencies=[require("update:deal:own")],
)
async def lose_deal(
    deal_id: uuid.UUID,
    payload: LoseIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    if_match: Annotated[Optional[str], Header(alias="If-Match")] = None,
) -> DealOut:
    ws = uuid.UUID(claims.workspace_id)
    svc = DealService(session)
    parsed_if_match = _parse_if_match(if_match)

    deal = await svc.lose(
        deal_id,
        payload,
        workspace_id=ws,
        if_match=parsed_if_match,
        is_manager=_is_manager(claims),
        caller_user_id=user.id,
    )
    await _audit(
        session, claims, user, DEAL_LOST, deal_id,
        {"close_reason": payload.close_reason},
    )
    # MEDIUM-4: lose always transitions to a terminal stage — audit the stage change too
    await _audit(
        session, claims, user, DEAL_STAGE_CHANGED, deal_id,
        {"fields": ["stage_id", "closed_at"]},
    )
    await session.commit()
    enqueue_search_index("deal", deal_id, ws, "upsert")
    await _publish_deal_update(ws, deal_id, DEAL_LOST, stage_id=deal.stage_id)
    deal_out = DealOut.model_validate(deal)
    _enqueue_integration_event(ws, uuid.UUID(claims.org_id), DEAL_LOST, deal_out)
    return deal_out
