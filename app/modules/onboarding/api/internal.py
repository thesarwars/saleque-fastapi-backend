"""Internal onboarding API routes (EPIC-16 STORY-059).

Routes:
  POST /onboarding/complete  — Mark onboarding completed and persist sells_description.
  GET  /onboarding/state     — Return current onboarding state for the authenticated user.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.models import User
from app.modules.auth.service import AuthService
from app.modules.onboarding.schemas import (
    OnboardingCompleteIn,
    OnboardingCompleteOut,
    OnboardingStateOut,
)
from app.modules.organization.repository import OrganizationRepository

router = APIRouter(prefix="/onboarding", tags=["onboarding"])


def _parse_workspace_id(claims: AccessClaims) -> uuid.UUID:
    """Parse workspace_id from claims with a clean error on malformed values."""
    raw = getattr(claims, "workspace_id", None) or ""
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError) as exc:
        raise AppError(
            "E_BAD_REQUEST",
            "JWT claim workspace_id is missing or malformed",
            status_code=400,
        ) from exc


@router.post("/complete", response_model=OnboardingCompleteOut)
async def onboarding_complete(
    body: OnboardingCompleteIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> OnboardingCompleteOut:
    """Mark onboarding as completed.

    Delegates the status transition + audit record to AuthService.complete_onboarding
    (shared with POST /me/onboarding), then additionally persists sells_description
    on the user's active workspace resolved from the JWT claim workspace_id.
    """
    organization_id = uuid.UUID(claims.org_id)

    await auth.complete_onboarding(
        user,
        status="completed",
        skipped_steps=None,
        organization_id=organization_id,
    )

    sells_description: str | None = None

    if body.sells_description is not None:
        workspace_id = _parse_workspace_id(claims)
        repo = OrganizationRepository(session)
        workspace = await repo.get_workspace(workspace_id)
        if workspace is None:
            raise AppError("E_NOT_FOUND", "Active workspace not found", status_code=404)
        workspace.sells_description = body.sells_description
        sells_description = body.sells_description
        await session.flush()

    await session.commit()

    return OnboardingCompleteOut(
        onboarding_status=user.onboarding_status,
        skipped_steps=[],
        sells_description=sells_description,
    )


@router.get("/state", response_model=OnboardingStateOut)
async def onboarding_state(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> OnboardingStateOut:
    """Return the current onboarding state for the authenticated user.

    Includes the sells_description from the active workspace when available.
    """
    workspace_id = _parse_workspace_id(claims)
    repo = OrganizationRepository(session)
    workspace = await repo.get_workspace(workspace_id)

    sells_description: str | None = None
    if workspace is not None:
        sells_description = workspace.sells_description

    return OnboardingStateOut(
        status=user.onboarding_status or "pending",
        skipped_steps=user.onboarding_skipped_steps or [],
        sells_description=sells_description,
    )
