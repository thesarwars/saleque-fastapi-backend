"""Integration tests for the subscription module's repositories — EPIC-15
(STORY-056), T4.

Exercises the real ``INSERT ... ON CONFLICT ... DO UPDATE`` upserts against
a live Postgres instance: a replayed Stripe webhook (same
``stripe_subscription_id`` / ``stripe_invoice_id`` / ``stripe_payment_method_id``)
must update the SAME row, never insert a duplicate.

Runs under RLS bypass throughout — cross-org RLS isolation itself is
already covered by ``test_migration_033_billing.py``; this file's job is
upsert idempotency + lookup correctness.

Run with:
    uv run pytest tests/modules/subscription/test_repository.py -q

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.subscription.models import BillingMethod, Invoice, Subscription
from app.modules.subscription.repository import (
    BillingMethodRepository,
    InvoiceRepository,
    SubscriptionRepository,
)
from sqlalchemy import func, select, text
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


async def _insert_org(session: AsyncSession, *, label: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a user + organization (bypass); return (org_id, user_id)."""
    org_id = uuid.uuid7()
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
            "email": f"{slug}@sub-repo-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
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
# Subscription upsert idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_subscription_idempotent_updates_same_row() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    stripe_sub_id = f"sub_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="sub-upsert")

        first_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            repo = SubscriptionRepository(session)
            row = await repo.upsert(
                organization_id=org_id,
                stripe_subscription_id=stripe_sub_id,
                stripe_customer_id="cus_first",
                plan_id="silver",
                cycle="monthly",
                status="active",
                current_period_start=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                current_period_end=datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC),
                cancel_at_period_end=False,
                trial_end=None,
            )
            first_id = row.id

        second_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            repo = SubscriptionRepository(session)
            row = await repo.upsert(
                organization_id=org_id,
                stripe_subscription_id=stripe_sub_id,
                stripe_customer_id="cus_first",
                plan_id="gold",
                cycle="yearly",
                status="past_due",
                current_period_start=datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC),
                current_period_end=datetime.datetime(2027, 2, 1, tzinfo=datetime.UTC),
                cancel_at_period_end=True,
                trial_end=None,
            )
            second_id = row.id

        row_count: int | None = None
        final_plan_id: str | None = None
        final_status: str | None = None
        final_cancel_at_period_end: bool | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row_count = (
                await session.execute(
                    select(func.count())
                    .select_from(Subscription)
                    .where(Subscription.stripe_subscription_id == stripe_sub_id)
                )
            ).scalar_one()
            fetched = await SubscriptionRepository(session).get_by_stripe_id(stripe_sub_id)
            assert fetched is not None
            final_plan_id = fetched.plan_id
            final_status = fetched.status
            final_cancel_at_period_end = fetched.cancel_at_period_end
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert first_id == second_id, "a replayed upsert must update the SAME row"
    assert row_count == 1, f"expected exactly one row, found {row_count}"
    assert final_plan_id == "gold"
    assert final_status == "past_due"
    assert final_cancel_at_period_end is True


@pytest.mark.asyncio
@pytest.mark.integration
async def test_get_subscription_by_org() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    stripe_sub_id = f"sub_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="sub-by-org")
            await SubscriptionRepository(session).upsert(
                organization_id=org_id,
                stripe_subscription_id=stripe_sub_id,
                stripe_customer_id="cus_x",
                plan_id="silver",
                cycle="monthly",
                status="active",
                current_period_start=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                current_period_end=datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC),
                cancel_at_period_end=False,
                trial_end=None,
            )

        found_org_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await SubscriptionRepository(session).get_by_org(org_id)
            assert row is not None
            found_org_id = row.organization_id
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert found_org_id == org_id


# ---------------------------------------------------------------------------
# Invoice upsert idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_invoice_idempotent_updates_same_row() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    stripe_invoice_id = f"in_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="inv-upsert")

        first_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await InvoiceRepository(session).upsert(
                organization_id=org_id,
                stripe_invoice_id=stripe_invoice_id,
                invoice_number="INV-001",
                description="Gold",
                amount_cents=2900,
                currency="USD",
                status="scheduled",
                issued_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                paid_at=None,
                pdf_url=None,
            )
            first_id = row.id

        second_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            paid_at = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
            row = await InvoiceRepository(session).upsert(
                organization_id=org_id,
                stripe_invoice_id=stripe_invoice_id,
                invoice_number="INV-001",
                description="Gold",
                amount_cents=2900,
                currency="USD",
                status="paid",
                issued_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                paid_at=paid_at,
                pdf_url="https://stripe.example/inv.pdf",
            )
            second_id = row.id

        row_count: int | None = None
        final_status: str | None = None
        final_paid_at: datetime.datetime | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row_count = (
                await session.execute(
                    select(func.count())
                    .select_from(Invoice)
                    .where(Invoice.stripe_invoice_id == stripe_invoice_id)
                )
            ).scalar_one()
            fetched = await InvoiceRepository(session).get_by_stripe_id(stripe_invoice_id)
            assert fetched is not None
            final_status = fetched.status
            final_paid_at = fetched.paid_at
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert first_id == second_id
    assert row_count == 1
    assert final_status == "paid"
    assert final_paid_at is not None


# ---------------------------------------------------------------------------
# Billing-method upsert idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_payment_method_idempotent_updates_same_row() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    stripe_pm_id = f"pm_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="pm-upsert")

        first_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await BillingMethodRepository(session).upsert(
                organization_id=org_id,
                stripe_payment_method_id=stripe_pm_id,
                brand="visa",
                last4="4242",
                exp_month=1,
                exp_year=2030,
                is_primary=True,
            )
            first_id = row.id

        second_id: uuid.UUID | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row = await BillingMethodRepository(session).upsert(
                organization_id=org_id,
                stripe_payment_method_id=stripe_pm_id,
                brand="visa",
                last4="1111",
                exp_month=6,
                exp_year=2031,
                is_primary=True,
            )
            second_id = row.id

        row_count: int | None = None
        final_last4: str | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row_count = (
                await session.execute(
                    select(func.count())
                    .select_from(BillingMethod)
                    .where(BillingMethod.stripe_payment_method_id == stripe_pm_id)
                )
            ).scalar_one()
            fetched = await BillingMethodRepository(session).get_by_stripe_id(stripe_pm_id)
            assert fetched is not None
            final_last4 = fetched.last4
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert first_id == second_id
    assert row_count == 1
    assert final_last4 == "1111"
