"""Channel-name helpers and web-process publisher for EPIC-26 realtime (T4).

Channel naming
--------------
* ``rt:user:{user_id}``       — messages for a specific authenticated user.
* ``rt:ws:{workspace_id}``    — messages broadcast to an entire workspace.
* ``rt:ticket:{token}``       — ephemeral ticket channel used during the WS
                                 handshake (STORY-069 auth flow).

Publishing
----------
:func:`publish` uses the web-process Redis singleton (:func:`~app.core.redis.get_redis`)
and MUST only be called from the web process (FastAPI request handlers, etc.).
Worker tasks that need to publish MUST obtain their own client via
:func:`~app.core.redis.worker_redis` to avoid the closed-event-loop error.
"""

from __future__ import annotations

import json

from app.core.redis import get_redis


def user_channel(user_id: object) -> str:
    """Return the Redis pub/sub channel for *user_id*: ``rt:user:{user_id}``."""
    return f"rt:user:{user_id}"


def workspace_channel(workspace_id: object) -> str:
    """Return the Redis pub/sub channel for *workspace_id*: ``rt:ws:{workspace_id}``."""
    return f"rt:ws:{workspace_id}"


def ticket_channel(token: str) -> str:
    """Return the ephemeral ticket channel for *token*: ``rt:ticket:{token}``."""
    return f"rt:ticket:{token}"


async def publish(channel: str, payload: dict, *, client=None) -> None:  # type: ignore[type-arg]
    """Publish *payload* as JSON to *channel*.

    Args:
        channel: A Redis pub/sub channel string (use :func:`user_channel` or
                 :func:`workspace_channel` to construct it).
        payload: A JSON-serialisable dict; the ``"type"`` key should be one of
                 ``"record_update"`` or ``"notification"``.
        client: Optional explicit Redis client.  Defaults to the web-process
                singleton (:func:`~app.core.redis.get_redis`).

    Warning:
        The default client is bound to the **web-application event loop**.
        Never call this from a Celery worker task without passing an explicit
        ``client`` — workers must use a fresh
        :func:`~app.core.redis.worker_redis` client to avoid the
        closed-event-loop error.
    """
    redis = client if client is not None else get_redis()
    await redis.publish(channel, json.dumps(payload))
