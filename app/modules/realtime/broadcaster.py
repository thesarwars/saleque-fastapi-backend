"""Background broadcaster: owns a Redis pub/sub connection and relays messages.

This module runs a single long-lived ``asyncio.Task`` in the **web process**
event loop.  It:

1. Creates a ``redis.asyncio.client.PubSub`` object from the web-process
   singleton (so it shares the same event-loop-bound connection pool).
2. Registers ``_subscribe`` / ``_unsubscribe`` callbacks on the module-level
   :data:`~app.modules.realtime.manager.manager` singleton so that the
   ConnectionManager drives subscription lifecycle via its refcount logic (see
   ``ConnectionManager`` docstring).
3. Polls ``pubsub.get_message(timeout=0.05)`` in a loop.  For each
   ``"message"`` event it resolves the channel to a ``user_id`` or
   ``workspace_id`` and delegates to
   :meth:`~app.modules.realtime.manager.ConnectionManager.dispatch_to_user`
   or :meth:`~app.modules.realtime.manager.ConnectionManager.dispatch_to_workspace`.

Subscription lifecycle
-----------------------
The broadcaster does NOT pre-subscribe to all channels.  Subscriptions are
created dynamically when the first local WS connection for a channel is
registered in the ConnectionManager, and torn down when the last connection
leaves.  This bounds Redis pub/sub channel count to the number of users/workspaces
currently connected to *this* web-process instance.

Idempotency
-----------
:func:`start` is idempotent; calling it while the task is already running is a
no-op.  :func:`stop` cancels the task and closes the pubsub object.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid

from app.core.redis import get_redis
from app.modules.realtime.manager import manager

logger = logging.getLogger(__name__)

# Module-level state (web process only)
_task: asyncio.Task[None] | None = None
_pubsub = None  # redis.asyncio.client.PubSub


# ---------------------------------------------------------------------------
# Callbacks registered with the ConnectionManager
# ---------------------------------------------------------------------------


async def _subscribe(channel: str) -> None:
    """Subscribe the pubsub object to *channel*.

    Called by ConnectionManager when the first local connection needs a channel
    (refcount 0 → 1).
    """
    if _pubsub is not None:
        await _pubsub.subscribe(channel)
        logger.debug("Broadcaster: subscribed to %s", channel)


async def _unsubscribe(channel: str) -> None:
    """Unsubscribe the pubsub object from *channel*.

    Called by ConnectionManager when the last local connection leaves a channel
    (refcount 1 → 0).
    """
    if _pubsub is not None:
        await _pubsub.unsubscribe(channel)
        logger.debug("Broadcaster: unsubscribed from %s", channel)


# ---------------------------------------------------------------------------
# Message relay
# ---------------------------------------------------------------------------


async def _relay(channel: str, data: dict) -> None:  # type: ignore[type-arg]
    """Resolve *channel* to a target and fan *data* out via the manager.

    Supported channel prefixes:
    * ``rt:user:{uuid}``  → :meth:`manager.dispatch_to_user`
    * ``rt:ws:{uuid}``    → :meth:`manager.dispatch_to_workspace`

    Unknown channel prefixes are logged and silently ignored.
    """
    if channel.startswith("rt:user:"):
        raw_id = channel[len("rt:user:"):]
        try:
            user_id = uuid.UUID(raw_id)
        except ValueError:
            logger.warning("Broadcaster: malformed user_id in channel %r", channel)
            return
        await manager.dispatch_to_user(user_id, data)

    elif channel.startswith("rt:ws:"):
        raw_id = channel[len("rt:ws:"):]
        try:
            ws_id = uuid.UUID(raw_id)
        except ValueError:
            logger.warning("Broadcaster: malformed workspace_id in channel %r", channel)
            return
        await manager.dispatch_to_workspace(ws_id, data)

    else:
        logger.debug("Broadcaster: ignoring message on unhandled channel %r", channel)


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------


async def _loop() -> None:
    """Main broadcaster loop: poll pub/sub and relay messages."""
    assert _pubsub is not None, "_loop called before _pubsub was initialised"
    logger.info("Broadcaster: loop started")
    while True:
        try:
            # The pubsub object has no underlying connection until it is
            # subscribed to at least one channel.  Subscriptions are added
            # lazily as WS connections register, so until the first one arrives
            # (and again after the last one leaves) `get_message()` would raise
            # "pubsub connection not set".  Idle until there is something to read.
            if not _pubsub.subscribed:
                await asyncio.sleep(0.1)
                continue
            message = await _pubsub.get_message(
                ignore_subscribe_messages=True, timeout=0.05
            )
            if message is not None and message.get("type") == "message":
                channel: str = message["channel"]
                raw: str = message["data"]
                try:
                    data = json.loads(raw)
                except Exception:
                    logger.warning(
                        "Broadcaster: invalid JSON on channel %r: %r", channel, raw
                    )
                    continue
                await _relay(channel, data)
            # Yield unconditionally so a pubsub client that returns instantly
            # (no message, or a synchronous burst) can never starve the event
            # loop or block task cancellation.
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            logger.info("Broadcaster: loop cancelled")
            raise
        except Exception:
            logger.exception(
                "Broadcaster: unexpected error in loop; retrying in 1 s"
            )
            await asyncio.sleep(1.0)


# ---------------------------------------------------------------------------
# Public lifecycle API (called from app/core/events.py lifespan)
# ---------------------------------------------------------------------------


async def start() -> None:
    """Start the broadcaster background task (idempotent).

    Creates the Redis pubsub object, registers subscribe/unsubscribe callbacks
    on the ConnectionManager, then launches the relay loop as an asyncio Task.

    Safe to call more than once; subsequent calls while the task is running are
    no-ops.
    """
    global _task, _pubsub
    if _task is not None and not _task.done():
        logger.debug("Broadcaster: already running, skipping start()")
        return

    redis = get_redis()
    _pubsub = redis.pubsub()

    # Wire the manager so it calls our subscribe/unsubscribe when refcounts
    # transition across the zero boundary.
    manager._on_subscribe = _subscribe
    manager._on_unsubscribe = _unsubscribe

    _task = asyncio.create_task(_loop(), name="realtime-broadcaster")
    logger.info("Broadcaster: task created")


async def stop() -> None:
    """Cancel the broadcaster task and release pubsub resources.

    Also clears the subscribe/unsubscribe callbacks on the manager so it stops
    trying to delegate to the (now-closed) pubsub.
    """
    global _task, _pubsub

    # Deregister manager callbacks first so no new subscriptions are attempted
    # while we're shutting down.
    manager._on_subscribe = None
    manager._on_unsubscribe = None

    if _task is not None:
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _task
        _task = None

    if _pubsub is not None:
        try:
            await _pubsub.aclose()
        except Exception:
            logger.debug("Broadcaster: error closing pubsub", exc_info=True)
        _pubsub = None

    logger.info("Broadcaster: stopped")
