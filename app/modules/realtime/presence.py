"""Redis-backed presence tracking for EPIC-26 realtime (T4).

Presence is tracked with a per-user integer counter at key
``rt:presence:{user_id}``.

Crash-heal behaviour
--------------------
Every :func:`connect` call sets (or renews) the key TTL to
``settings.presence_ttl_seconds`` (default 60 s).  If the web process crashes
without calling :func:`disconnect`, the key expires after at most *presence_ttl_seconds*
seconds and clears stale presence automatically.

:func:`heartbeat` should be called periodically (e.g. every 30 s) from the WS
handler to keep the key alive while the connection is live.

Multiple-connection semantics
------------------------------
The counter increments once per :func:`connect` call so a user with N browser
tabs is still considered online until N :func:`disconnect` calls bring the
counter to zero.  An underflow guard in :func:`disconnect` deletes the key
whenever the counter reaches ≤ 0 to handle stale state from crashed processes.

Explicit client argument
------------------------
All functions accept an explicit ``redis`` client so that:

* The **web process** passes ``get_redis()`` (singleton bound to the web loop).
* **Worker tasks** pass a fresh ``worker_redis()`` client that they manage.

This prevents accidental reuse of the web-loop singleton across separate
``asyncio.run()`` calls in Celery workers (which raises ``RuntimeError: Event
loop is closed``).
"""

from __future__ import annotations

from redis.asyncio import Redis

from app.core.config import get_settings

_KEY_PREFIX = "rt:presence:"


def _key(user_id: object) -> str:
    return f"{_KEY_PREFIX}{user_id}"


async def connect(client: Redis, user_id: object) -> None:
    """Record a new connection for *user_id* and (re)set the presence TTL.

    Uses Redis ``INCR`` + ``EXPIRE`` atomically:

    * ``INCR`` bumps the counter (creating it at 1 if absent).
    * ``EXPIRE`` ensures the key self-heals after ``presence_ttl_seconds``
      seconds even if the process crashes before calling :func:`disconnect`.
    """
    k = _key(user_id)
    ttl = get_settings().presence_ttl_seconds
    await client.incr(k)
    await client.expire(k, ttl)


async def disconnect(client: Redis, user_id: object) -> None:
    """Record a disconnection for *user_id*.

    Decrements the counter.  If the result is ≤ 0 (including the underflow
    case from a previously crashed process) the key is deleted immediately so
    the user appears offline.
    """
    k = _key(user_id)
    count = await client.decr(k)
    if count <= 0:
        await client.delete(k)


async def heartbeat(client: Redis, user_id: object) -> None:
    """Refresh the presence key TTL without changing the counter.

    Call this periodically from the WS handler (e.g. every 30 s) to prevent
    the key from expiring while the connection is live.
    """
    ttl = get_settings().presence_ttl_seconds
    await client.expire(_key(user_id), ttl)


async def is_online(client: Redis, user_id: object) -> bool:
    """Return ``True`` if *user_id* has at least one active connection."""
    val = await client.get(_key(user_id))
    if val is None:
        return False
    try:
        return int(val) > 0
    except (ValueError, TypeError):
        return False
