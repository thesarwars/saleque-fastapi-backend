from __future__ import annotations

import datetime
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.organization.models import Membership, Organization, Workspace, WorkspaceMember
from app.modules.role.models import Role


class OrganizationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ── organizations ────────────────────────────────────────────────────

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

    async def get_organization(self, organization_id: uuid.UUID) -> Organization | None:
        result = await self._session.execute(
            select(Organization).where(Organization.id == organization_id)
        )
        return result.scalar_one_or_none()

    async def list_organizations_for_user(self, user_id: uuid.UUID) -> list[Organization]:
        result = await self._session.execute(
            select(Organization)
            .join(Membership, Membership.organization_id == Organization.id)
            .where(
                Membership.user_id == user_id,
                Membership.status == "active",
                Organization.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    async def get_organization_by_stripe_customer_id(
        self, customer_id: str
    ) -> Organization | None:
        result = await self._session.execute(
            select(Organization).where(Organization.stripe_customer_id == customer_id)
        )
        return result.scalar_one_or_none()

    async def set_stripe_customer_id(
        self, organization_id: uuid.UUID, customer_id: str
    ) -> Organization | None:
        org = await self.get_organization(organization_id)
        if org is None:
            return None
        org.stripe_customer_id = customer_id
        await self._session.flush()
        return org

    async def set_plan_id(
        self, organization_id: uuid.UUID, plan_id: str
    ) -> Organization | None:
        org = await self.get_organization(organization_id)
        if org is None:
            return None
        org.plan_id = plan_id
        await self._session.flush()
        return org

    # ── workspaces ───────────────────────────────────────────────────────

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

    async def get_workspace(self, workspace_id: uuid.UUID) -> Workspace | None:
        result = await self._session.execute(
            select(Workspace).where(
                Workspace.id == workspace_id,
                Workspace.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_workspace_by_slug(
        self, organization_id: uuid.UUID, slug: str
    ) -> Workspace | None:
        result = await self._session.execute(
            select(Workspace).where(
                Workspace.organization_id == organization_id,
                Workspace.slug == slug,
                Workspace.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def list_workspaces_for_org(self, organization_id: uuid.UUID) -> list[Workspace]:
        result = await self._session.execute(
            select(Workspace).where(
                Workspace.organization_id == organization_id,
                Workspace.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    async def list_workspaces_for_membership(
        self, membership_id: uuid.UUID
    ) -> list[Workspace]:
        """Workspaces this membership is explicitly scoped to."""
        result = await self._session.execute(
            select(Workspace)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(
                WorkspaceMember.membership_id == membership_id,
                Workspace.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    # ── memberships ──────────────────────────────────────────────────────

    async def create_membership(
        self,
        *,
        user_id: uuid.UUID,
        organization_id: uuid.UUID,
        role_id: uuid.UUID,
    ) -> Membership:
        membership = Membership(
            user_id=user_id,
            organization_id=organization_id,
            role_id=role_id,
            status="active",
            joined_at=datetime.datetime.now(datetime.UTC),
        )
        self._session.add(membership)
        await self._session.flush()
        return membership

    async def get_membership(self, membership_id: uuid.UUID) -> Membership | None:
        result = await self._session.execute(
            select(Membership).where(Membership.id == membership_id)
        )
        return result.scalar_one_or_none()

    async def get_membership_by_org(
        self, user_id: uuid.UUID, organization_id: uuid.UUID
    ) -> Membership | None:
        result = await self._session.execute(
            select(Membership).where(
                Membership.user_id == user_id,
                Membership.organization_id == organization_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_first_membership(self, user_id: uuid.UUID) -> Membership | None:
        result = await self._session.execute(
            select(Membership)
            .where(Membership.user_id == user_id, Membership.status == "active")
            .order_by(Membership.joined_at)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_memberships_for_org(
        self, organization_id: uuid.UUID
    ) -> list[Membership]:
        result = await self._session.execute(
            select(Membership).where(
                Membership.organization_id == organization_id,
                Membership.status == "active",
            )
        )
        return list(result.scalars().all())

    async def list_memberships_for_workspace(
        self, organization_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> list[Membership]:
        """Active org memberships scoped to a single workspace.

        Per the WorkspaceMember model, a membership with no workspace_members
        rows has access to every workspace in the org; once rows exist, access
        is restricted to those workspaces. So a membership belongs to this
        workspace when it has no restrictions or has a row for this workspace.
        """
        has_any_restriction = (
            select(WorkspaceMember.id)
            .where(WorkspaceMember.membership_id == Membership.id)
            .exists()
        )
        allowed_for_workspace = (
            select(WorkspaceMember.id)
            .where(
                WorkspaceMember.membership_id == Membership.id,
                WorkspaceMember.workspace_id == workspace_id,
            )
            .exists()
        )
        result = await self._session.execute(
            select(Membership).where(
                Membership.organization_id == organization_id,
                Membership.status == "active",
                or_(~has_any_restriction, allowed_for_workspace),
            )
        )
        return list(result.scalars().all())

    # ── workspace_members ────────────────────────────────────────────────

    async def create_workspace_member(
        self,
        *,
        membership_id: uuid.UUID,
        workspace_id: uuid.UUID,
        role_id: uuid.UUID | None = None,
    ) -> WorkspaceMember:
        wm = WorkspaceMember(
            membership_id=membership_id,
            workspace_id=workspace_id,
            role_id=role_id,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self._session.add(wm)
        await self._session.flush()
        return wm

    async def has_workspace_restrictions(self, membership_id: uuid.UUID) -> bool:
        result = await self._session.execute(
            select(WorkspaceMember.id)
            .where(WorkspaceMember.membership_id == membership_id)
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def get_workspace_member(
        self, membership_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> WorkspaceMember | None:
        result = await self._session.execute(
            select(WorkspaceMember).where(
                WorkspaceMember.membership_id == membership_id,
                WorkspaceMember.workspace_id == workspace_id,
            )
        )
        return result.scalar_one_or_none()

    # ── roles ────────────────────────────────────────────────────────────

    async def get_role(self, role_id: uuid.UUID) -> Role | None:
        result = await self._session.execute(select(Role).where(Role.id == role_id))
        return result.scalar_one_or_none()
