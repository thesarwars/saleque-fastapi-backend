from __future__ import annotations

import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.role.models import Role


class RoleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_name(self, name: str) -> Role | None:
        result = await self._session.execute(select(Role).where(Role.name == name))
        return result.scalar_one_or_none()

    async def get_by_id(self, role_id: uuid.UUID) -> Role | None:
        result = await self._session.execute(select(Role).where(Role.id == role_id))
        return result.scalar_one_or_none()

    async def list_assignable(self, organization_id: uuid.UUID) -> list[Role]:
        """Built-in roles (excluding owner) plus any custom roles for this org."""
        result = await self._session.execute(
            select(Role)
            .where(
                Role.name != "owner",
                or_(
                    Role.is_built_in == True,  # noqa: E712
                    Role.organization_id == organization_id,
                ),
            )
            .order_by(Role.name)
        )
        return list(result.scalars().all())
