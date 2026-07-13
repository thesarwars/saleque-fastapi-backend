"""Workspace and organization API routes."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import require
from app.core.security import AccessClaims, create_access_token, new_jti
from app.db.rls import apply_session_rls, set_rls_bypass
from app.modules.auth.models import User
from app.modules.auth.repository import UserRepository
from app.modules.organization.models import Organization
from app.modules.workspace.schemas import (
    OrganizationCreateIn,
    OrgWithWorkspacesOut,
    SwitchWorkspaceIn,
    SwitchWorkspaceOut,
    WorkspaceCreateIn,
    WorkspaceOut,
    WorkspaceUpdateIn,
)
from app.modules.workspace.service import WorkspaceService

router = APIRouter(tags=["workspaces"])


def _workspace_out(ws) -> WorkspaceOut:
    return WorkspaceOut.model_validate(ws)


@router.get("/organizations", response_model=list[OrgWithWorkspacesOut])
async def list_organizations(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[OrgWithWorkspacesOut]:
    svc = WorkspaceService(session)
    pairs = await svc.list_accessible(user.id)

    orgs: dict[uuid.UUID, OrgWithWorkspacesOut] = {}
    for org, ws in pairs:
        if org.id not in orgs:
            orgs[org.id] = OrgWithWorkspacesOut(
                id=org.id, name=org.name, slug=org.slug, workspaces=[]
            )
        orgs[org.id].workspaces.append(_workspace_out(ws))
    return list(orgs.values())


@router.post(
    "/organizations",
    response_model=OrgWithWorkspacesOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("manage:org")],
)
async def create_organization(
    body: OrganizationCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> OrgWithWorkspacesOut:
    from app.modules.organization.repository import OrganizationRepository
    from app.modules.organization.service import OrganizationService

    svc = OrganizationService(session)
    result = await svc.create_for_user(user.id, name=body.name)
    repo = OrganizationRepository(session)
    org = await repo.get_organization(result.organization_id)
    workspaces = await repo.list_workspaces_for_org(result.organization_id)
    await session.commit()
    return OrgWithWorkspacesOut(
        id=org.id,
        name=org.name,
        slug=org.slug,
        workspaces=[_workspace_out(ws) for ws in workspaces],
    )


@router.get("/workspaces", response_model=list[WorkspaceOut])
async def list_workspaces(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[WorkspaceOut]:
    svc = WorkspaceService(session)
    pairs = await svc.list_accessible(user.id)
    return [_workspace_out(ws) for _, ws in pairs]


@router.post(
    "/workspaces",
    response_model=WorkspaceOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("manage:workspace:org")],
)
async def create_workspace(
    body: WorkspaceCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> WorkspaceOut:
    svc = WorkspaceService(session)
    workspace = await svc.create(
        organization_id=uuid.UUID(claims.org_id),
        name=body.name,
        timezone=body.timezone,
        currency=body.currency,
        locale=body.locale,
        date_format=body.date_format,
    )
    await session.commit()
    return _workspace_out(workspace)


@router.patch(
    "/workspaces/{workspace_id}",
    response_model=WorkspaceOut,
    dependencies=[require("manage:workspace:org")],
)
async def update_workspace(
    workspace_id: uuid.UUID,
    body: WorkspaceUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> WorkspaceOut:
    svc = WorkspaceService(session)
    workspace = await svc.update(
        workspace_id,
        organization_id=uuid.UUID(claims.org_id),
        name=body.name,
        timezone=body.timezone,
        currency=body.currency,
        locale=body.locale,
        date_format=body.date_format,
    )
    await session.commit()
    return _workspace_out(workspace)


@router.delete(
    "/workspaces/{workspace_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:workspace:org")],
)
async def delete_workspace(
    workspace_id: uuid.UUID,
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = WorkspaceService(session)
    await svc.delete(workspace_id, organization_id=uuid.UUID(claims.org_id))
    await session.commit()


@router.get("/workspaces/{workspace_id}/forwarding-address")
async def get_forwarding_address(
    workspace_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Return the email forwarding address for a workspace (T20).

    The forwarding address is derived as:
        wsp-<workspace_id>@<inbound_email_domain>

    The frontend should display this in workspace settings so users can
    configure their email client / MTA to forward inbound mail here.

    Response shape:
        {"forwarding_address": "wsp-<uuid>@in.saleque.app", "workspace_id": "<uuid>"}
    """
    settings = get_settings()
    forwarding_address = f"wsp-{workspace_id}@{settings.inbound_email_domain}"
    return {"forwarding_address": forwarding_address, "workspace_id": str(workspace_id)}


@router.post("/workspaces/switch", response_model=SwitchWorkspaceOut)
async def switch_workspace(
    body: SwitchWorkspaceIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> SwitchWorkspaceOut:
    from app.modules.organization.repository import OrganizationRepository

    settings = get_settings()

    # Bypass RLS temporarily to read across orgs for this user
    set_rls_bypass(True)
    await apply_session_rls(session)

    repo = OrganizationRepository(session)
    workspace = await repo.get_workspace(body.workspace_id)
    if workspace is None:
        raise AppError("E_NOT_FOUND", "Workspace not found", status_code=404)

    # Verify the user is a member of the workspace's org
    membership = await repo.get_membership_by_org(user.id, workspace.organization_id)
    if membership is None or membership.status != "active":
        raise AppError("E_FORBIDDEN", "No access to this workspace", status_code=403)

    # Check workspace restrictions
    restricted = await repo.has_workspace_restrictions(membership.id)
    workspace_member = await repo.get_workspace_member(membership.id, workspace.id)
    if restricted and workspace_member is None:
        raise AppError("E_FORBIDDEN", "No access to this workspace", status_code=403)

    # Update last_active_workspace_id
    user.last_active_workspace_id = workspace.id

    # Workspace-level role takes precedence over the org role for this
    # workspace (spec: workspace_members.role_id if present, else memberships.role_id).
    role = await repo.get_role(membership.role_id)
    if workspace_member is not None and workspace_member.role_id is not None:
        workspace_role = await repo.get_role(workspace_member.role_id)
        if workspace_role is not None:
            role = workspace_role
    role_name = role.name if role else "member"

    new_token = create_access_token(
        AccessClaims(
            sub=str(user.id),
            org_id=str(workspace.organization_id),
            workspace_id=str(workspace.id),
            roles=[role_name],
            jti=new_jti(),
        ),
        secret=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        ttl_minutes=settings.access_token_ttl_minutes,
    )
    await session.commit()

    return SwitchWorkspaceOut(
        access_token=new_token,
        workspace=_workspace_out(workspace),
    )
