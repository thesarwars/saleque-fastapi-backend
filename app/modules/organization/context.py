"""Active org/workspace context for authenticated users."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.auth.models import User
from app.modules.organization.repository import OrganizationRepository


@dataclass(frozen=True)
class ActiveContext:
    organization_id: uuid.UUID
    organization_name: str
    organization_slug: str
    workspace_id: uuid.UUID
    workspace_name: str
    workspace_slug: str
    membership_id: uuid.UUID
    roles: list[str]


async def resolve_active_context(session: AsyncSession, user: User) -> ActiveContext:
    repo = OrganizationRepository(session)

    # Resolve active org/workspace: prefer last_active_workspace_id, anchoring
    # the active org to whichever organization owns that workspace — but only
    # once membership in that org (and, if restricted, the workspace itself)
    # is verified. A stale/tampered value must fall back safely, never grant
    # access to an org/workspace the user isn't a member of.
    membership = None
    workspace = None
    if user.last_active_workspace_id is not None:
        candidate = await repo.get_workspace(user.last_active_workspace_id)
        if candidate is not None:
            candidate_membership = await repo.get_membership_by_org(
                user.id, candidate.organization_id
            )
            if candidate_membership is not None and candidate_membership.status == "active":
                restricted = await repo.has_workspace_restrictions(candidate_membership.id)
                if not restricted:
                    membership, workspace = candidate_membership, candidate
                else:
                    wm = await repo.get_workspace_member(candidate_membership.id, candidate.id)
                    if wm is not None:
                        membership, workspace = candidate_membership, candidate

    if membership is None:
        membership = await repo.get_first_membership(user.id)
        if membership is None:
            raise AppError("E_NO_MEMBERSHIP", "User has no workspace membership", status_code=500)

    organization = await repo.get_organization(membership.organization_id)
    if organization is None:
        raise AppError("E_NO_MEMBERSHIP", "Organization not found", status_code=500)

    role = await repo.get_role(membership.role_id)
    if role is None:
        raise AppError("E_NO_MEMBERSHIP", "Role not found", status_code=500)

    if workspace is None:
        workspaces = await repo.list_workspaces_for_org(membership.organization_id)
        workspace = workspaces[0] if workspaces else None

    if workspace is None:
        raise AppError("E_NO_MEMBERSHIP", "No workspace available", status_code=500)

    # Workspace-level role takes precedence over the org role for this
    # workspace (spec: workspace_members.role_id if present, else memberships.role_id).
    workspace_member = await repo.get_workspace_member(membership.id, workspace.id)
    if workspace_member is not None and workspace_member.role_id is not None:
        workspace_role = await repo.get_role(workspace_member.role_id)
        if workspace_role is not None:
            role = workspace_role

    return ActiveContext(
        organization_id=organization.id,
        organization_name=organization.name,
        organization_slug=organization.slug,
        workspace_id=workspace.id,
        workspace_name=workspace.name,
        workspace_slug=workspace.slug,
        membership_id=membership.id,
        roles=[role.name],
    )
