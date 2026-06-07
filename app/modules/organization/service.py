from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.organization.repository import OrganizationRepository
from app.modules.role.repository import RoleRepository


@dataclass(frozen=True)
class BootstrapResult:
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    membership_id: uuid.UUID


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "org"


class OrganizationService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = OrganizationRepository(session)
        self._roles = RoleRepository(session)

    async def bootstrap_for_user(
        self,
        user_id: uuid.UUID,
        *,
        display_name: str,
        email: str,
    ) -> BootstrapResult:
        # Idempotent: no-op if the user already has a membership
        existing = await self._repo.get_first_membership(user_id)
        if existing is not None:
            ws_list = await self._repo.list_workspaces_for_org(existing.organization_id)
            workspace_id = ws_list[0].id if ws_list else existing.organization_id
            return BootstrapResult(
                organization_id=existing.organization_id,
                workspace_id=workspace_id,
                membership_id=existing.id,
            )

        owner_role = await self._roles.get_by_name("owner")
        if owner_role is None:
            raise AppError(
                "E_ROLE_NOT_SEEDED",
                "Built-in roles are not seeded",
                status_code=500,
            )

        base_slug = _slugify(display_name or email.split("@")[0])
        org_slug = f"{base_slug}-{str(user_id)[:8]}"
        org = await self._repo.create_organization(
            name=display_name or email.split("@")[0],
            slug=org_slug,
            owner_user_id=user_id,
        )
        ws_name = display_name or email.split("@")[0]
        ws_slug = _slugify(ws_name)
        workspace = await self._repo.create_workspace(
            organization_id=org.id,
            name=ws_name,
            slug=ws_slug,
            is_default=True,
        )
        membership = await self._repo.create_membership(
            user_id=user_id,
            organization_id=org.id,
            role_id=owner_role.id,
        )
        return BootstrapResult(
            organization_id=org.id,
            workspace_id=workspace.id,
            membership_id=membership.id,
        )
