"""Internal API for the per-user email-account-setup module.

Routes
------
GET    /api/internal/email-setup         current user's setup (or null)  (JWT)
PUT    /api/internal/email-setup         create/update the setup         (JWT)
PATCH  /api/internal/email-setup         toggle is_enabled                (JWT)
POST   /api/internal/email-setup/test    test SMTP/IMAP/POP3 connectivity (JWT)
DELETE /api/internal/email-setup         soft-delete the setup            (JWT)

Every route is guarded by ``get_current_user`` ONLY — this is a per-user,
spans-all-workspaces setting (mirrors the calendar module's connect/
disconnect/status routes), so no ``require(...)`` permission dependency is
used. ``app.user_id`` is already set on the session by ``get_current_user``
(via ``set_tenant_context`` + ``apply_session_rls``), so RLS enforces
isolation without any extra scoping here.

Router registration note: this router is included from
``app/api/internal.py`` (the module-router aggregation seam), NOT from
``app/core/routers.py``. Final paths: ``/api/internal`` (mounted in
``app/core/routers.py``) + ``/email-setup`` (this router's prefix) + the
per-route path.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_user, get_db
from app.modules.auth.models import User
from app.modules.email_setup.schemas import (
    EmailSetupEnabledPatch,
    EmailSetupRead,
    EmailSetupTestResult,
    EmailSetupUpsert,
)
from app.modules.email_setup.service import EmailSetupService

router = APIRouter(prefix="/email-setup", tags=["email-setup"])


@router.get("", response_model=EmailSetupRead | None)
async def get_email_setup(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> EmailSetupRead | None:
    """Return the authenticated user's email setup, or ``null`` if none exists."""
    svc = EmailSetupService(session)
    return await svc.get(user_id=user.id)


@router.put("", response_model=EmailSetupRead)
async def upsert_email_setup(
    payload: EmailSetupUpsert,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> EmailSetupRead:
    """Create or update the authenticated user's email setup.

    See ``EmailSetupService.upsert``. Passwords are optional on update
    (preserved when omitted); both are required on first create.
    """
    svc = EmailSetupService(session)
    result = await svc.upsert(user_id=user.id, payload=payload)
    await session.commit()
    return result


@router.patch("", response_model=EmailSetupRead)
async def patch_email_setup_enabled(
    payload: EmailSetupEnabledPatch,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> EmailSetupRead:
    """Toggle the authenticated user's email setup on/off without touching credentials."""
    svc = EmailSetupService(session)
    result = await svc.set_enabled(user_id=user.id, is_enabled=payload.is_enabled)
    await session.commit()
    return result


@router.post("/test", response_model=EmailSetupTestResult)
async def test_email_setup(
    payload: EmailSetupUpsert,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> EmailSetupTestResult:
    """Test SMTP/IMAP/POP3 connectivity for the given configuration.

    Never raises on a connection failure — see
    ``EmailSetupService.test_connection``. When a saved setup already
    exists, the outcome is also persisted onto it.
    """
    svc = EmailSetupService(session)
    result = await svc.test_connection(user_id=user.id, payload=payload)
    await session.commit()
    return result


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_email_setup(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Soft-delete the authenticated user's email setup (D4 — no hard delete)."""
    svc = EmailSetupService(session)
    await svc.delete(user_id=user.id)
    await session.commit()
