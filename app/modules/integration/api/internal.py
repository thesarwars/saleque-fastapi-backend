"""Integration API endpoints — EPIC-24, STORY-075 (T7).

Routes
------
GET    /api/internal/integrations               list all integrations (read:integration:workspace)
POST   /api/internal/integrations/{kind}/connect     initiate OAuth  (manage:integration:workspace)
POST   /api/internal/integrations/{kind}/disconnect  disconnect       (manage:integration:workspace)
GET    /api/internal/integrations/{kind}/config      get config       (read:integration:workspace)
PATCH  /api/internal/integrations/{kind}/config      patch config     (manage:integration:workspace)
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.integration.schemas import (
    ConfigPatchRequest,
    ConfigResponse,
    ConnectResponse,
    IntegrationListResponse,
)
from app.modules.integration.service import IntegrationService

router = APIRouter(prefix="/integrations", tags=["integrations"])


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=IntegrationListResponse,
    dependencies=[require("read:integration:workspace")],
)
async def list_integrations(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> IntegrationListResponse:
    svc = IntegrationService(session)
    return await svc.list(workspace_id=uuid.UUID(claims.workspace_id))


# ---------------------------------------------------------------------------
# Connect
# ---------------------------------------------------------------------------


@router.post(
    "/{kind}/connect",
    response_model=ConnectResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[require("manage:integration:workspace")],
)
async def connect_integration(
    kind: str,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ConnectResponse:
    svc = IntegrationService(session)
    result = await svc.connect(
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        kind=kind,
        installed_by=user.id,
    )
    await session.commit()
    return result


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


@router.post(
    "/{kind}/disconnect",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:integration:workspace")],
)
async def disconnect_integration(
    kind: str,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = IntegrationService(session)
    await svc.disconnect(
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        kind=kind,
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Get config
# ---------------------------------------------------------------------------


@router.get(
    "/{kind}/config",
    response_model=ConfigResponse,
    dependencies=[require("read:integration:workspace")],
)
async def get_integration_config(
    kind: str,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ConfigResponse:
    svc = IntegrationService(session)
    return await svc.get_config(
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        kind=kind,
    )


# ---------------------------------------------------------------------------
# Patch config
# ---------------------------------------------------------------------------


@router.patch(
    "/{kind}/config",
    response_model=ConfigResponse,
    dependencies=[require("manage:integration:workspace")],
)
async def patch_integration_config(
    kind: str,
    body: ConfigPatchRequest,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ConfigResponse:
    svc = IntegrationService(session)
    result = await svc.patch_config(
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        kind=kind,
        patch=body,
    )
    await session.commit()
    return result
