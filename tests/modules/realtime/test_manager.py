"""Unit tests for ConnectionManager (EPIC-26 realtime T4, STORY-069).

Coverage:
1. rate_limit_drops_excess_record_updates — token bucket exhausted: excess events
   dropped and exactly one {"type":"resync"} hint emitted per breach window.
2. notification_type_never_rate_limited — notification payloads always delivered
   regardless of bucket state.
3. resync_hint_sent_only_once_per_breach — multiple drops in the same breach
   window produce exactly one resync, not more.
4. bucket_recovers_after_resync — once the bucket refills, a new resync hint
   can be sent on the next breach.
5. ref_counted_subscribe_on_first_connection — registering 2 connections for
   the same user/workspace calls subscribe exactly once per channel.
6. ref_counted_unsubscribe_on_last_connection — unregistering the last
   connection for a channel calls unsubscribe exactly once; partial unregister
   does NOT trigger unsubscribe.
7. dispatch_to_user_delivers_to_correct_user — only connections for target user
   receive the payload.
8. dispatch_to_workspace_delivers_to_all_workspace_connections.

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import time
import uuid
from typing import Any
from unittest.mock import patch

import pytest

from app.modules.realtime.manager import (
    Connection,
    ConnectionManager,
    _TokenBucket,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeWebSocket:
    """Minimal WebSocket stand-in that records send_json calls."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


def _make_connection(
    rate: int = 100,
    user_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> tuple[Connection, _FakeWebSocket]:
    """Create a Connection with a fake WebSocket and the given token-bucket rate."""
    ws = _FakeWebSocket()
    conn = Connection(
        websocket=ws,  # type: ignore[arg-type]
        user_id=user_id or uuid.uuid7(),
        workspace_id=workspace_id or uuid.uuid7(),
    )
    # Override the bucket created by __post_init__ with the requested rate
    conn._bucket = _TokenBucket(float(rate))
    return conn, ws


def _make_manager_with_spies() -> (
    tuple[ConnectionManager, list[str], list[str]]
):
    """Return a ConnectionManager wired with subscribe/unsubscribe spy lists."""
    mgr = ConnectionManager()
    subscribed: list[str] = []
    unsubscribed: list[str] = []

    async def fake_subscribe(ch: str) -> None:
        subscribed.append(ch)

    async def fake_unsubscribe(ch: str) -> None:
        unsubscribed.append(ch)

    mgr._on_subscribe = fake_subscribe
    mgr._on_unsubscribe = fake_unsubscribe
    return mgr, subscribed, unsubscribed


# ---------------------------------------------------------------------------
# Rate-limit tests
# ---------------------------------------------------------------------------


async def test_rate_limit_drops_excess_record_updates() -> None:
    """Token bucket (rate=2): first 2 record_updates delivered, next 3 dropped;
    exactly one resync hint emitted total."""
    mgr = ConnectionManager()
    conn, ws = _make_connection(rate=2)
    uid = conn.user_id

    # Register connection directly (no broadcaster spy needed)
    mgr._user_conns[uid] = {conn}

    # Freeze time so the bucket never refills between calls
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 0.0
        for _ in range(5):
            await mgr.dispatch_to_user(uid, {"type": "record_update", "key": "v"})

    record_updates = [m for m in ws.sent if m.get("type") == "record_update"]
    resyncs = [m for m in ws.sent if m.get("type") == "resync"]

    assert len(record_updates) == 2, (
        f"Expected 2 record_updates delivered, got {len(record_updates)}"
    )
    assert len(resyncs) == 1, (
        f"Expected exactly 1 resync hint, got {len(resyncs)}"
    )


async def test_notification_type_never_rate_limited() -> None:
    """notification payloads always delivered even when the bucket is empty."""
    mgr = ConnectionManager()
    conn, ws = _make_connection(rate=1)
    uid = conn.user_id
    mgr._user_conns[uid] = {conn}

    # Exhaust the bucket first
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 0.0
        for _ in range(3):
            await mgr.dispatch_to_user(uid, {"type": "record_update"})
        # Now send 5 notifications
        for i in range(5):
            await mgr.dispatch_to_user(uid, {"type": "notification", "n": i})

    notifications = [m for m in ws.sent if m.get("type") == "notification"]
    assert len(notifications) == 5, (
        f"All 5 notifications must be delivered; got {len(notifications)}"
    )


async def test_resync_hint_sent_only_once_per_breach() -> None:
    """Multiple drops in the same breach window: exactly one resync hint."""
    mgr = ConnectionManager()
    conn, ws = _make_connection(rate=1)
    uid = conn.user_id
    mgr._user_conns[uid] = {conn}

    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 0.0
        # 1 token: first event allowed, next 9 dropped
        for _ in range(10):
            await mgr.dispatch_to_user(uid, {"type": "record_update"})

    resyncs = [m for m in ws.sent if m.get("type") == "resync"]
    assert len(resyncs) == 1, (
        f"Exactly 1 resync must be sent per breach window; got {len(resyncs)}"
    )


async def test_bucket_recovers_after_resync() -> None:
    """After bucket recovers, the next breach produces a fresh resync hint."""
    mgr = ConnectionManager()
    conn, ws = _make_connection(rate=1)
    uid = conn.user_id
    mgr._user_conns[uid] = {conn}

    # Breach 1: exhaust at t=0
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 0.0
        await mgr.dispatch_to_user(uid, {"type": "record_update"})  # consumed
        await mgr.dispatch_to_user(uid, {"type": "record_update"})  # dropped, resync

    # Recover: let 2 seconds pass so bucket refills
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 2.0
        conn._bucket._last_refill = 0.0  # so elapsed = 2 s
        await mgr.dispatch_to_user(uid, {"type": "record_update"})  # consumed (recovered)

    # Breach 2: exhaust again at t=2
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 2.0
        # Force bucket back to empty by resetting tokens
        conn._bucket._tokens = 0.0
        await mgr.dispatch_to_user(uid, {"type": "record_update"})  # dropped, new resync

    resyncs = [m for m in ws.sent if m.get("type") == "resync"]
    assert len(resyncs) == 2, (
        f"Expected 2 resync hints (one per breach window); got {len(resyncs)}"
    )


# ---------------------------------------------------------------------------
# Ref-counted subscribe/unsubscribe tests
# ---------------------------------------------------------------------------


async def test_ref_counted_subscribe_on_first_connection() -> None:
    """Registering 2 connections for the same user subscribes exactly once."""
    mgr, subscribed, unsubscribed = _make_manager_with_spies()

    uid = uuid.uuid7()
    wsid = uuid.uuid7()
    conn1, _ = _make_connection(user_id=uid, workspace_id=wsid)
    conn2, _ = _make_connection(user_id=uid, workspace_id=wsid)

    await mgr.register(conn1, user_id=uid, workspace_id=wsid)
    await mgr.register(conn2, user_id=uid, workspace_id=wsid)

    user_ch = f"rt:user:{uid}"
    ws_ch = f"rt:ws:{wsid}"

    assert subscribed.count(user_ch) == 1, (
        f"rt:user channel must be subscribed exactly once; got {subscribed}"
    )
    assert subscribed.count(ws_ch) == 1, (
        f"rt:ws channel must be subscribed exactly once; got {subscribed}"
    )
    assert unsubscribed == [], "No unsubscribes expected while connections are live"


async def test_ref_counted_unsubscribe_on_last_connection() -> None:
    """Unregistering the last connection for a channel calls unsubscribe once."""
    mgr, subscribed, unsubscribed = _make_manager_with_spies()

    uid = uuid.uuid7()
    wsid = uuid.uuid7()
    conn1, _ = _make_connection(user_id=uid, workspace_id=wsid)
    conn2, _ = _make_connection(user_id=uid, workspace_id=wsid)

    await mgr.register(conn1, user_id=uid, workspace_id=wsid)
    await mgr.register(conn2, user_id=uid, workspace_id=wsid)

    user_ch = f"rt:user:{uid}"
    ws_ch = f"rt:ws:{wsid}"

    # Unregister first connection — should NOT unsubscribe yet (refcount 2→1)
    await mgr.unregister(conn1)
    assert unsubscribed == [], (
        "Unsubscribe must not fire until the last connection is removed"
    )

    # Unregister last connection — should unsubscribe now (refcount 1→0)
    await mgr.unregister(conn2)
    assert unsubscribed.count(user_ch) == 1, (
        f"rt:user channel must be unsubscribed exactly once; got {unsubscribed}"
    )
    assert unsubscribed.count(ws_ch) == 1, (
        f"rt:ws channel must be unsubscribed exactly once; got {unsubscribed}"
    )


# ---------------------------------------------------------------------------
# Dispatch targeting tests
# ---------------------------------------------------------------------------


async def test_dispatch_to_user_delivers_to_correct_user() -> None:
    """dispatch_to_user sends only to connections for the targeted user."""
    mgr = ConnectionManager()

    uid_a = uuid.uuid7()
    uid_b = uuid.uuid7()
    wsid = uuid.uuid7()

    conn_a, ws_a = _make_connection(user_id=uid_a, workspace_id=wsid)
    conn_b, ws_b = _make_connection(user_id=uid_b, workspace_id=wsid)
    mgr._user_conns[uid_a] = {conn_a}
    mgr._user_conns[uid_b] = {conn_b}

    await mgr.dispatch_to_user(uid_a, {"type": "notification", "msg": "hello"})

    assert len(ws_a.sent) == 1
    assert ws_b.sent == [], "Payload must not be delivered to the wrong user"


async def test_dispatch_to_workspace_delivers_to_all_workspace_connections() -> None:
    """dispatch_to_workspace fans out to every connection in the workspace."""
    mgr = ConnectionManager()

    wsid = uuid.uuid7()
    conn1, ws1 = _make_connection(workspace_id=wsid)
    conn2, ws2 = _make_connection(workspace_id=wsid)
    mgr._ws_conns[wsid] = {conn1, conn2}

    await mgr.dispatch_to_workspace(wsid, {"type": "notification", "event": "x"})

    assert len(ws1.sent) == 1
    assert len(ws2.sent) == 1


# ---------------------------------------------------------------------------
# Token bucket unit tests
# ---------------------------------------------------------------------------


def test_token_bucket_refills_over_time() -> None:
    """_TokenBucket refills tokens proportionally to elapsed time."""
    bucket = _TokenBucket(rate=10.0)
    # Drain completely
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 0.0
        bucket._last_refill = 0.0
        bucket._tokens = 0.0

        # After 0.5 s at rate=10, bucket should have 5 tokens
        mock_time.monotonic.return_value = 0.5
        allowed_count = sum(1 for _ in range(10) if bucket.consume())

    assert allowed_count == 5, f"Expected 5 tokens refilled, got {allowed_count}"


def test_token_bucket_resync_cleared_on_recovery() -> None:
    """resync_sent flag resets when the bucket successfully delivers a message."""
    bucket = _TokenBucket(rate=1.0)
    with patch("app.modules.realtime.manager.time") as mock_time:
        mock_time.monotonic.return_value = 0.0
        bucket._last_refill = 0.0

        bucket.consume()  # consume the 1 token
        bucket.resync_sent = True  # simulate a hint was sent

        # Advance time so 1 token refills
        mock_time.monotonic.return_value = 1.0
        result = bucket.consume()

    assert result is True
    assert bucket.resync_sent is False, (
        "resync_sent must be cleared when the bucket recovers"
    )
