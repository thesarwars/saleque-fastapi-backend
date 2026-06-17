"""Member management API routes for organizations."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.organization.membership_service import MembershipService
from app.modules.organization.schemas import MemberListOut, RoleChangeIn, RoleOut

router = APIRouter(tags=["members"])


@router.get("/workspaces/{workspace_id}/roles", response_model=list[RoleOut])
async def list_workspace_roles(
    workspace_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[RoleOut]:
    svc = MembershipService(session)
    return await svc.list_assignable_roles(
        organization_id=uuid.UUID(claims.org_id),
    )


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
    dependencies=[require("manage:members:org")],
)
async def change_member_role(
    workspace_id: uuid.UUID,
    membership_id: uuid.UUID,
    body: RoleChangeIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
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
    dependencies=[require("manage:members:org")],
)
async def remove_member(
    workspace_id: uuid.UUID,
    membership_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = MembershipService(session)
    await svc.remove_member(
        membership_id=membership_id,
        organization_id=uuid.UUID(claims.org_id),
        actor_user_id=user.id,
    )
    await session.commit()
