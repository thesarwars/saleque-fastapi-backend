from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.organization.models import Membership, Organization, Workspace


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
