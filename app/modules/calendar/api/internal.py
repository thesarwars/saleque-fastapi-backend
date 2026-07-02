"""Internal API for the calendar module — EPIC-19, STORY-072.

Routes
------
POST /api/internal/calendar/google/connect      initiate OAuth (JWT)                — T8 (done)
GET  /api/internal/calendar/google/callback      OAuth callback (no JWT)             — T8 (done)
POST /api/internal/calendar/google/disconnect    disconnect (JWT)                    — T8 (done)
GET  /api/internal/calendar/status               connection status (JWT)             — T8 (done)
POST /api/internal/calendar/jobs/sync            admin trigger (JWT + manage:integration:workspace)
                                                  — T11 (still a stub)

Connect/callback/disconnect/status now delegate to the real
``CalendarService`` implementation (T8). Only ``/jobs/sync`` still surfaces a
501 "not implemented" AppError by catching ``NotImplementedError`` from the
``CalendarService.admin_trigger`` stub — T11 fills that in. The
``except NotImplementedError`` clauses on the T8 routes are now dead code in
practice (kept as a defensive fallback) since their service methods no longer
raise it.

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

    See ``CalendarService.connect_start``. 422 when Google Calendar sync is
    not configured.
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

    See ``CalendarService.handle_callback``. Intentionally NOT behind the
    standard workspace-auth guard: Google's servers redirect the browser
    here directly (no ``Authorization`` header available). User identity is
    resolved entirely from the signed ``state`` payload instead (mirrors the
    Slack callback in ``app/modules/integration/api/internal.py``). Any
    failure raised by the service (invalid/expired/tampered state, wrong
    provider, exchange failure, ...) is caught below and turned into a
    generic ``?google=error`` redirect — never leaking details to the
    browser.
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

    See ``CalendarService.disconnect``. Deliberately never 422s (H3) — a
    stuck connection must always be clearable, even when creds are unset.
    Idempotent.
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

    See ``CalendarService.get_status``. 422 when Google Calendar sync is not
    configured.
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
