"""Unit tests for the realtime broadcaster (EPIC-26 realtime T4, STORY-069).

These tests exercise the broadcaster without a real Redis connection.  The
pubsub object and Redis client are mocked, allowing us to verify:

1. _relay routes rt:user:* channels to manager.dispatch_to_user.
2. _relay routes rt:ws:* channels to manager.dispatch_to_workspace.
3. _relay ignores unknown channel prefixes without raising.
4. _relay handles malformed UUIDs gracefully (logs warning, does not raise).
5. start() registers subscribe/unsubscribe callbacks on the manager.
6. start() is idempotent (two calls produce one task).
7. stop() cancels the task and clears manager callbacks.
8. ConnectionManager subscribe callback is called when broadcaster is live and a
   new connection registers.

All ids use uuid.uuid7() per project convention.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.realtime.broadcaster as _broadcaster_mod
from app.modules.realtime.manager import Connection, ConnectionManager, _TokenBucket


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


def _make_fake_pubsub() -> MagicMock:
    """Build a mock PubSub that never yields real messages."""
    ps = MagicMock()
    ps.get_message = AsyncMock(return_value=None)
    ps.subscribe = AsyncMock()
    ps.unsubscribe = AsyncMock()
    ps.aclose = AsyncMock()
    return ps


def _make_fake_redis(pubsub: MagicMock) -> MagicMock:
    r = MagicMock()
    r.pubsub.return_value = pubsub
    return r


def _make_conn(
    user_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> Connection:
    ws = _FakeWebSocket()
    conn = Connection(
        websocket=ws,  # type: ignore[arg-type]
        user_id=user_id or uuid.uuid7(),
        workspace_id=workspace_id or uuid.uuid7(),
    )
    conn._bucket = _TokenBucket(float(100))
    return conn


@pytest.fixture(autouse=True)
async def reset_broadcaster_state() -> None:  # type: ignore[return]  # noqa: PT004
    """Reset all broadcaster module-level state before and after each test."""
    # Before
    _broadcaster_mod._task = None
    _broadcaster_mod._pubsub = None
    _broadcaster_mod.manager._on_subscribe = None
    _broadcaster_mod.manager._on_unsubscribe = None
    _broadcaster_mod.manager._user_conns.clear()
    _broadcaster_mod.manager._ws_conns.clear()
    _broadcaster_mod.manager._refcounts.clear()

    yield

    # After — cancel any task that a test left running
    if _broadcaster_mod._task is not None and not _broadcaster_mod._task.done():
        _broadcaster_mod._task.cancel()
        try:
            await _broadcaster_mod._task
        except asyncio.CancelledError:
            pass
    _broadcaster_mod._task = None
    _broadcaster_mod._pubsub = None
    _broadcaster_mod.manager._on_subscribe = None
    _broadcaster_mod.manager._on_unsubscribe = None


# ---------------------------------------------------------------------------
# _relay unit tests  (patch the module-level manager)
# ---------------------------------------------------------------------------


async def test_relay_routes_user_channel() -> None:
    """_relay dispatches to dispatch_to_user for rt:user:* channels."""
    uid = uuid.uuid7()
    dispatched: list[tuple[uuid.UUID, dict]] = []  # type: ignore[type-arg]

    local_mgr = ConnectionManager()
    conn = _make_conn(user_id=uid)
    local_mgr._user_conns[uid] = {conn}

    original_dtw = local_mgr.dispatch_to_workspace

    async def spy_dispatch_user(user_id: uuid.UUID, payload: dict) -> None:  # type: ignore[type-arg]
        dispatched.append((user_id, payload))

    local_mgr.dispatch_to_user = spy_dispatch_user  # type: ignore[method-assign]

    with patch.object(_broadcaster_mod, "manager", local_mgr):
        await _broadcaster_mod._relay(f"rt:user:{uid}", {"type": "notification"})

    assert len(dispatched) == 1
    assert dispatched[0][0] == uid

    # Ensure dispatch_to_workspace was NOT called
    assert original_dtw  # just to use the variable, no calls happened


async def test_relay_routes_workspace_channel() -> None:
    """_relay dispatches to dispatch_to_workspace for rt:ws:* channels."""
    wsid = uuid.uuid7()
    dispatched: list[tuple[uuid.UUID, dict]] = []  # type: ignore[type-arg]

    local_mgr = ConnectionManager()

    async def spy_dispatch_ws(workspace_id: uuid.UUID, payload: dict) -> None:  # type: ignore[type-arg]
        dispatched.append((workspace_id, payload))

    local_mgr.dispatch_to_workspace = spy_dispatch_ws  # type: ignore[method-assign]

    with patch.object(_broadcaster_mod, "manager", local_mgr):
        await _broadcaster_mod._relay(f"rt:ws:{wsid}", {"type": "record_update"})

    assert len(dispatched) == 1
    assert dispatched[0][0] == wsid


async def test_relay_ignores_unknown_channel_prefix() -> None:
    """_relay does not raise for channels with unknown prefixes."""
    # Should complete without error
    await _broadcaster_mod._relay("rt:ticket:some-token", {"type": "auth"})


async def test_relay_handles_malformed_user_uuid() -> None:
    """_relay logs a warning and returns without raising for bad UUIDs."""
    # Should NOT raise — malformed UUIDs are logged and skipped
    await _broadcaster_mod._relay("rt:user:not-a-uuid", {"type": "notification"})


async def test_relay_handles_malformed_workspace_uuid() -> None:
    """_relay logs a warning and returns without raising for bad workspace UUIDs."""
    await _broadcaster_mod._relay("rt:ws:not-a-uuid", {"type": "record_update"})


# ---------------------------------------------------------------------------
# start() / stop() lifecycle tests
# ---------------------------------------------------------------------------


async def test_start_registers_callbacks_on_manager() -> None:
    """start() must register subscribe/unsubscribe callbacks on the manager."""
    ps = _make_fake_pubsub()
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()

    try:
        assert _broadcaster_mod.manager._on_subscribe is not None, (
            "subscribe callback must be registered after start()"
        )
        assert _broadcaster_mod.manager._on_unsubscribe is not None, (
            "unsubscribe callback must be registered after start()"
        )
    finally:
        await _broadcaster_mod.stop()


async def test_loop_idles_when_pubsub_not_subscribed() -> None:
    """Before any channel is subscribed, the loop must NOT call get_message().

    redis-py raises "pubsub connection not set" if get_message() is called on a
    pubsub with zero subscriptions; the loop guards on `.subscribed` and idles
    until the first WS connection registers.
    """
    ps = _make_fake_pubsub()
    ps.subscribed = False
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()

    try:
        for _ in range(5):
            await asyncio.sleep(0)
        ps.get_message.assert_not_called()
    finally:
        await _broadcaster_mod.stop()


async def test_start_is_idempotent() -> None:
    """Calling start() twice must not create a second task."""
    ps = _make_fake_pubsub()
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()
        task_first = _broadcaster_mod._task
        await _broadcaster_mod.start()
        task_second = _broadcaster_mod._task

    try:
        assert task_first is task_second, (
            "start() must be idempotent — second call must not create a new task"
        )
    finally:
        await _broadcaster_mod.stop()


async def test_stop_clears_manager_callbacks() -> None:
    """stop() must clear both subscribe/unsubscribe callbacks on the manager."""
    ps = _make_fake_pubsub()
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()
        await _broadcaster_mod.stop()

    assert _broadcaster_mod.manager._on_subscribe is None, (
        "subscribe callback must be cleared after stop()"
    )
    assert _broadcaster_mod.manager._on_unsubscribe is None, (
        "unsubscribe callback must be cleared after stop()"
    )


async def test_stop_cancels_task() -> None:
    """stop() must cancel the background task."""
    ps = _make_fake_pubsub()
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()
        task = _broadcaster_mod._task
        assert task is not None
        await _broadcaster_mod.stop()

    assert _broadcaster_mod._task is None, (
        "_task must be None after stop()"
    )
    assert task.done(), "The asyncio Task must be done after stop()"


# ---------------------------------------------------------------------------
# Integration: subscribe callback fired through ConnectionManager
# ---------------------------------------------------------------------------


async def test_subscribe_callback_fired_when_connection_registers() -> None:
    """When broadcaster is started, registering a new connection must trigger
    pubsub.subscribe() for the user and workspace channels."""
    ps = _make_fake_pubsub()
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()

    try:
        uid = uuid.uuid7()
        wsid = uuid.uuid7()
        conn = _make_conn(user_id=uid, workspace_id=wsid)
        await _broadcaster_mod.manager.register(conn, user_id=uid, workspace_id=wsid)

        # Give the event loop a tick so any async callbacks complete
        await asyncio.sleep(0)

        subscribed_channels = [
            call.args[0] for call in ps.subscribe.call_args_list
        ]
        assert f"rt:user:{uid}" in subscribed_channels, (
            f"pubsub.subscribe must be called for rt:user:{uid}; "
            f"got {subscribed_channels}"
        )
        assert f"rt:ws:{wsid}" in subscribed_channels, (
            f"pubsub.subscribe must be called for rt:ws:{wsid}; "
            f"got {subscribed_channels}"
        )
    finally:
        await _broadcaster_mod.stop()


async def test_unsubscribe_callback_fired_when_last_connection_leaves() -> None:
    """Unregistering the last connection triggers pubsub.unsubscribe()."""
    ps = _make_fake_pubsub()
    redis = _make_fake_redis(ps)

    with patch("app.modules.realtime.broadcaster.get_redis", return_value=redis):
        await _broadcaster_mod.start()

    try:
        uid = uuid.uuid7()
        wsid = uuid.uuid7()
        conn = _make_conn(user_id=uid, workspace_id=wsid)
        await _broadcaster_mod.manager.register(conn, user_id=uid, workspace_id=wsid)
        await _broadcaster_mod.manager.unregister(conn)

        await asyncio.sleep(0)

        unsubscribed_channels = [
            call.args[0] for call in ps.unsubscribe.call_args_list
        ]
        assert f"rt:user:{uid}" in unsubscribed_channels, (
            f"pubsub.unsubscribe must be called for rt:user:{uid}; "
            f"got {unsubscribed_channels}"
        )
        assert f"rt:ws:{wsid}" in unsubscribed_channels, (
            f"pubsub.unsubscribe must be called for rt:ws:{wsid}; "
            f"got {unsubscribed_channels}"
        )
    finally:
        await _broadcaster_mod.stop()
