from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.activity.schemas import (
    ActivityCreateIn,
    ActivityListOut,
    ActivityOut,
    ActivityUpdateIn,
)
from app.modules.activity.service import ActivityService
from app.modules.auth.models import User

router = APIRouter(prefix="/activities", tags=["activities"])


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
    cursor: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> ActivityListOut:
    svc = ActivityService(session)
    return await svc.list_for_record(
        workspace_id=uuid.UUID(claims.workspace_id),
        parent_kind=parent_kind,
        parent_id=parent_id,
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
    activity = await svc.create_activity(
        payload,
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        actor_user_id=user.id,
    )
    await session.commit()
    return ActivityOut.model_validate(activity)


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
    return ActivityOut.model_validate(activity)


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


@router.post("/inbound/email", status_code=status.HTTP_200_OK)
async def inbound_email(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db)],
    x_webhook_secret: Annotated[Optional[str], Header()] = None,
    x_workspace_id: Annotated[Optional[str], Header()] = None,
    x_organization_id: Annotated[Optional[str], Header()] = None,
) -> dict:
    settings = get_settings()
    if x_webhook_secret != settings.webhook_secret:
        raise AppError("E_UNAUTHORIZED", "Invalid webhook secret", status_code=401)
    if not x_workspace_id or not x_organization_id:
        raise AppError("E_VALIDATION", "X-Workspace-Id and X-Organization-Id headers required", status_code=422)
    raw = await request.body()
    svc = ActivityService(session)
    activity = await svc.create_inbound_email(
        workspace_id=uuid.UUID(x_workspace_id),
        organization_id=uuid.UUID(x_organization_id),
        raw_bytes=raw,
    )
    await session.commit()
    return {"id": str(activity.id), "parent_kind": activity.parent_kind}
