"""Member management API routes for organizations."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.organization.membership_service import MembershipService
from app.modules.organization.schemas import MemberListOut, RoleChangeIn

router = APIRouter(tags=["members"])


def _require_admin(claims: AccessClaims) -> None:
    if not any(r in claims.roles for r in ("owner", "admin")):
        raise AppError("E_FORBIDDEN", "Admin or owner role required", status_code=403)


@router.get("/workspaces/{workspace_id}/members", response_model=MemberListOut)
async def list_members(
    workspace_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MemberListOut:
    svc = MembershipService(session)
    return await svc.list_members(
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=workspace_id,
    )


@router.patch(
    "/workspaces/{workspace_id}/members/{membership_id}",
    response_model=dict,
)
async def change_member_role(
    workspace_id: uuid.UUID,
    membership_id: uuid.UUID,
    body: RoleChangeIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_admin(claims)
    svc = MembershipService(session)
    membership = await svc.change_role(
        membership_id=membership_id,
        new_role_id=body.role_id,
        organization_id=uuid.UUID(claims.org_id),
        actor_user_id=user.id,
    )
    await session.commit()
    return {"membership_id": str(membership.id), "role_id": str(membership.role_id)}


@router.delete(
    "/workspaces/{workspace_id}/members/{membership_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_member(
    workspace_id: uuid.UUID,
    membership_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    _require_admin(claims)
    svc = MembershipService(session)
    await svc.remove_member(
        membership_id=membership_id,
        organization_id=uuid.UUID(claims.org_id),
        actor_user_id=user.id,
    )
    await session.commit()
