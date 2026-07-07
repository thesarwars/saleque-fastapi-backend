"""Integration tests for app.modules.realtime.repository — EPIC-26, STORY-069.

These tests require a running PostgreSQL instance.  Run with:

    uv run pytest tests/modules/realtime/test_repository.py -q

Test inventory
--------------
1. test_add_and_list_for_user
   add() inserts a subscription row; list_for_user() returns it.

2. test_upsert_idempotent
   Upserting the same endpoint twice yields exactly one row; p256dh / auth /
   user_agent are updated on the second call.

3. test_upsert_reassign
   Endpoint originally registered to user_a; upsert_subscription() for user_b
   with the same endpoint reassigns ownership (user_id = user_b).

4. test_delete_by_id
   delete_by_id() removes the row; list_for_user() returns empty.

5. test_touch_last_used_sets_timestamp
   touch_last_used(endpoint=...) sets last_used_at on the target row.

6. test_rls_user_b_cannot_see_user_a_subscription
   Under non-bypass RLS with app.user_id = user_b, user_a's subscription
   is invisible.  Uses SET LOCAL ROLE to a transient non-superuser to bypass
   the PostgreSQL superuser RLS exemption (mirrors csvio / search pattern).

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.realtime.repository import WebPushSubscriptionRepository
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# DB URL — matches the convention used across integration tests
# ---------------------------------------------------------------------------

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# ---------------------------------------------------------------------------
# Per-test engine + session (NullPool — avoids cross-event-loop pool issues)
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Create a fresh NullPool engine + session; dispose after the block."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _set_bypass(session: AsyncSession) -> None:
    """Set app.rls_bypass = 'true' for the current transaction (SET LOCAL)."""
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _set_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Set user-scoped RLS context (clears bypass, sets app.user_id)."""
    await session.execute(text("SELECT set_config('app.rls_bypass', '', true)"))
    await session.execute(
        text("SELECT set_config('app.user_id', :uid, true)"),
        {"uid": str(user_id)},
    )


async def _insert_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Insert a minimal user row; bypass must already be set."""
    await session.execute(
        text(
            "INSERT INTO users"
            " (id, email, first_name, last_name, full_name, status, onboarding_status)"
            " VALUES (:id, :email, :first_name, :last_name, :full_name, 'active', 'complete')"
            " ON CONFLICT (id) DO NOTHING"
        ),
        {
            "id": str(user_id),
            "email": f"{user_id}@test.invalid",
            "first_name": "Test",
            "last_name": "User",
            "full_name": "Test User",
        },
    )


async def _delete_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Delete a test user row (and cascade-removes their subscriptions)."""
    await session.execute(
        text("DELETE FROM users WHERE id = :id"),
        {"id": str(user_id)},
    )


def _fake_sub(suffix: str = "") -> dict:
    """Return a minimal subscription payload dict."""
    return {
        "endpoint": f"https://push.example.com/sub/{uuid.uuid4().hex}{suffix}",
        "p256dh": f"p256dh_key_{uuid.uuid4().hex}",
        "auth": f"auth_key_{uuid.uuid4().hex}",
        "user_agent": "Mozilla/5.0 (test)",
    }


# ===========================================================================
# Test 1: add + list_for_user
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_add_and_list_for_user() -> None:
    """add() inserts a row; list_for_user() returns it."""
    user_id = uuid.uuid7()
    sub_data = _fake_sub()

    inserted_id: uuid.UUID | None = None
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await _insert_user(session, user_id)
        repo = WebPushSubscriptionRepository(session)
        sub = await repo.add(
            user_id=user_id,
            endpoint=sub_data["endpoint"],
            p256dh=sub_data["p256dh"],
            auth=sub_data["auth"],
            user_agent=sub_data["user_agent"],
        )
        inserted_id = sub.id
        listed = await repo.list_for_user(user_id)

        # Clean up within the same transaction before rollback.
        assert len(listed) == 1
        assert listed[0].id == inserted_id
        assert listed[0].user_id == user_id
        assert listed[0].endpoint == sub_data["endpoint"]
        assert listed[0].p256dh == sub_data["p256dh"]
        assert listed[0].auth == sub_data["auth"]
        assert listed[0].user_agent == sub_data["user_agent"]

        await session.rollback()

    # Verify the uuid is v7.
    assert inserted_id is not None
    parsed = uuid.UUID(str(inserted_id))
    assert parsed.version == 7, (
        f"Expected UUID v7 primary key, got version {parsed.version}"
    )


# ===========================================================================
# Test 2: upsert idempotent
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_idempotent() -> None:
    """Calling upsert_subscription() twice with the same endpoint yields one row.

    The second call must update p256dh, auth, and user_agent in place.
    """
    user_id = uuid.uuid7()
    endpoint = f"https://push.example.com/sub/{uuid.uuid4().hex}"

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await _insert_user(session, user_id)
        repo = WebPushSubscriptionRepository(session)

        first = await repo.upsert_subscription(
            user_id=user_id,
            endpoint=endpoint,
            p256dh="key_v1",
            auth="auth_v1",
            user_agent="Agent/1",
        )
        second = await repo.upsert_subscription(
            user_id=user_id,
            endpoint=endpoint,
            p256dh="key_v2",
            auth="auth_v2",
            user_agent="Agent/2",
        )

        listed = await repo.list_for_user(user_id)

        assert len(listed) == 1, f"Expected 1 row after two upserts, got {len(listed)}"
        # The upsert always returns the resulting row; second should have updated fields.
        assert second.p256dh == "key_v2"
        assert second.auth == "auth_v2"
        assert second.user_agent == "Agent/2"
        assert second.last_used_at is not None, "last_used_at must be set on upsert update"
        # Both calls produce the same logical row (same endpoint).
        _ = first  # first row id may differ; endpoint uniqueness is what matters.

        await session.rollback()


# ===========================================================================
# Test 3: upsert reassign
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upsert_reassign() -> None:
    """Endpoint owned by user_a; upsert for user_b reassigns it.

    This path is exercised under RLS bypass (as the API will do), so the
    update succeeds even though the row was originally owned by user_a.
    """
    user_a = uuid.uuid7()
    user_b = uuid.uuid7()
    endpoint = f"https://push.example.com/sub/{uuid.uuid4().hex}"

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await _insert_user(session, user_a)
        await _insert_user(session, user_b)
        repo = WebPushSubscriptionRepository(session)

        # Register endpoint for user_a.
        await repo.upsert_subscription(
            user_id=user_a,
            endpoint=endpoint,
            p256dh="key_a",
            auth="auth_a",
            user_agent="AgentA",
        )

        # Reassign to user_b (API uses bypass, so the row is visible for update).
        result = await repo.upsert_subscription(
            user_id=user_b,
            endpoint=endpoint,
            p256dh="key_b",
            auth="auth_b",
            user_agent="AgentB",
        )

        # Verify ownership transferred.
        assert result.user_id == user_b, (
            f"Expected user_id={user_b}, got {result.user_id}"
        )
        assert result.p256dh == "key_b"
        assert result.auth == "auth_b"

        # user_a must have no subscriptions left; user_b has one.
        a_subs = await repo.list_for_user(user_a)
        b_subs = await repo.list_for_user(user_b)
        assert len(a_subs) == 0, "user_a should have no subscriptions after reassign"
        assert len(b_subs) == 1, "user_b should have one subscription after reassign"

        await session.rollback()


# ===========================================================================
# Test 4: delete_by_id
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_delete_by_id() -> None:
    """delete_by_id() removes the row; list_for_user() returns empty."""
    user_id = uuid.uuid7()
    sub_data = _fake_sub()

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await _insert_user(session, user_id)
        repo = WebPushSubscriptionRepository(session)

        sub = await repo.add(
            user_id=user_id,
            endpoint=sub_data["endpoint"],
            p256dh=sub_data["p256dh"],
            auth=sub_data["auth"],
            user_agent=None,
        )
        sub_id = sub.id

        deleted = await repo.delete_by_id(sub_id, user_id)
        assert deleted is True, "delete_by_id should return True when row is found"

        remaining = await repo.list_for_user(user_id)
        assert len(remaining) == 0, "No subscriptions should remain after delete"

        await session.rollback()


# ===========================================================================
# Test 5: touch_last_used sets last_used_at
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_touch_last_used_sets_timestamp() -> None:
    """touch_last_used(endpoint=...) populates last_used_at on the target row."""
    user_id = uuid.uuid7()
    sub_data = _fake_sub()

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await _insert_user(session, user_id)
        repo = WebPushSubscriptionRepository(session)

        sub = await repo.add(
            user_id=user_id,
            endpoint=sub_data["endpoint"],
            p256dh=sub_data["p256dh"],
            auth=sub_data["auth"],
            user_agent=None,
        )
        assert sub.last_used_at is None, "last_used_at should start NULL"

        await repo.touch_last_used(endpoint=sub_data["endpoint"])

        # Re-fetch to see the updated value.
        updated = await repo.list_for_user(user_id)
        assert len(updated) == 1
        assert updated[0].last_used_at is not None, (
            "last_used_at must be set after touch_last_used()"
        )

        await session.rollback()


# ===========================================================================
# Test 6: RLS — user_b cannot see user_a's subscriptions
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rls_user_b_cannot_see_user_a_subscription() -> None:
    """Under non-bypass RLS with app.user_id = user_b, user_a's row is invisible.

    Because the dev DB role 'saleque' is a superuser (PostgreSQL ignores RLS
    for superusers), we create a transient non-superuser role, grant it SELECT
    on web_push_subscriptions, and use SET LOCAL ROLE to switch to it inside
    the read transaction.  This forces the RLS policy to apply.
    """
    user_a = uuid.uuid7()
    user_b = uuid.uuid7()
    sub_data = _fake_sub()

    # --- Create a transient non-superuser role (DDL is non-transactional) -----
    # uuid4 for random suffix only — not an id.
    _test_role = f"wps_rls_{uuid.uuid4().hex[:12]}"

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text(
                f"DO $$ BEGIN "
                f"  REVOKE ALL ON web_push_subscriptions FROM {_test_role}; "
                f"EXCEPTION WHEN undefined_object THEN NULL; END $$"
            )
        )
        await session.execute(text(f"DROP ROLE IF EXISTS {_test_role}"))
        await session.execute(
            text(f"CREATE ROLE {_test_role} LOGIN PASSWORD 'rls_test'")
        )
        await session.execute(
            text(
                f"GRANT SELECT, INSERT, DELETE ON web_push_subscriptions TO {_test_role}"
            )
        )
        # Grant access to users table (needed to read user rows via FK resolution).
        await session.execute(
            text(f"GRANT SELECT ON users TO {_test_role}")
        )

    # --- Insert user_a and user_b rows, then insert user_a's subscription ----
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await _insert_user(session, user_a)
        await _insert_user(session, user_b)
        repo = WebPushSubscriptionRepository(session)
        await repo.add(
            user_id=user_a,
            endpoint=sub_data["endpoint"],
            p256dh=sub_data["p256dh"],
            auth=sub_data["auth"],
            user_agent=None,
        )

    # --- Query as non-superuser with user_b RLS context ----------------------
    hidden_row = None
    async with _new_session() as session, session.begin():
        await session.execute(text(f"SET LOCAL ROLE {_test_role}"))
        await _set_user(session, user_b)
        result = await session.execute(
            text(
                "SELECT id FROM web_push_subscriptions WHERE endpoint = :ep"
            ),
            {"ep": sub_data["endpoint"]},
        )
        hidden_row = result.fetchone()
        await session.rollback()

    # --- Cleanup -------------------------------------------------------------
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text(
                "DELETE FROM web_push_subscriptions WHERE endpoint = :ep"
            ),
            {"ep": sub_data["endpoint"]},
        )
        await _delete_user(session, user_a)
        await _delete_user(session, user_b)

    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        await session.execute(
            text(f"REVOKE ALL ON web_push_subscriptions FROM {_test_role}")
        )
        await session.execute(
            text(f"REVOKE ALL ON users FROM {_test_role}")
        )
        await session.execute(text(f"DROP ROLE IF EXISTS {_test_role}"))

    assert hidden_row is None, (
        f"user_b ({user_b}) must NOT see user_a's ({user_a}) subscription "
        f"when RLS context is set to user_b"
    )
