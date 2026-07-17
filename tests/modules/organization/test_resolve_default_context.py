"""Integration tests for ``OrganizationService.resolve_default_context`` —
EPIC-28, STORY-081 (T10).

The mailbox module's inbound-mail ingestion primitive
(``MailboxService.ingest_inbound``) has no org/workspace of its own to
attribute a message to (mailbox is user-global) — it resolves the owner's
default attribution via this method, the ONLY door mailbox code uses into
the organization module (module boundary, lazy import).

Resolution rule (STORY-081 technical notes): the user's first ACTIVE
membership ordered by ``joined_at``, then that organization's
``is_default`` workspace, else its first workspace.

Runs against a real Postgres session under RLS bypass (mirrors
``tests/modules/organization/test_billing_repository.py``'s approach).

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is
used only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.core.exceptions import AppError
from app.modules.organization.service import OrganizationService
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _member_role_id(session: AsyncSession) -> uuid.UUID:
    """A built-in (``organization_id IS NULL``) role — any one works here,
    ``resolve_default_context`` never reads ``role_id``."""
    result = await session.execute(
        text("SELECT id FROM roles WHERE organization_id IS NULL LIMIT 1")
    )
    return result.scalar_one()


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    user_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only, not an id
    await session.execute(
        text(
            """
            INSERT INTO users
                (id, email, first_name, last_name, full_name, status, created_at, updated_at)
            VALUES (:id, :email, :first_name, :last_name, :name, 'active', now(), now())
            """
        ),
        {
            "id": str(user_id),
            "email": f"{slug}@resolve-ctx-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org(
    session: AsyncSession, *, label: str, owner_user_id: uuid.UUID
) -> uuid.UUID:
    org_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at)
            VALUES (:id, :name, :slug, :owner, now(), now())
            """
        ),
        {
            "id": str(org_id),
            "name": f"{label} Org",
            "slug": f"org-{slug}",
            "owner": str(owner_user_id),
        },
    )
    return org_id


async def _insert_workspace(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    label: str,
    is_default: bool,
) -> uuid.UUID:
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            """
            INSERT INTO workspaces
                (id, organization_id, name, slug, is_default, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, :is_default, now(), now())
            """
        ),
        {
            "id": str(ws_id),
            "org_id": str(organization_id),
            "name": f"{label} WS",
            "slug": slug,
            "is_default": is_default,
        },
    )
    return ws_id


async def _insert_membership(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    organization_id: uuid.UUID,
    role_id: uuid.UUID,
    status: str = "active",
    joined_at: datetime.datetime,
) -> None:
    await session.execute(
        text(
            """
            INSERT INTO memberships
                (id, user_id, organization_id, role_id, status, joined_at, created_at, updated_at)
            VALUES (:id, :user_id, :org_id, :role_id, :status, :joined_at, now(), now())
            """
        ),
        {
            "id": str(uuid.uuid7()),
            "user_id": str(user_id),
            "org_id": str(organization_id),
            "role_id": str(role_id),
            "status": status,
            "joined_at": joined_at,
        },
    )


# ===========================================================================
# 1. First ACTIVE membership wins, ordered by joined_at — a revoked
#    membership joined even earlier must not win.
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_default_context_picks_earliest_active_membership() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        role_id = await _member_role_id(session)
        user_id = await _insert_user(session, label="order")

        org_revoked = await _insert_org(session, label="revoked", owner_user_id=user_id)
        org_early = await _insert_org(session, label="early", owner_user_id=user_id)
        org_late = await _insert_org(session, label="late", owner_user_id=user_id)

        ws_early = await _insert_workspace(
            session, organization_id=org_early, label="early", is_default=True
        )
        await _insert_workspace(session, organization_id=org_late, label="late", is_default=True)
        await _insert_workspace(
            session, organization_id=org_revoked, label="revoked", is_default=True
        )

        now = datetime.datetime.now(datetime.UTC)
        # Joined the revoked org first — but it's revoked, so must be skipped.
        await _insert_membership(
            session,
            user_id=user_id,
            organization_id=org_revoked,
            role_id=role_id,
            status="revoked",
            joined_at=now - datetime.timedelta(days=5),
        )
        # Joined "early" second (earliest ACTIVE) — must win over "late".
        await _insert_membership(
            session,
            user_id=user_id,
            organization_id=org_early,
            role_id=role_id,
            status="active",
            joined_at=now - datetime.timedelta(days=3),
        )
        await _insert_membership(
            session,
            user_id=user_id,
            organization_id=org_late,
            role_id=role_id,
            status="active",
            joined_at=now - datetime.timedelta(days=1),
        )

        org_id, workspace_id = await OrganizationService(session).resolve_default_context(
            user_id
        )

        assert org_id == org_early
        assert workspace_id == ws_early

        await session.rollback()


# ===========================================================================
# 2. is_default workspace preferred over an earlier-created non-default one.
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_default_context_prefers_default_workspace() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        role_id = await _member_role_id(session)
        user_id = await _insert_user(session, label="default-ws")
        org_id = await _insert_org(session, label="default-ws", owner_user_id=user_id)

        await _insert_workspace(session, organization_id=org_id, label="first", is_default=False)
        ws_default = await _insert_workspace(
            session, organization_id=org_id, label="second-default", is_default=True
        )

        await _insert_membership(
            session,
            user_id=user_id,
            organization_id=org_id,
            role_id=role_id,
            status="active",
            joined_at=datetime.datetime.now(datetime.UTC),
        )

        resolved_org_id, workspace_id = await OrganizationService(
            session
        ).resolve_default_context(user_id)

        assert resolved_org_id == org_id
        assert workspace_id == ws_default

        await session.rollback()


# ===========================================================================
# 3. No is_default workspace -> falls back to the org's (only) workspace.
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_default_context_falls_back_to_first_workspace() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        role_id = await _member_role_id(session)
        user_id = await _insert_user(session, label="fallback-ws")
        org_id = await _insert_org(session, label="fallback-ws", owner_user_id=user_id)

        ws_id = await _insert_workspace(
            session, organization_id=org_id, label="only", is_default=False
        )

        await _insert_membership(
            session,
            user_id=user_id,
            organization_id=org_id,
            role_id=role_id,
            status="active",
            joined_at=datetime.datetime.now(datetime.UTC),
        )

        resolved_org_id, workspace_id = await OrganizationService(
            session
        ).resolve_default_context(user_id)

        assert resolved_org_id == org_id
        assert workspace_id == ws_id

        await session.rollback()


# ===========================================================================
# 4. No membership at all -> E_NO_MEMBERSHIP (500), never a silent guess.
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resolve_default_context_raises_when_user_has_no_membership() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        user_id = await _insert_user(session, label="no-membership")

        with pytest.raises(AppError) as exc_info:
            await OrganizationService(session).resolve_default_context(user_id)

        assert exc_info.value.code == "E_NO_MEMBERSHIP"
        assert exc_info.value.status_code == 500

        await session.rollback()
