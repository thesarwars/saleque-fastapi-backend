"""Integration tests for OrganizationService's Stripe-billing wrapper methods
— EPIC-15 (STORY-056), T5a.

``get_by_stripe_customer_id`` / ``set_stripe_customer_id`` / ``set_plan_id``
are the ONLY path subscription-module code uses to read/write organization
state (modular-monolith boundary — see app/modules/subscription/service.py).
These tests exercise the real repository + service round-trip against a
live Postgres instance, including under a normal (non-bypass) RLS-scoped
session: the ``organizations_isolation`` policy is
``USING (bypass OR id = current_setting('app.organization_id'))``
(001_initial_schema.py) — a session scoped to an org's own id can read and
write that org's row.

``get_by_stripe_customer_id`` is also exercised under RLS BYPASS, since its
real caller (the Stripe webhook handler, a later story) does not know the
target org's id ahead of time — that is the whole point of the lookup — so
the webhook-processing session necessarily runs under bypass. This test
proves the lookup still resolves the CORRECT org among several, not just
"a" row, once bypass is active.

Run with:
    uv run pytest tests/modules/organization -q

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.organization.service import OrganizationService
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool engine + session; disposed after the block."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _set_org_context(session: AsyncSession, organization_id: uuid.UUID) -> None:
    """Normal (non-bypass) session scoped to a single organization."""
    await session.execute(text("SELECT set_config('app.rls_bypass', '', true)"))
    await session.execute(
        text("SELECT set_config('app.organization_id', :org, true)"),
        {"org": str(organization_id)},
    )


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
            "email": f"{slug}@org-billing-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _insert_org(session: AsyncSession, *, label: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a user + organization; return (org_id, user_id)."""
    org_id = uuid.uuid7()
    user_id = await _insert_user(session, label=label)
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
            "owner": str(user_id),
        },
    )
    return org_id, user_id


async def _cleanup(
    session: AsyncSession, *, org_ids: list[uuid.UUID], user_ids: list[uuid.UUID]
) -> None:
    for org_id in org_ids:
        await session.execute(
            text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)}
        )
    for user_id in user_ids:
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


# ---------------------------------------------------------------------------
# set_stripe_customer_id + get_by_stripe_customer_id — round trip under an
# org-scoped (non-bypass) RLS session.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_stripe_customer_id_round_trips_under_org_scoped_rls() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    customer_id = f"cus_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="stripe-rt")

        async with _new_session() as session, session.begin():
            await _set_org_context(session, org_id)
            await OrganizationService(session).set_stripe_customer_id(org_id, customer_id)

        found_id: uuid.UUID | None = None
        found_customer_id: str | None = None
        async with _new_session() as session, session.begin():
            await _set_org_context(session, org_id)
            found = await OrganizationService(session).get_by_stripe_customer_id(customer_id)
            assert found is not None, "stripe_customer_id write did not persist"
            found_id = found.id
            found_customer_id = found.stripe_customer_id
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert found_id == org_id
    assert found_customer_id == customer_id


# ---------------------------------------------------------------------------
# get_by_stripe_customer_id — bypass-mode lookup resolves the CORRECT org
# among several (the real Stripe-webhook usage pattern: the org is unknown
# until this lookup resolves it, so the session runs under bypass).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_stripe_customer_id_lookup_under_bypass_finds_correct_org() -> None:
    org_a: uuid.UUID | None = None
    org_b: uuid.UUID | None = None
    user_a: uuid.UUID | None = None
    user_b: uuid.UUID | None = None
    customer_a = f"cus_{uuid.uuid4().hex[:12]}"
    customer_b = f"cus_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_a, user_a = await _insert_org(session, label="bypass-a")
            org_b, user_b = await _insert_org(session, label="bypass-b")
            await OrganizationService(session).set_stripe_customer_id(org_a, customer_a)
            await OrganizationService(session).set_stripe_customer_id(org_b, customer_b)

        found_for_b: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            found = await OrganizationService(session).get_by_stripe_customer_id(customer_b)
            assert found is not None
            found_for_b = found.id
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            await _cleanup(
                session,
                org_ids=[o for o in (org_a, org_b) if o is not None],
                user_ids=[u for u in (user_a, user_b) if u is not None],
            )

    assert found_for_b == org_b, "lookup by stripe_customer_id must resolve the matching org"


# ---------------------------------------------------------------------------
# set_plan_id — round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_set_plan_id_round_trips() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="plan-rt")

        async with _new_session() as session, session.begin():
            await _set_org_context(session, org_id)
            await OrganizationService(session).set_plan_id(org_id, "gold")

        plan_id: str | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            result = await session.execute(
                text("SELECT plan_id FROM organizations WHERE id = :id"), {"id": str(org_id)}
            )
            plan_id = result.scalar_one()
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert plan_id == "gold"
