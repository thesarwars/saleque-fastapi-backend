"""Integration API endpoints — EPIC-24, STORY-075 (T7 + T8).

Routes
------
GET    /api/internal/integrations               list all integrations (read:integration:workspace)
POST   /api/internal/integrations/{kind}/connect     initiate OAuth  (manage:integration:workspace)
POST   /api/internal/integrations/{kind}/disconnect  disconnect       (manage:integration:workspace)
GET    /api/internal/integrations/{kind}/config      get config       (read:integration:workspace)
PATCH  /api/internal/integrations/{kind}/config      patch config     (manage:integration:workspace)
GET    /api/internal/integrations/slack/callback     Slack OAuth callback (no auth guard)
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import RedirectResponse, Response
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

logger = logging.getLogger(__name__)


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
    return await svc.list(
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
    )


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


# ---------------------------------------------------------------------------
# Slack OAuth callback  (T8 — no workspace-auth guard; browser redirect target)
# ---------------------------------------------------------------------------


@router.get(
    "/slack/callback",
    include_in_schema=False,
)
async def slack_oauth_callback(
    session: Annotated[AsyncSession, Depends(get_db)],
    code: str = Query(...),
    state: str = Query(...),
) -> Response:
    """Browser-redirect target for the Slack OAuth flow (T8).

    Verifies the signed CSRF state, exchanges the authorization code for a
    bot token, and persists the credentials to the workspace_integrations row.
    Redirects the browser to the frontend on completion.

    This endpoint is intentionally NOT behind the standard workspace-auth guard
    because it is called by Slack's servers as a browser redirect (no Bearer
    token available).  The workspace is scoped from the cryptographically signed
    ``state`` payload instead.
    """
    from app.core.config import get_settings

    settings = get_settings()
    svc = IntegrationService(session)
    try:
        redirect_url = await svc.complete_slack_oauth(
            code=code,
            state=state,
        )
    except Exception:
        logger.warning("slack_oauth_callback: failed", exc_info=True)
        error_url = f"{settings.frontend_url}/integrations?error=slack_oauth_failed"
        return RedirectResponse(url=error_url, status_code=302)

    await session.commit()
    return RedirectResponse(url=redirect_url, status_code=302)
