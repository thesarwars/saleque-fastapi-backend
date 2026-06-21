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

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.notification.schemas import (
    NotificationFeedOut,
    NotificationOut,
    UnreadCountOut,
)
from app.modules.notification.service import NotificationService

router = APIRouter(prefix="/notifications", tags=["notifications"])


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
