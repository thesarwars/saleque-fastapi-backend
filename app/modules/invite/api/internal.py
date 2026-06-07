"""Invite API routes."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db, get_optional_user
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.invite.schemas import AcceptInviteOut, InviteCreateIn, InviteOut, InvitePreviewOut
from app.modules.invite.service import InviteService
from app.workers.tasks.email import send_invite_email

router = APIRouter(tags=["invites"])


@router.post(
    "/workspaces/{workspace_id}/members/invite",
    response_model=InviteOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("manage:invite:org")],
)
async def invite_member(
    workspace_id: uuid.UUID,
    body: InviteCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> InviteOut:
    svc = InviteService(session)
    result = await svc.create(
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=workspace_id if body.workspace_id is None else body.workspace_id,
        email=body.email,
        role_id=body.role_id,
        invited_by=user.id,
    )
    await session.commit()

    try:
        send_invite_email.delay(
            str(result.invite.id),
            result.raw_token,
            result.invite.email,
            user.full_name,
        )
    except Exception:
        pass

    return InviteOut.model_validate(result.invite)


@router.post(
    "/workspaces/{workspace_id}/members/invites/{invite_id}/resend",
    response_model=InviteOut,
    dependencies=[require("manage:invite:org")],
)
async def resend_invite(
    workspace_id: uuid.UUID,
    invite_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> InviteOut:
    svc = InviteService(session)
    result = await svc.resend(invite_id)
    await session.commit()

    try:
        send_invite_email.delay(
            str(result.invite.id),
            result.raw_token,
            result.invite.email,
            user.full_name,
        )
    except Exception:
        pass

    return InviteOut.model_validate(result.invite)


@router.delete(
    "/workspaces/{workspace_id}/members/invites/{invite_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:invite:org")],
)
async def revoke_invite(
    workspace_id: uuid.UUID,
    invite_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = InviteService(session)
    await svc.revoke(invite_id)
    await session.commit()


@router.get("/invites/{token}", response_model=InvitePreviewOut)
async def get_invite_preview(
    token: str,
    session: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Depends(get_optional_user)] = None,
) -> InvitePreviewOut:
    svc = InviteService(session)
    return await svc.get_preview(token)


@router.post("/invites/{token}/accept", response_model=AcceptInviteOut)
async def accept_invite(
    token: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AcceptInviteOut:
    svc = InviteService(session)
    result = await svc.accept(token, user_id=user.id)
    await session.commit()
    return result
