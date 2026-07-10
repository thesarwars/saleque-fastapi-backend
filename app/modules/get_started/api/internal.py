"""Internal Get Started checklist API (EPIC-16 STORY-060).

Routes:
  GET /get-started/state — Per-milestone completion booleans + percent for the
                           authenticated user's active workspace.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_db
from app.core.security import AccessClaims
from app.modules.get_started.schemas import GetStartedStateOut
from app.modules.get_started.service import GetStartedService

router = APIRouter(prefix="/get-started", tags=["get-started"])


@router.get("/state", response_model=GetStartedStateOut)
async def get_started_state(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GetStartedStateOut:
    """Return the Get Started checklist state for the caller's workspace.

    Computed on demand (no denormalized table). The workspace and org are
    resolved from the JWT claims; session-level RLS scopes every sub-query.
    Auth is enforced by ``get_access_claims`` (401 without a valid token),
    matching the analytics orchestration precedent — no user-row lookup is
    needed for this read.
    """
    workspace_id = uuid.UUID(claims.workspace_id)
    organization_id = uuid.UUID(claims.org_id)

    svc = GetStartedService(session)
    return await svc.state(
        workspace_id=workspace_id,
        organization_id=organization_id,
    )
