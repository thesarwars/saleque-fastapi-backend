from __future__ import annotations

import logging
import re
import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.redis import get_redis
from app.core.security import AccessClaims
from app.db.rls import RlsContext, apply_session_rls
from app.modules.activity.schemas import (
    ActivityCreateIn,
    ActivityListOut,
    ActivityOut,
    ActivityUpdateIn,
    InboundEmailIn,
)
from app.modules.activity.service import ActivityService
from app.modules.auth.models import User
from app.modules.notification.service import enqueue_fanout
from app.modules.search.service import enqueue_search_index

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/activities", tags=["activities"])

# Regex to extract the workspace ID from a forwarding address like
# wsp-<uuid>@in.saleque.app  (T20 anti-spoofing).
_WSP_ADDR_RE = re.compile(r"^wsp-([0-9a-f-]{36})@", re.IGNORECASE)


@router.get(
    "",
    response_model=ActivityListOut,
    dependencies=[require("read:activity:workspace")],
)
async def list_activities(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    parent_kind: str = Query(...),
    parent_id: uuid.UUID = Query(...),
    # Single-kind views (Notes, Email) filter server-side so `total` counts the
    # same population the rows are drawn from.
    kind: Optional[str] = Query(default=None),
    cursor: Optional[str] = Query(default=None),
    # Numbered-page pagination: 0-based row offset. Mutually exclusive with cursor.
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
) -> ActivityListOut:
    svc = ActivityService(session)
    return await svc.list_for_record(
        workspace_id=uuid.UUID(claims.workspace_id),
        parent_kind=parent_kind,
        parent_id=parent_id,
        kind=kind,
        cursor=cursor,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/unmatched",
    response_model=ActivityListOut,
    dependencies=[require("read:activity:workspace")],
)
async def list_unmatched_activities(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    cursor: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> ActivityListOut:
    """Workspace-wide unmatched inbound-email queue for /inbox (STORY-038)."""
    svc = ActivityService(session)
    return await svc.list_unmatched(
        workspace_id=uuid.UUID(claims.workspace_id),
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "",
    response_model=ActivityOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:activity")],
)
async def create_activity(
    payload: ActivityCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ActivityOut:
    svc = ActivityService(session)
    activity, new_notif_ids = await svc.create_activity(
        payload,
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        actor_user_id=user.id,
    )
    await session.commit()
    # Enqueue fan-out AFTER commit so the worker sees the committed rows.
    enqueue_fanout(new_notif_ids)
    enqueue_search_index("activity", activity.id, uuid.UUID(claims.workspace_id), "upsert")
    # Resolve the actor (name/email) so the timeline shows a real name.
    return await svc.serialize_one(activity)


@router.patch(
    "/{activity_id}",
    response_model=ActivityOut,
    dependencies=[require("update:activity:own")],
)
async def edit_activity(
    activity_id: uuid.UUID,
    payload: ActivityUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ActivityOut:
    svc = ActivityService(session)
    activity = await svc.edit_note(
        activity_id, payload.body, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await session.commit()
    enqueue_search_index("activity", activity_id, uuid.UUID(claims.workspace_id), "upsert")
    return await svc.serialize_one(activity)


@router.delete(
    "/{activity_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:activity:own")],
)
async def delete_activity(
    activity_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = ActivityService(session)
    await svc.delete_activity(activity_id, workspace_id=uuid.UUID(claims.workspace_id))
    await session.commit()
    enqueue_search_index("activity", activity_id, uuid.UUID(claims.workspace_id), "delete")


@router.post("/inbound/email", status_code=status.HTTP_200_OK)
async def inbound_email(
    body: InboundEmailIn,
    session: Annotated[AsyncSession, Depends(get_db)],
    x_webhook_secret: Annotated[Optional[str], Header()] = None,
    x_workspace_id: Annotated[Optional[str], Header()] = None,
    x_organization_id: Annotated[Optional[str], Header()] = None,
) -> dict:
    """Inbound email webhook — CloudMailin / Postmark style JSON body (T14).

    Auth: X-Webhook-Secret header must match settings.webhook_secret.
    Tenant: X-Workspace-Id + X-Organization-Id headers set RLS context (T-RLS).

    Response codes:
      200 {"status": "ok", "id": "...", "parent_kind": "..."} — processed.
      200 {"status": "rejected", "reason": "..."} — rejected without retry
          (SPF/DKIM fail, rate-limit, sender disabled). We return 200 so that
          CloudMailin/Postmark do NOT retry — non-2xx triggers provider retries.
      401 — missing/invalid webhook secret.
      422 — missing required tenant headers.
    """
    settings = get_settings()

    # ------------------------------------------------------------------
    # Authentication: shared webhook secret
    # ------------------------------------------------------------------
    if x_webhook_secret != settings.webhook_secret:
        raise AppError("E_UNAUTHORIZED", "Invalid webhook secret", status_code=401)
    if not x_workspace_id or not x_organization_id:
        raise AppError(
            "E_VALIDATION",
            "X-Workspace-Id and X-Organization-Id headers required",
            status_code=422,
        )

    try:
        workspace_id = uuid.UUID(x_workspace_id)
        organization_id = uuid.UUID(x_organization_id)
    except ValueError as exc:
        raise AppError(
            "E_VALIDATION", "Invalid UUID in tenant headers", status_code=422
        ) from exc

    # ------------------------------------------------------------------
    # T20 (R-06) — anti-spoofing: validate `to` field workspace against header
    # If the recipient encodes a wsp-<id>@... address and it disagrees with
    # X-Workspace-Id, reject immediately.
    # ------------------------------------------------------------------
    to_field = body.to or ""
    m = _WSP_ADDR_RE.search(to_field)
    if m:
        to_ws_str = m.group(1)
        try:
            to_ws_id = uuid.UUID(to_ws_str)
        except ValueError:
            to_ws_id = None
        if to_ws_id and to_ws_id != workspace_id:
            logger.warning(
                "Inbound email anti-spoofing: to-field workspace mismatch",
                extra={
                    "header_workspace_id": str(workspace_id),
                    "to_workspace_id": str(to_ws_id),
                    "to": to_field,
                },
            )
            # Return 200 to prevent provider retries.
            return {"status": "rejected", "reason": "workspace_mismatch"}

    # ------------------------------------------------------------------
    # T-RLS — establish RLS tenant context BEFORE any DB operation.
    # The inbound webhook has no user (actor_user_id=None); we build
    # RlsContext directly and call apply_session_rls(session, ctx).
    # apply_session_rls emits empty string for user_id=None, which matches
    # how get_current_user handles it in app/core/dependencies.py.
    # ------------------------------------------------------------------
    rls_ctx = RlsContext(
        user_id=None,
        organization_id=organization_id,
        workspace_id=workspace_id,
        bypass=False,
    )
    await apply_session_rls(session, rls_ctx)

    svc = ActivityService(session)
    redis = get_redis()
    result = await svc.create_inbound_email(
        workspace_id=workspace_id,
        organization_id=organization_id,
        payload=body,
        redis=redis,
    )

    if result.get("status") == "ok":
        await session.commit()
        enqueue_search_index("activity", uuid.UUID(result["id"]), workspace_id, "upsert")

    return result
