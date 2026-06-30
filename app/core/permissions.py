"""Permission catalog, resolver and require() FastAPI dependency — EPIC-03."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from app.core.dependencies import get_access_claims
from app.core.exceptions import AppError
from app.core.security import AccessClaims

# ---------------------------------------------------------------------------
# Permission catalog
# ---------------------------------------------------------------------------

PERMISSIONS: frozenset[str] = frozenset(
    {
        # Leads
        "read:lead:workspace",
        "create:lead",
        "update:lead:own",
        "update:lead:workspace",
        "delete:lead:own",
        "delete:lead:workspace",
        # Accounts
        "read:account:workspace",
        "create:account",
        "update:account:own",
        "update:account:workspace",
        "delete:account:own",
        "delete:account:workspace",
        # Deals
        "read:deal:workspace",
        "create:deal",
        "update:deal:own",
        "update:deal:workspace",
        "delete:deal:own",
        "delete:deal:workspace",
        # Tasks
        "read:task:workspace",
        "create:task",
        "update:task:own",
        "update:task:workspace",
        "delete:task:own",
        "delete:task:workspace",
        # Activities
        "read:activity:workspace",
        "create:activity",
        "update:activity:own",
        "delete:activity:own",
        # Attachments
        "read:attachment:workspace",
        "create:attachment",
        "delete:attachment:own",
        # Tags
        "read:tag:workspace",
        "create:tag:workspace",
        "delete:tag:workspace",
        # Pipeline / CRM config
        "manage:pipeline:workspace",
        "manage:pipeline:org",
        "manage:custom_field:workspace",
        "manage:tag:workspace",
        # Org / Workspace management
        "manage:members:org",
        "manage:invite:org",
        "manage:workspace:org",
        "read:workspace:org",
        "manage:org",
        "read:org",
        # Role management
        "manage:role:org",
        "read:role:org",
        # Reporting / Analytics
        "read:analytics:org",
        "read:audit_log:org",
        "read:report:workspace",
        "create:report:own",
        "manage:report:workspace",
        # Trash (restore is member+, hard-delete is org-admin only)
        "restore:trash:workspace",
        "delete:trash:org",
        # Billing
        "manage:billing:org",
        "read:billing:org",
        # API keys
        "manage:api_key:own",
        "read:api_key:own",
        # Search
        "read:search:workspace",
        # Notifications
        "read:notification:own",
        "manage:notification:own",
        # Campaigns / AI
        "manage:campaign:workspace",
        "manage:ai:workspace",
        # Integrations
        "manage:integration:workspace",
        "read:integration:workspace",
        # Wildcard (owner only)
        "*",
    }
)

# ---------------------------------------------------------------------------
# Role → permission sets  (source of truth — seeded into DB by seed.py)
# ---------------------------------------------------------------------------

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset({"*"}),
    "admin": frozenset(
        {
            "manage:members:org",
            "manage:invite:org",
            "manage:workspace:org",
            "read:workspace:org",
            "manage:role:org",
            "read:role:org",
            "read:analytics:org",
            "read:audit_log:org",
            "restore:trash:workspace",
            "delete:trash:org",
            "read:billing:org",
            "manage:pipeline:org",
            "manage:pipeline:workspace",
            "manage:custom_field:workspace",
            "manage:tag:workspace",
            "read:tag:workspace",
            "create:tag:workspace",
            "delete:tag:workspace",
            "manage:campaign:workspace",
            "manage:ai:workspace",
            "manage:integration:workspace",
            "read:integration:workspace",
            "read:report:workspace",
            "create:report:own",
            "manage:report:workspace",
            "read:search:workspace",
            "read:lead:workspace",
            "create:lead",
            "update:lead:workspace",
            "delete:lead:workspace",
            "read:account:workspace",
            "create:account",
            "update:account:workspace",
            "delete:account:workspace",
            "read:deal:workspace",
            "create:deal",
            "update:deal:workspace",
            "delete:deal:workspace",
            "read:task:workspace",
            "create:task",
            "update:task:workspace",
            "delete:task:workspace",
            "read:activity:workspace",
            "create:activity",
            "update:activity:own",
            "delete:activity:own",
            "read:attachment:workspace",
            "create:attachment",
            "delete:attachment:own",
            "manage:api_key:own",
            "read:api_key:own",
            "read:notification:own",
            "manage:notification:own",
        }
    ),
    "manager": frozenset(
        {
            "read:workspace:org",
            "restore:trash:workspace",
            "manage:pipeline:workspace",
            "manage:campaign:workspace",
            "manage:ai:workspace",
            "manage:integration:workspace",
            "read:integration:workspace",
            "read:report:workspace",
            "create:report:own",
            "manage:report:workspace",
            "manage:custom_field:workspace",
            "manage:tag:workspace",
            "read:tag:workspace",
            "create:tag:workspace",
            "delete:tag:workspace",
            "read:search:workspace",
            "read:lead:workspace",
            "create:lead",
            "update:lead:workspace",
            "delete:lead:own",
            "read:account:workspace",
            "create:account",
            "update:account:workspace",
            "delete:account:own",
            "read:deal:workspace",
            "create:deal",
            "update:deal:workspace",
            "delete:deal:own",
            "read:task:workspace",
            "create:task",
            "update:task:workspace",
            "delete:task:own",
            "read:activity:workspace",
            "create:activity",
            "update:activity:own",
            "delete:activity:own",
            "read:attachment:workspace",
            "create:attachment",
            "delete:attachment:own",
            "read:analytics:org",
            "read:notification:own",
            "manage:notification:own",
        }
    ),
    "member": frozenset(
        {
            "read:workspace:org",
            "restore:trash:workspace",
            "read:tag:workspace",
            "create:tag:workspace",
            "read:integration:workspace",
            "read:report:workspace",
            "create:report:own",
            "read:search:workspace",
            "read:lead:workspace",
            "create:lead",
            "update:lead:own",
            "delete:lead:own",
            "read:account:workspace",
            "create:account",
            "update:account:own",
            "delete:account:own",
            "read:deal:workspace",
            "create:deal",
            "update:deal:own",
            "delete:deal:own",
            "read:task:workspace",
            "create:task",
            "update:task:own",
            "delete:task:own",
            "read:activity:workspace",
            "create:activity",
            "update:activity:own",
            "delete:activity:own",
            "read:attachment:workspace",
            "create:attachment",
            "delete:attachment:own",
            "read:notification:own",
            "manage:notification:own",
        }
    ),
    "viewer": frozenset(
        {
            "read:workspace:org",
            "read:tag:workspace",
            "read:integration:workspace",
            "read:report:workspace",
            "read:search:workspace",
            "read:lead:workspace",
            "read:account:workspace",
            "read:deal:workspace",
            "read:task:workspace",
            "read:activity:workspace",
            "read:attachment:workspace",
            "read:analytics:org",
            "read:notification:own",
        }
    ),
}


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


def has_permission(roles: list[str], perm: str) -> bool:
    """Return True if any of the given role names grant *perm*.

    Purely in-memory: no DB hit, < 1 µs per call.
    """
    for role in roles:
        granted = ROLE_PERMISSIONS.get(role, frozenset())
        if "*" in granted or perm in granted:
            return True
    return False


def get_permissions_for_roles(roles: list[str]) -> list[str]:
    """Return the combined, sorted permission list for the given role names."""
    if not roles:
        return []
    combined: set[str] = set()
    for role in roles:
        granted = ROLE_PERMISSIONS.get(role, frozenset())
        if "*" in granted:
            return sorted(PERMISSIONS - {"*"})
        combined |= granted
    return sorted(combined)


# ---------------------------------------------------------------------------
# FastAPI dependency factory
# ---------------------------------------------------------------------------


def require(perm: str) -> Depends:
    """Return a FastAPI ``Depends(...)`` that enforces *perm* on the caller.

    Validated against the catalog at import time so a typo raises ``ValueError``
    immediately (caught during startup), rather than silently passing at runtime.

    Usage::

        @router.post("/workspaces", dependencies=[require("manage:workspace:org")])
        async def create_workspace(...): ...
    """
    if perm not in PERMISSIONS:
        raise ValueError(
            f"Unknown permission {perm!r}. "
            "Add it to PERMISSIONS in app/core/permissions.py first."
        )

    async def _check(
        claims: Annotated[AccessClaims, Depends(get_access_claims)],
    ) -> None:
        if not has_permission(claims.roles, perm):
            raise AppError(
                "E_PERM_DENIED",
                "You don't have permission to perform this action",
                status_code=403,
            )

    return Depends(_check)
