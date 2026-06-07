"""Built-in role seed data."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.role.models import Role

BUILTIN_ROLES: list[tuple[str, str]] = [
    ("owner", "Organization owner with full access"),
    ("admin", "Administrator"),
    ("member", "Standard member"),
    ("viewer", "Read-only access"),
]


async def seed_builtin_roles(session: AsyncSession) -> None:
    result = await session.execute(select(Role.name))
    existing = set(result.scalars().all())

    for name, description in BUILTIN_ROLES:
        if name in existing:
            continue
        session.add(Role(name=name, description=description, is_system=True))

    await session.commit()
