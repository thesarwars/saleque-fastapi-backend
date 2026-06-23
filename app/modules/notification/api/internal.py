"""Internal API for the notification module.

Endpoints:
  GET  /notifications/unread-count  -> UnreadCountOut
  GET  /notifications/recent        -> NotificationFeedOut
  POST /notifications/{id}/read     -> NotificationOut

RLS makes rows recipient-scoped automatically via current_setting('app.user_id').
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_access_claims,
    get_client_ip,
    get_current_user,
    get_db,
)
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.auth.service import AuthService
from app.modules.notification.schemas import (
    MarkAllReadOut,
    NotificationFeedOut,
    NotificationOut,
    NotificationPageOut,
    PreferenceMatrixOut,
    PreferenceOut,
    PreferenceUpdateIn,
    UnreadCountOut,
)
from app.modules.notification.service import (
    NotificationPreferenceService,
    NotificationService,
)

router = APIRouter(prefix="/notifications", tags=["notifications"])
preferences_router = APIRouter(
    prefix="/notification-preferences", tags=["notification-preferences"]
)


@router.get(
    "/unread-count",
    response_model=UnreadCountOut,
)
async def get_unread_count(
    user: Annotated[User, Depends(get_current_user)],
    _claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> UnreadCountOut:
    svc = NotificationService(session)
    return await svc.unread_count(user.id)


@router.get(
    "/recent",
    response_model=NotificationFeedOut,
)
async def get_recent(
    user: Annotated[User, Depends(get_current_user)],
    _claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=10, ge=1, le=50),
) -> NotificationFeedOut:
    svc = NotificationService(session)
    return await svc.recent_feed(user.id, limit=limit)


@router.get(
    "",
    response_model=NotificationPageOut,
)
async def get_feed(
    user: Annotated[User, Depends(get_current_user)],
    _claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    filter: str = Query(default="all", pattern="^(all|assignments|mentions|system)$"),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> NotificationPageOut:
    svc = NotificationService(session)
    return await svc.feed(user.id, filter_value=filter, cursor=cursor, limit=limit)


@router.post(
    "/read-all",
    response_model=MarkAllReadOut,
)
async def mark_all_read(
    user: Annotated[User, Depends(get_current_user)],
    _claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MarkAllReadOut:
    svc = NotificationService(session)
    result = await svc.mark_all_read(user.id)
    await session.commit()
    return result


@router.post(
    "/{notification_id}/read",
    response_model=NotificationOut,
)
async def mark_read(
    notification_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    _claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> NotificationOut:
    svc = NotificationService(session)
    result = await svc.mark_read(notification_id, user.id)
    await session.commit()
    return result


# ── Preference matrix (STORY-045) ─────────────────────────────────────────────


@preferences_router.get("", response_model=PreferenceMatrixOut)
async def get_preferences(
    user: Annotated[User, Depends(get_current_user)],
    _claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PreferenceMatrixOut:
    sms_opt_in = await AuthService(session).get_sms_opt_in(user.id)
    svc = NotificationPreferenceService(session)
    return await svc.get_matrix(user.id, sms_opt_in=sms_opt_in)


@preferences_router.patch("/{event_kind}", response_model=PreferenceOut)
async def update_preference(
    event_kind: str,
    body: PreferenceUpdateIn,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PreferenceOut:
    sms_opt_in = await AuthService(session).get_sms_opt_in(user.id)
    svc = NotificationPreferenceService(session)
    result = await svc.update(
        user.id,
        event_kind,
        body,
        sms_opt_in=sms_opt_in,
        organization_id=uuid.UUID(claims.org_id) if claims.org_id else None,
        ip_address=get_client_ip(request),
    )
    await session.commit()
    return result
