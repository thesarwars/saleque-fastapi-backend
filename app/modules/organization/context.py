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
    roles: list[str]


async def resolve_active_context(session: AsyncSession, user: User) -> ActiveContext:
    repo = OrganizationRepository(session)

    membership = None
    if user.last_active_workspace_id is not None:
        membership = await repo.get_membership_for_workspace(user.id, user.last_active_workspace_id)

    if membership is None:
        membership = await repo.get_first_membership(user.id)

    if membership is None:
        raise AppError(
            "E_NO_MEMBERSHIP",
            "User has no workspace membership",
            status_code=500,
        )

    workspace = await repo.get_workspace(membership.workspace_id)
    organization = await repo.get_organization(membership.organization_id)
    role = await repo.get_role(membership.role_id)

    if workspace is None or organization is None or role is None:
        raise AppError("E_NO_MEMBERSHIP", "Workspace context is invalid", status_code=500)

    return ActiveContext(
        organization_id=organization.id,
        organization_name=organization.name,
        organization_slug=organization.slug,
        workspace_id=workspace.id,
        workspace_name=workspace.name,
        workspace_slug=workspace.slug,
        roles=[role.name],
    )
