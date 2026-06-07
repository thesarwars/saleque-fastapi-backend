"""Built-in role seed — 5 roles + role_permissions rows."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import ROLE_PERMISSIONS
from app.modules.role.models import Role, RolePermission

BUILTIN_ROLES: list[tuple[str, str, str]] = [
    ("owner", "Owner", "Organization owner with full access"),
    ("admin", "Admin", "Administrator with org-level management access"),
    ("manager", "Manager", "Manager with workspace-level management access"),
    ("member", "Member", "Standard member"),
    ("viewer", "Viewer", "Read-only access"),
]


async def seed_builtin_roles(session: AsyncSession) -> None:
    result = await session.execute(select(Role.name, Role.id).where(Role.organization_id.is_(None)))
    existing: dict[str, object] = {row.name: row.id for row in result}

    for name, display_name, description in BUILTIN_ROLES:
        if name not in existing:
            role = Role(
                name=name,
                display_name=display_name,
                description=description,
                is_built_in=True,
                scope_kind="organization",
                organization_id=None,
            )
            session.add(role)

    await session.flush()

    # Re-fetch all built-in role IDs (including freshly added ones)
    result2 = await session.execute(
        select(Role.name, Role.id).where(Role.organization_id.is_(None))
    )
    role_map: dict[str, object] = {row.name: row.id for row in result2}

    # Upsert role_permissions from the in-memory catalog
    for role_name, perms in ROLE_PERMISSIONS.items():
        role_id = role_map.get(role_name)
        if role_id is None:
            continue

        # Remove any stale permissions for this role
        await session.execute(
            delete(RolePermission).where(RolePermission.role_id == role_id)
        )

        for perm in sorted(perms):
            session.add(RolePermission(role_id=role_id, permission=perm))

    await session.commit()
