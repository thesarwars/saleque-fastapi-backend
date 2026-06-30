"""In-memory WebSocket connection manager for EPIC-26 realtime (T4).

Design — manager ↔ broadcaster coordination
-------------------------------------------
The manager is the authoritative source of per-channel **refcounts**.  When a
channel's refcount transitions 0 → 1 it calls the optional ``_on_subscribe``
callback (registered by the Broadcaster during startup).  When the refcount
transitions 1 → 0 it calls ``_on_unsubscribe``.

This keeps the manager fully standalone and testable without a real broadcaster;
callbacks default to ``None`` (no-op).  The broadcaster simply registers two
async callbacks on startup and the manager drives Redis subscription lifecycle
without knowing about pubsub internals.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from app.core.config import get_settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Token bucket — per-connection rate-limiter for record_update events
# ---------------------------------------------------------------------------


class _TokenBucket:
    """Single-capacity token bucket for per-connection rate limiting.

    The bucket starts full at *rate* tokens.  ``consume()`` refills
    proportionally to elapsed wall time (capped at *rate*) then deducts one
    token.

    ``resync_sent`` tracks whether a ``{"type": "resync"}`` hint has already
    been dispatched for the current breach window.  It resets to ``False`` the
    moment the bucket recovers (first successful ``consume()`` after exhaustion).
    """

    __slots__ = ("_rate", "_tokens", "_last_refill", "resync_sent")

    def __init__(self, rate: float) -> None:
        self._rate: float = rate
        self._tokens: float = rate
        self._last_refill: float = time.monotonic()
        self.resync_sent: bool = False

    def _refill(self) -> None:
        now = time.monotonic()
        # A refill only ever *adds* tokens.  Clamp elapsed at 0 so a clock that
        # appears to move backwards (e.g. a frozen test clock, or monotonic
        # weirdness) can never drain the bucket below its current level.
        elapsed = max(0.0, now - self._last_refill)
        self._tokens = min(self._rate, self._tokens + elapsed * self._rate)
        self._last_refill = now

    def consume(self) -> bool:
        """Consume one token.

        Returns ``True`` (delivery allowed) or ``False`` (rate-limited, delivery
        must be dropped).  On the first successful call after a breach the
        ``resync_sent`` guard is cleared so the next breach can emit a fresh hint.
        """
        self._refill()
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            self.resync_sent = False  # bucket recovered — allow next resync hint
            return True
        return False


# ---------------------------------------------------------------------------
# Connection — wraps a single WebSocket + per-connection state
# ---------------------------------------------------------------------------


@dataclass(eq=False)
class Connection:
    """A single WebSocket session together with its per-connection state.

    ``eq=False`` keeps object-identity equality so instances are hashable and
    can be stored in ``set[Connection]``.

    ``user_id`` and ``workspace_id`` are stored on the Connection so that
    :meth:`ConnectionManager.unregister` can find the correct registries without
    an O(n) scan.
    """

    websocket: WebSocket
    user_id: uuid.UUID
    workspace_id: uuid.UUID
    _bucket: _TokenBucket = field(init=False)

    def __post_init__(self) -> None:
        rate = float(get_settings().realtime_rate_limit_per_sec)
        self._bucket = _TokenBucket(rate)


# ---------------------------------------------------------------------------
# ConnectionManager
# ---------------------------------------------------------------------------

SubscribeCallback = Callable[[str], Awaitable[None]]


class ConnectionManager:
    """Tracks live WebSocket connections per user and per workspace.

    Refcount-driven Redis subscription
    -----------------------------------
    * ``_refcounts[channel]`` is the number of local connections that need the
      channel.
    * First connection on a channel (0 → 1): ``_on_subscribe(channel)`` is called
      so the broadcaster subscribes to that Redis pub/sub channel.
    * Last connection leaves a channel (1 → 0): ``_on_unsubscribe(channel)`` is
      called so the broadcaster unsubscribes.
    * Both callbacks are optional (``None`` = no-op), making the manager fully
      usable without a running broadcaster (tests, unit isolation).

    Rate limiting
    -------------
    Only ``record_update`` events are subject to rate limiting.
    ``notification`` events are ALWAYS delivered.

    Per-connection token buckets enforce ``settings.realtime_rate_limit_per_sec``
    messages/second.  On breach the event is dropped; if no resync hint has been
    sent yet for this breach window, a single ``{"type": "resync"}`` hint is
    emitted and further hints are suppressed until the bucket recovers.
    """

    def __init__(self) -> None:
        self._user_conns: dict[uuid.UUID, set[Connection]] = {}
        self._ws_conns: dict[uuid.UUID, set[Connection]] = {}
        self._refcounts: dict[str, int] = {}
        # Callbacks wired by Broadcaster.start(); cleared on Broadcaster.stop()
        self._on_subscribe: SubscribeCallback | None = None
        self._on_unsubscribe: SubscribeCallback | None = None

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    async def register(
        self,
        connection: Connection,
        *,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> None:
        """Register *connection* and ensure the corresponding Redis channels are
        subscribed (ref-counted)."""
        self._user_conns.setdefault(user_id, set()).add(connection)
        self._ws_conns.setdefault(workspace_id, set()).add(connection)
        await self._ensure_subscribed(f"rt:user:{user_id}")
        await self._ensure_subscribed(f"rt:ws:{workspace_id}")

    async def unregister(self, connection: Connection) -> None:
        """Unregister *connection* and release its Redis channels when no longer
        needed (ref-counted)."""
        uid = connection.user_id
        wsid = connection.workspace_id
        if uid in self._user_conns:
            self._user_conns[uid].discard(connection)
            if not self._user_conns[uid]:
                del self._user_conns[uid]
        if wsid in self._ws_conns:
            self._ws_conns[wsid].discard(connection)
            if not self._ws_conns[wsid]:
                del self._ws_conns[wsid]
        await self._release(f"rt:user:{uid}")
        await self._release(f"rt:ws:{wsid}")

    # ------------------------------------------------------------------
    # Refcount helpers
    # ------------------------------------------------------------------

    async def _ensure_subscribed(self, channel: str) -> None:
        """Increment refcount for *channel*; fire subscribe callback on first use."""
        prev = self._refcounts.get(channel, 0)
        self._refcounts[channel] = prev + 1
        if prev == 0 and self._on_subscribe is not None:
            await self._on_subscribe(channel)

    async def _release(self, channel: str) -> None:
        """Decrement refcount for *channel*; fire unsubscribe callback when last
        connection leaves."""
        count = self._refcounts.get(channel, 0)
        if count <= 1:
            self._refcounts.pop(channel, None)
            if self._on_unsubscribe is not None:
                await self._on_unsubscribe(channel)
        else:
            self._refcounts[channel] = count - 1

    # ------------------------------------------------------------------
    # Rate-limit API (public for tests and external callers)
    # ------------------------------------------------------------------

    def allow_record_update(self, connection: Connection) -> bool:
        """Return ``True`` iff a record_update event may be sent to *connection*.

        Delegates to the per-connection token bucket.  Callers should also check
        ``connection._bucket.resync_sent`` to decide whether to emit a resync
        hint (this class handles that internally in :meth:`_deliver`).
        """
        return connection._bucket.consume()

    # ------------------------------------------------------------------
    # Send helpers
    # ------------------------------------------------------------------

    async def send_json(self, connection: Connection, payload: dict[str, Any]) -> None:
        """Send *payload* as JSON to *connection*.

        Closed/disconnecting sockets raise various exceptions from Starlette;
        all are swallowed here so a single broken connection never stops fan-out
        to other connections.
        """
        try:
            await connection.websocket.send_json(payload)
        except Exception:
            logger.debug("send_json: swallowed error (connection likely closed)")

    # ------------------------------------------------------------------
    # Fan-out
    # ------------------------------------------------------------------

    async def dispatch_to_user(
        self, user_id: uuid.UUID, payload: dict[str, Any]
    ) -> None:
        """Fan *payload* out to every local connection for *user_id*.

        Rate limiting is applied only when ``payload["type"] == "record_update"``.
        ``notification`` payloads are always delivered.
        """
        is_record_update = payload.get("type") == "record_update"
        for conn in list(self._user_conns.get(user_id, ())):
            await self._deliver(conn, payload, rate_check=is_record_update)

    async def dispatch_to_workspace(
        self, workspace_id: uuid.UUID, payload: dict[str, Any]
    ) -> None:
        """Fan *payload* out to every local connection for *workspace_id*.

        Rate limiting is applied only when ``payload["type"] == "record_update"``.
        ``notification`` payloads are always delivered.
        """
        is_record_update = payload.get("type") == "record_update"
        for conn in list(self._ws_conns.get(workspace_id, ())):
            await self._deliver(conn, payload, rate_check=is_record_update)

    async def _deliver(
        self,
        conn: Connection,
        payload: dict[str, Any],
        *,
        rate_check: bool,
    ) -> None:
        if rate_check and not self.allow_record_update(conn):
            # First breach in this window: send exactly one resync hint.
            if not conn._bucket.resync_sent:
                conn._bucket.resync_sent = True
                await self.send_json(conn, {"type": "resync"})
            return
        await self.send_json(conn, payload)


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

manager = ConnectionManager()
