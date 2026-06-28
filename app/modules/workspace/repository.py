from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.organization.models import Membership, Organization, Workspace, WorkspaceMember


class WorkspaceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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

    async def create_workspace(
        self,
        *,
        organization_id: uuid.UUID,
        name: str,
        slug: str,
        is_default: bool = False,
        timezone: str | None = None,
        currency: str | None = None,
        locale: str | None = None,
        date_format: str | None = None,
    ) -> Workspace:
        workspace = Workspace(
            organization_id=organization_id,
            name=name,
            slug=slug,
            is_default=is_default,
        )
        if timezone is not None:
            workspace.timezone = timezone
        if currency is not None:
            workspace.currency = currency
        if locale is not None:
            workspace.locale = locale
        if date_format is not None:
            workspace.date_format = date_format
        self._session.add(workspace)
        await self._session.flush()
        return workspace

    async def update_workspace(
        self,
        workspace: Workspace,
        *,
        name: str | None = None,
        timezone: str | None = None,
        currency: str | None = None,
        locale: str | None = None,
        date_format: str | None = None,
    ) -> Workspace:
        if name is not None:
            workspace.name = name
        if timezone is not None:
            workspace.timezone = timezone
        if currency is not None:
            workspace.currency = currency
        if locale is not None:
            workspace.locale = locale
        if date_format is not None:
            workspace.date_format = date_format
        await self._session.flush()
        return workspace

    async def list_accessible_workspaces_for_org(
        self, organization_id: uuid.UUID
    ) -> list[Workspace]:
        result = await self._session.execute(
            select(Workspace).where(
                Workspace.organization_id == organization_id,
                Workspace.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    async def delete_workspace(self, workspace: Workspace) -> None:
        import datetime
        workspace.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def list_accessible_workspaces(
        self, user_id: uuid.UUID
    ) -> list[tuple[Organization, Workspace]]:
        """Return (org, workspace) pairs the user can access."""
        memberships_result = await self._session.execute(
            select(Membership, Organization)
            .join(Organization, Organization.id == Membership.organization_id)
            .where(
                Membership.user_id == user_id,
                Membership.status == "active",
                Organization.deleted_at.is_(None),
            )
        )
        rows = memberships_result.all()

        pairs: list[tuple[Organization, Workspace]] = []
        for membership, org in rows:
            # Check if membership has workspace restrictions
            wm_result = await self._session.execute(
                select(WorkspaceMember.workspace_id).where(
                    WorkspaceMember.membership_id == membership.id
                )
            )
            restricted_ids = set(wm_result.scalars().all())

            ws_result = await self._session.execute(
                select(Workspace).where(
                    Workspace.organization_id == org.id,
                    Workspace.deleted_at.is_(None),
                )
            )
            for ws in ws_result.scalars().all():
                if not restricted_ids or ws.id in restricted_ids:
                    pairs.append((org, ws))

        return pairs
