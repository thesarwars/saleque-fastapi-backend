"""PostgreSQL row-level security session variables (ADR-0005)."""

from __future__ import annotations

import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

RLS_BYPASS_KEY = "app.rls_bypass"
RLS_USER_KEY = "app.user_id"
RLS_ORG_KEY = "app.organization_id"
RLS_WORKSPACE_KEY = "app.workspace_id"


@dataclass(frozen=True)
class RlsContext:
    user_id: uuid.UUID | None = None
    organization_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    bypass: bool = False


_default_context = RlsContext()
_rls_context: ContextVar[RlsContext] = ContextVar("rls_context", default=_default_context)


def get_rls_context() -> RlsContext:
    return _rls_context.get()


def set_rls_context(ctx: RlsContext) -> Token[RlsContext]:
    return _rls_context.set(ctx)


def reset_rls_context(token: Token[RlsContext]) -> None:
    _rls_context.reset(token)


def set_rls_bypass(enabled: bool = True) -> Token[RlsContext]:
    current = get_rls_context()
    return set_rls_context(
        RlsContext(
            user_id=current.user_id,
            organization_id=current.organization_id,
            workspace_id=current.workspace_id,
            bypass=enabled,
        )
    )


def set_tenant_context(
    *,
    user_id: uuid.UUID,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Token[RlsContext]:
    return set_rls_context(
        RlsContext(
            user_id=user_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            bypass=False,
        )
    )


async def apply_session_rls(session: AsyncSession, ctx: RlsContext | None = None) -> None:
    """Publish tenant context to the current transaction (SET LOCAL)."""
    active = ctx if ctx is not None else get_rls_context()

    if active.bypass:
        await session.execute(
            text("SELECT set_config(:key, 'true', true)"),
            {"key": RLS_BYPASS_KEY},
        )
    else:
        await session.execute(
            text("SELECT set_config(:key, '', true)"),
            {"key": RLS_BYPASS_KEY},
        )

    await session.execute(
        text("SELECT set_config(:key, :value, true)"),
        {"key": RLS_USER_KEY, "value": str(active.user_id) if active.user_id else ""},
    )
    await session.execute(
        text("SELECT set_config(:key, :value, true)"),
        {
            "key": RLS_ORG_KEY,
            "value": str(active.organization_id) if active.organization_id else "",
        },
    )
    await session.execute(
        text("SELECT set_config(:key, :value, true)"),
        {
            "key": RLS_WORKSPACE_KEY,
            "value": str(active.workspace_id) if active.workspace_id else "",
        },
    )
