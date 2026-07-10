"""Internal API for the realtime module (EPIC-26 / STORY-069).

Endpoints
---------
* ``POST /realtime/ticket``  → :class:`RealtimeTicketOut` — a single-use, 30 s
  ticket the browser uses to authenticate the WebSocket handshake.
* ``WS   /ws?ticket=...``    → live ``notification`` + ``record_update`` stream.

The WS handshake cannot carry an ``Authorization`` header, so authentication is
delegated to the single-use ticket (see :mod:`app.modules.realtime.ticket`).
"""

from __future__ import annotations

import datetime
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import (
    get_access_claims,
    get_current_user,
    get_db,
    get_user_agent,
)
from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.realtime import presence, ticket
from app.modules.realtime.manager import Connection, manager
from app.modules.realtime.repository import WebPushSubscriptionRepository
from app.modules.realtime.schemas import (
    PushSubscribeIn,
    PushSubscriptionOut,
    PushUnsubscribeIn,
    RealtimeTicketOut,
    VapidPublicKeyOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["realtime"])

# Application-level WS close code (4000–4999 range) meaning "unauthorized".
_WS_UNAUTHORIZED = 4401


@router.post("/realtime/ticket", response_model=RealtimeTicketOut)
async def create_ticket(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
) -> RealtimeTicketOut:
    """Mint a single-use ticket bound to the caller's user + workspace."""
    token = await ticket.issue_ticket(
        get_redis(),
        user_id=user.id,
        org_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
    )
    return RealtimeTicketOut(ticket=token)


# ---------------------------------------------------------------------------
# Web Push (VAPID) — EPIC-26 / STORY-070
# ---------------------------------------------------------------------------


@router.get("/push/vapid-public-key", response_model=VapidPublicKeyOut)
async def get_vapid_public_key(
    _user: Annotated[User, Depends(get_current_user)],
) -> VapidPublicKeyOut:
    """Return the server VAPID public key the browser uses to subscribe."""
    settings = get_settings()
    if not settings.push_enabled:
        raise AppError(
            "E_PUSH_UNAVAILABLE",
            "Push notifications are not available.",
            status_code=422,
        )
    return VapidPublicKeyOut(public_key=settings.vapid_public_key)


@router.post(
    "/push/subscribe",
    response_model=PushSubscriptionOut,
    status_code=status.HTTP_201_CREATED,
)
async def subscribe_push(
    payload: PushSubscribeIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    user_agent: Annotated[str | None, Depends(get_user_agent)],
) -> PushSubscriptionOut:
    """Register (or refresh) a browser Web Push subscription for the caller."""
    if not get_settings().push_enabled:
        raise AppError(
            "E_PUSH_UNAVAILABLE",
            "Push notifications are not available.",
            status_code=422,
        )
    repo = WebPushSubscriptionRepository(session)
    sub = await repo.upsert_subscription(
        user_id=user.id,
        endpoint=payload.endpoint,
        p256dh=payload.p256dh,
        auth=payload.auth,
        user_agent=payload.user_agent or user_agent,
    )
    await session.commit()
    return PushSubscriptionOut.model_validate(sub)


@router.delete("/push/subscribe", status_code=status.HTTP_204_NO_CONTENT)
async def unsubscribe_push(
    payload: PushUnsubscribeIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Remove the caller's Web Push subscription for the given endpoint."""
    repo = WebPushSubscriptionRepository(session)
    sub = await repo.get_by_endpoint(payload.endpoint)
    if sub is not None and sub.user_id == user.id:
        await repo.delete_by_id(sub.id, user.id)
        await session.commit()


@router.websocket("/ws")
async def realtime_ws(
    websocket: WebSocket,
    ticket_token: Annotated[str | None, Query(alias="ticket")] = None,
) -> None:
    """Authenticate via single-use ticket, then stream realtime events.

    On success the connection subscribes (via the ConnectionManager refcount) to
    the user's notification channel and the per-workspace record-update channel.
    """
    redis = get_redis()
    payload = await ticket.redeem_ticket(redis, ticket_token or "")
    if payload is None:
        await websocket.close(code=_WS_UNAUTHORIZED)
        return

    user_id: uuid.UUID = payload["user_id"]
    workspace_id: uuid.UUID = payload["workspace_id"]

    await websocket.accept()
    connection = Connection(
        websocket=websocket, user_id=user_id, workspace_id=workspace_id
    )
    await manager.register(connection, user_id=user_id, workspace_id=workspace_id)
    try:
        await presence.connect(redis, user_id)
    except Exception:
        logger.debug("realtime: presence.connect failed", exc_info=True)

    # The 'ready' envelope carries a server timestamp the client stores as its
    # reconnect watermark; on reconnect the client REST-refetches anything that
    # arrived during the disconnected gap. Live events are pushed by the
    # broadcaster onto the subscribed channels.
    now = datetime.datetime.now(datetime.UTC).isoformat()
    await websocket.send_json({"type": "ready", "ts": now})

    try:
        while True:
            # No meaningful client payloads are expected; receiving keeps the
            # socket healthy, refreshes presence, and lets us detect disconnect.
            await websocket.receive_text()
            try:
                await presence.heartbeat(redis, user_id)
            except Exception:
                logger.debug("realtime: presence.heartbeat failed", exc_info=True)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("realtime: ws loop error")
    finally:
        await manager.unregister(connection)
        try:
            await presence.disconnect(redis, user_id)
        except Exception:
            logger.debug("realtime: presence.disconnect failed", exc_info=True)
