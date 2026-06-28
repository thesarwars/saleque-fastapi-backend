from __future__ import annotations

import re
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.organization.models import Organization, Workspace
from app.modules.organization.repository import OrganizationRepository
from app.modules.pipeline.service import PipelineService
from app.modules.workspace.repository import WorkspaceRepository


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "workspace"


class WorkspaceService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = WorkspaceRepository(session)
        self._org_repo = OrganizationRepository(session)

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        name: str,
        timezone: str | None = None,
        currency: str | None = None,
        locale: str | None = None,
        date_format: str | None = None,
    ) -> Workspace:
        slug = _slugify(name)
        existing = await self._repo.get_workspace_by_slug(organization_id, slug)
        if existing is not None:
            raise AppError(
                "E_WORKSPACE_SLUG_TAKEN",
                f"A workspace with slug '{slug}' already exists in this organization",
                status_code=409,
            )
        workspace = await self._repo.create_workspace(
            organization_id=organization_id,
            name=name,
            slug=slug,
            timezone=timezone,
            currency=currency,
            locale=locale,
            date_format=date_format,
        )
        await PipelineService.seed_defaults(
            self._session,
            organization_id=organization_id,
            workspace_id=workspace.id,
        )
        return workspace

    async def update(
        self,
        workspace_id: uuid.UUID,
        *,
        organization_id: uuid.UUID,
        name: str | None = None,
        timezone: str | None = None,
        currency: str | None = None,
        locale: str | None = None,
        date_format: str | None = None,
    ) -> Workspace:
        workspace = await self._repo.get_workspace(workspace_id)
        if workspace is None or workspace.organization_id != organization_id:
            raise AppError("E_NOT_FOUND", "Workspace not found", status_code=404)
        return await self._repo.update_workspace(
            workspace,
            name=name,
            timezone=timezone,
            currency=currency,
            locale=locale,
            date_format=date_format,
        )

    async def list_accessible(
        self, user_id: uuid.UUID
    ) -> list[tuple[Organization, Workspace]]:
        return await self._repo.list_accessible_workspaces(user_id)

    async def get_workspace(
        self, workspace_id: uuid.UUID, *, organization_id: uuid.UUID
    ) -> Workspace:
        workspace = await self._repo.get_workspace(workspace_id)
        if workspace is None or workspace.organization_id != organization_id:
            raise AppError("E_NOT_FOUND", "Workspace not found", status_code=404)
        return workspace

    async def delete(
        self,
        workspace_id: uuid.UUID,
        *,
        organization_id: uuid.UUID,
    ) -> None:
        workspace = await self._repo.get_workspace(workspace_id)
        if workspace is None or workspace.organization_id != organization_id:
            raise AppError("E_NOT_FOUND", "Workspace not found", status_code=404)

        # Guard: cannot delete the last workspace in the org
        all_workspaces = await self._repo.list_accessible_workspaces_for_org(organization_id)
        if len(all_workspaces) <= 1:
            raise AppError(
                "E_LAST_WORKSPACE",
                "Cannot delete the last workspace in your organization",
                status_code=409,
            )

        await self._repo.delete_workspace(workspace)

    async def get_workspace_timezone_currency(
        self,
        workspace_id: uuid.UUID,
    ) -> tuple[str, str]:
        """Return (timezone, currency) for the given workspace.

        Queries only the workspaces table (no cross-module join). When the
        workspace is not found, or either column is NULL/falsy, falls back to
        the standard defaults: timezone="UTC", currency="USD".

        The analytics module calls this instead of importing workspace models
        directly, keeping module boundaries clean (ADR cross-module rule).
        """
        workspace = await self._repo.get_workspace(workspace_id)
        if workspace is None:
            return ("UTC", "USD")
        tz = workspace.timezone if workspace.timezone else "UTC"
        currency = workspace.currency if workspace.currency else "USD"
        return (tz, currency)
