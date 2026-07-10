"""Integration tests for the credit repositories — EPIC-15 (STORY-057).

Exercises real DB behavior for ``CreditBalanceRepository`` /
``CreditLedgerRepository``:
  - lazy ``create_if_missing`` is idempotent (a second call is a no-op that
    returns the SAME row).
  - ``increment_additional_total`` / ``set_auto_recharge`` mutate the cached
    row via ``UPDATE ... RETURNING``.
  - the credit-math invariant: ``sum(delta)`` in ``credit_ledger`` grouped by
    ``bucket`` equals ``credit_balances``' cached totals for that bucket
    (mirrors ``credit_ledger.md``'s reconciliation note).

Runs under RLS bypass throughout — cross-org RLS isolation itself is
covered by ``test_migration_035_credits.py``; this file's job is repository
correctness + the ledger/balance invariant.

Run with:
    uv run pytest tests/modules/subscription/test_credit_repository.py -q

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.subscription.models import CreditBalance, CreditLedger
from app.modules.subscription.repository import (
    CreditBalanceRepository,
    CreditLedgerRepository,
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
            "email": f"{slug}@credit-repo-test.example.com",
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
            text("DELETE FROM credit_ledger WHERE organization_id = :o"), {"o": str(org_id)}
        )
        await session.execute(
            text("DELETE FROM credit_balances WHERE organization_id = :o"), {"o": str(org_id)}
        )
    for org_id in org_ids:
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": str(org_id)})
    for user_id in user_ids:
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": str(user_id)})


# ---------------------------------------------------------------------------
# CreditBalanceRepository.create_if_missing idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_create_if_missing_idempotent_returns_same_row() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    cycle_reset_at = datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC)

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="credit-lazy")

        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            repo = CreditBalanceRepository(session)
            first = await repo.create_if_missing(
                organization_id=org_id, monthly_free_total=600, cycle_reset_at=cycle_reset_at
            )
            # A second lazy-create call for the same org must be a no-op.
            second = await repo.create_if_missing(
                organization_id=org_id,
                monthly_free_total=999,  # deliberately different — must NOT overwrite
                cycle_reset_at=cycle_reset_at,
            )

        row_count: int | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            row_count = (
                await session.execute(
                    select(func.count())
                    .select_from(CreditBalance)
                    .where(CreditBalance.organization_id == org_id)
                )
            ).scalar_one()
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert first.organization_id == org_id
    assert second.organization_id == org_id
    assert second.monthly_free_total == 600, "the second call must not overwrite the first row"
    assert row_count == 1


# ---------------------------------------------------------------------------
# increment_additional_total / set_auto_recharge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_increment_additional_total_and_set_auto_recharge() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="credit-mutate")
            await CreditBalanceRepository(session).create_if_missing(
                organization_id=org_id,
                monthly_free_total=600,
                cycle_reset_at=datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC),
            )

        after_increment: CreditBalance | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            after_increment = await CreditBalanceRepository(session).increment_additional_total(
                org_id, 100
            )

        after_recharge: CreditBalance | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            after_recharge = await CreditBalanceRepository(session).set_auto_recharge(
                org_id, enabled=True, pack_size=500
            )
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert after_increment is not None
    assert after_increment.additional_credits_total == 100
    assert after_recharge is not None
    assert after_recharge.auto_recharge_enabled is True
    assert after_recharge.auto_recharge_pack_size == 500


# ---------------------------------------------------------------------------
# CreditLedgerRepository.append + get_by_reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_ledger_append_and_get_by_reason() -> None:
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    reason = f"stripe_checkout_session:cs_{uuid.uuid4().hex[:12]}"

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="credit-ledger")
            row = await CreditLedgerRepository(session).append(
                organization_id=org_id,
                kind="grant_pack",
                delta=100,
                bucket="additional",
                reason=reason,
            )
            appended_id = row.id

        found: CreditLedger | None = None
        missing: CreditLedger | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            found = await CreditLedgerRepository(session).get_by_reason(
                org_id, kind="grant_pack", reason=reason
            )
            missing = await CreditLedgerRepository(session).get_by_reason(
                org_id, kind="grant_pack", reason="some_other_reason"
            )
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert found is not None
    assert found.id == appended_id
    assert found.delta == 100
    assert missing is None


# ---------------------------------------------------------------------------
# Credit math invariant: sum(delta) by bucket == cached totals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_ledger_sum_by_bucket_matches_cached_balance_totals() -> None:
    """Mirrors credit_ledger.md's reconciliation note: after a sequence of
    grants, ``sum(delta)`` per bucket in the ledger must equal the
    corresponding cached total in ``credit_balances``.
    """
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None

    try:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            org_id, user_id = await _insert_org(session, label="credit-invariant")
            balances = CreditBalanceRepository(session)
            ledger = CreditLedgerRepository(session)

            await balances.create_if_missing(
                organization_id=org_id,
                monthly_free_total=600,
                cycle_reset_at=datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC),
            )

            # Two separate pack grants -> two ledger rows, both bucket=additional.
            await ledger.append(
                organization_id=org_id,
                kind="grant_pack",
                delta=100,
                bucket="additional",
                reason="stripe_checkout_session:cs_a",
            )
            await balances.increment_additional_total(org_id, 100)

            await ledger.append(
                organization_id=org_id,
                kind="grant_pack",
                delta=500,
                bucket="additional",
                reason="stripe_checkout_session:cs_b",
            )
            await balances.increment_additional_total(org_id, 500)

        ledger_sum: int | None = None
        cached_total: int | None = None
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            ledger_sum = (
                await session.execute(
                    select(func.coalesce(func.sum(CreditLedger.delta), 0)).where(
                        CreditLedger.organization_id == org_id,
                        CreditLedger.bucket == "additional",
                    )
                )
            ).scalar_one()
            cached_total = (
                await session.execute(
                    select(CreditBalance.additional_credits_total).where(
                        CreditBalance.organization_id == org_id
                    )
                )
            ).scalar_one()
    finally:
        async with _new_session() as session, session.begin():
            await _set_bypass(session)
            if org_id is not None:
                await _cleanup(
                    session,
                    org_ids=[org_id],
                    user_ids=[user_id] if user_id is not None else [],
                )

    assert ledger_sum == 600
    assert cached_total == 600
    assert ledger_sum == cached_total
