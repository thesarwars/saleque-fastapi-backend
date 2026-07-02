"""Internal API for the calendar module — EPIC-19, STORY-072 (T7 scaffold).

Routes
------
POST /api/internal/calendar/google/connect      initiate OAuth (JWT)                — T8
GET  /api/internal/calendar/google/callback      OAuth callback (no JWT)             — T8
POST /api/internal/calendar/google/disconnect    disconnect (JWT)                    — T8
GET  /api/internal/calendar/status               connection status (JWT)             — T8
POST /api/internal/calendar/jobs/sync            admin trigger (JWT + manage:integration:workspace)
                                                  — T11

All five paths are mounted this round (T7) so app startup / OpenAPI schema
generation succeed; each handler currently surfaces a 501 "not implemented"
AppError by delegating to (and catching ``NotImplementedError`` from) the
matching ``CalendarService`` stub method. T8/T11 replace the try/except with
the real response — the dependency wiring (JWT guard, session, permission
guard) is already correct and should not need to change.

Router registration note: this router is included from
``app/api/internal.py`` (the module-router aggregation seam) with the
prefix declared below, NOT from ``app/core/routers.py`` (per the sign-off
addendum). Final paths: ``/api/internal`` (mounted in
``app/core/routers.py``) + ``/calendar`` (this router's prefix) + the
per-route path.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.calendar.schemas import (
    CalendarConnectStartResponse,
    CalendarStatusResponse,
)
from app.modules.calendar.service import CalendarService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calendar", tags=["calendar"])


def _not_implemented(exc: NotImplementedError) -> AppError:
    """Convert a service-layer ``NotImplementedError`` stub into a 501 response."""
    return AppError("E_NOT_IMPLEMENTED", str(exc), status_code=501)


# ---------------------------------------------------------------------------
# Connect (T8)
# ---------------------------------------------------------------------------


@router.post(
    "/google/connect",
    response_model=CalendarConnectStartResponse,
    status_code=status.HTTP_200_OK,
)
async def connect_google_calendar(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CalendarConnectStartResponse:
    """Initiate the Google Calendar OAuth flow for the authenticated user.

    Filled by T8 — see ``CalendarService.connect_start``.
    """
    svc = CalendarService(session)
    try:
        return await svc.connect_start(user_id=user.id)
    except NotImplementedError as exc:
        raise _not_implemented(exc) from exc


# ---------------------------------------------------------------------------
# Callback (T8) — no JWT guard; browser redirect target from Google
# ---------------------------------------------------------------------------


@router.get(
    "/google/callback",
    include_in_schema=False,
)
async def google_calendar_callback(
    session: Annotated[AsyncSession, Depends(get_db)],
    code: str | None = Query(default=None),
    state: str = Query(...),
    error: str | None = Query(default=None),
) -> Response:
    """Browser-redirect target for the Google Calendar OAuth flow.

    Filled by T8 — see ``CalendarService.handle_callback``. Intentionally
    NOT behind the standard workspace-auth guard: Google's servers redirect
    the browser here directly (no ``Authorization`` header available). User
    identity is resolved entirely from the signed ``state`` payload instead
    (mirrors the Slack callback in
    ``app/modules/integration/api/internal.py``).
    """
    settings = get_settings()
    svc = CalendarService(session)
    try:
        redirect_url = await svc.handle_callback(code=code, state=state, error=error)
    except NotImplementedError:
        logger.info("google_calendar_callback: not implemented yet (T8)")
        return RedirectResponse(
            url=f"{settings.frontend_url}/settings/profile?google=error",
            status_code=302,
        )
    except Exception:
        logger.warning("google_calendar_callback: failed", exc_info=True)
        return RedirectResponse(
            url=f"{settings.frontend_url}/settings/profile?google=error",
            status_code=302,
        )

    await session.commit()
    return RedirectResponse(url=redirect_url, status_code=302)


# ---------------------------------------------------------------------------
# Disconnect (T8)
# ---------------------------------------------------------------------------


@router.post("/google/disconnect", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_google_calendar(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Disconnect the authenticated user's Google Calendar connection.

    Filled by T8 — see ``CalendarService.disconnect``. Deliberately never
    422s (H3), even once T8 lands — a stuck connection must always be
    clearable.
    """
    svc = CalendarService(session)
    try:
        await svc.disconnect(user_id=user.id)
    except NotImplementedError as exc:
        raise _not_implemented(exc) from exc
    await session.commit()


# ---------------------------------------------------------------------------
# Status (T8)
# ---------------------------------------------------------------------------


@router.get("/status", response_model=CalendarStatusResponse)
async def get_calendar_status(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CalendarStatusResponse:
    """Return the authenticated user's Google Calendar connection status.

    Filled by T8 — see ``CalendarService.get_status``.
    """
    svc = CalendarService(session)
    try:
        return await svc.get_status(user_id=user.id)
    except NotImplementedError as exc:
        raise _not_implemented(exc) from exc


# ---------------------------------------------------------------------------
# Admin trigger (T11) — POST /api/internal/calendar/jobs/sync
# ---------------------------------------------------------------------------
# P2: mounted on THIS router's own /jobs sub-path, distinct from the
# csvio-owned top-level /api/internal/jobs/{job_id}.


@router.post(
    "/jobs/sync",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[require("manage:integration:workspace")],
)
async def trigger_calendar_sync(
    user: Annotated[User, Depends(get_current_user)],  # noqa: ARG001 — auth guard only
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str]:
    """Admin-trigger an inbound poll + outbound reconcile sweep for the caller's workspace.

    Filled by T11 — see ``CalendarService.admin_trigger``. Permission-guarded
    by ``manage:integration:workspace`` (P1); 202 on successful enqueue, 403
    for non-privileged callers (enforced by the ``require(...)`` dependency),
    422 when Google Calendar sync is not configured.
    """
    svc = CalendarService(session)
    try:
        await svc.admin_trigger(workspace_id=uuid.UUID(claims.workspace_id))
    except NotImplementedError as exc:
        raise _not_implemented(exc) from exc
    return {"status": "enqueued"}
