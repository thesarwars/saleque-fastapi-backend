"""Integration tests for Redis-backed presence (EPIC-26 realtime T4, STORY-069).

These tests require a running Redis instance at the configured ``REDIS_URL``
(default: ``redis://localhost:6379/0``).  They are marked ``integration`` and
use :func:`~app.core.redis.worker_redis` to obtain a fresh client per test —
exactly as a Celery worker would, avoiding the closed-event-loop error from
reusing the web-process singleton.

All user ids use ``uuid.uuid7()`` per project convention; this guarantees no
key collisions even when tests run concurrently.

Test inventory
--------------
1. test_connect_makes_user_online          — single connect → is_online True
2. test_disconnect_makes_user_offline      — connect then disconnect → is_online False
3. test_double_connect_single_disconnect_still_online — two connects, one disconnect
4. test_double_connect_double_disconnect   — two connects, two disconnects → offline
5. test_ttl_is_set_on_connect             — key TTL matches presence_ttl_seconds
6. test_heartbeat_refreshes_ttl           — heartbeat sets TTL on existing key
7. test_disconnect_underflow_safe          — disconnect with no connect is safe (no
   stale negative key left)
8. test_is_online_unknown_user_returns_false — absent key → False
"""

from __future__ import annotations

import uuid

import pytest

from app.core.config import get_settings
from app.core.redis import worker_redis
from app.modules.realtime import presence


# ---------------------------------------------------------------------------
# Helper — ensure key is cleaned up even if the test fails
# ---------------------------------------------------------------------------


def _presence_key(user_id: object) -> str:
    return f"rt:presence:{user_id}"


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
async def test_connect_makes_user_online() -> None:
    """A single connect call makes the user appear online."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    try:
        await presence.connect(client, uid)
        assert await presence.is_online(client, uid) is True
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_disconnect_makes_user_offline() -> None:
    """connect followed by disconnect → user is offline."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    try:
        await presence.connect(client, uid)
        await presence.disconnect(client, uid)
        assert await presence.is_online(client, uid) is False
        # Key must be deleted, not just zeroed
        assert await client.exists(key) == 0
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_double_connect_single_disconnect_still_online() -> None:
    """Two browser tabs (2 connects), one tab closes (1 disconnect) → still online."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    try:
        await presence.connect(client, uid)
        await presence.connect(client, uid)
        await presence.disconnect(client, uid)
        assert await presence.is_online(client, uid) is True, (
            "User should still be online after one disconnect (second tab open)"
        )
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_double_connect_double_disconnect() -> None:
    """Two connects, two disconnects → user is offline."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    try:
        await presence.connect(client, uid)
        await presence.connect(client, uid)
        await presence.disconnect(client, uid)
        await presence.disconnect(client, uid)
        assert await presence.is_online(client, uid) is False
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_ttl_is_set_on_connect() -> None:
    """connect() sets a TTL matching settings.presence_ttl_seconds."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    ttl_setting = get_settings().presence_ttl_seconds
    try:
        await presence.connect(client, uid)
        ttl = await client.ttl(key)
        # TTL should be close to the configured value (within 2 s of drift)
        assert ttl > 0, "Key must have a positive TTL after connect"
        assert ttl <= ttl_setting, "TTL must not exceed presence_ttl_seconds"
        assert ttl >= ttl_setting - 2, (
            f"TTL {ttl} is too short; expected ~{ttl_setting}"
        )
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_heartbeat_refreshes_ttl() -> None:
    """heartbeat() renews the TTL of an existing presence key."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    ttl_setting = get_settings().presence_ttl_seconds
    try:
        await presence.connect(client, uid)
        # Artificially shorten the TTL so we can verify heartbeat extends it
        await client.expire(key, 5)
        short_ttl = await client.ttl(key)
        assert short_ttl <= 5

        await presence.heartbeat(client, uid)
        after_ttl = await client.ttl(key)
        assert after_ttl > short_ttl, (
            "heartbeat() must extend the TTL beyond the shortened value"
        )
        assert after_ttl <= ttl_setting
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_disconnect_underflow_safe() -> None:
    """disconnect() on a user with no active connection is safe and leaves no key."""
    client = worker_redis()
    uid = uuid.uuid7()
    key = _presence_key(uid)
    try:
        # No connect — calling disconnect should not leave a negative key
        await presence.disconnect(client, uid)
        assert await client.exists(key) == 0, (
            "No stale key must remain after underflow disconnect"
        )
        assert await presence.is_online(client, uid) is False
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.integration
async def test_is_online_unknown_user_returns_false() -> None:
    """is_online() returns False for a user_id that has never connected."""
    client = worker_redis()
    uid = uuid.uuid7()
    try:
        result = await presence.is_online(client, uid)
        assert result is False
    finally:
        await client.aclose()
