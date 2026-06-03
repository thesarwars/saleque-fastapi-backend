from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.organization.models import Membership, Organization, Workspace
from app.modules.role.models import Role


class OrganizationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_organization(
        self,
        *,
        name: str,
        slug: str,
        owner_user_id: uuid.UUID,
    ) -> Organization:
        org = Organization(name=name, slug=slug, owner_user_id=owner_user_id)
        self._session.add(org)
        await self._session.flush()
        return org

    async def create_workspace(
        self,
        *,
        organization_id: uuid.UUID,
        name: str,
        slug: str,
        is_default: bool = False,
    ) -> Workspace:
        workspace = Workspace(
            organization_id=organization_id,
            name=name,
            slug=slug,
            is_default=is_default,
        )
        self._session.add(workspace)
        await self._session.flush()
        return workspace

    async def create_membership(
        self,
        *,
        user_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        role_id: uuid.UUID,
    ) -> Membership:
        membership = Membership(
            user_id=user_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            role_id=role_id,
        )
        self._session.add(membership)
        await self._session.flush()
        return membership

    async def get_workspace(self, workspace_id: uuid.UUID) -> Workspace | None:
        result = await self._session.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        return result.scalar_one_or_none()

    async def get_organization(self, organization_id: uuid.UUID) -> Organization | None:
        result = await self._session.execute(
            select(Organization).where(Organization.id == organization_id)
        )
        return result.scalar_one_or_none()

    async def get_first_membership(self, user_id: uuid.UUID) -> Membership | None:
        result = await self._session.execute(
            select(Membership)
            .where(Membership.user_id == user_id)
            .order_by(Membership.created_at)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_membership_for_workspace(
        self, user_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> Membership | None:
        result = await self._session.execute(
            select(Membership).where(
                Membership.user_id == user_id,
                Membership.workspace_id == workspace_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_role(self, role_id: uuid.UUID) -> Role | None:
        result = await self._session.execute(select(Role).where(Role.id == role_id))
        return result.scalar_one_or_none()
