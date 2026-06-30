"""Single-use, short-lived tickets that authenticate realtime WebSocket connections.

Browsers cannot attach an ``Authorization`` header to a WebSocket handshake, so
the client first calls ``POST /api/internal/realtime/ticket`` (authenticated the
normal way) to mint a ticket, then opens ``WS /api/internal/ws?ticket=<token>``.

Tickets are stored in Redis as a string key with a TTL of
``settings.realtime_ticket_ttl_seconds`` (default 30 s).  Redemption uses
``GETDEL`` so a ticket can be redeemed **at most once** (single-use guarantee);
a replayed ticket resolves to ``None``.
"""

from __future__ import annotations

import json
import secrets
import uuid

from redis.asyncio import Redis

from app.core.config import get_settings

_TICKET_PREFIX = "rt:ticket:"


def _key(token: str) -> str:
    return f"{_TICKET_PREFIX}{token}"


async def issue_ticket(
    redis: Redis,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> str:
    """Mint a single-use ticket bound to *user_id* / *workspace_id*.

    Returns the opaque token the client passes as ``?ticket=`` on the WS handshake.
    """
    token = secrets.token_urlsafe(32)
    payload = json.dumps(
        {
            "user_id": str(user_id),
            "org_id": str(org_id),
            "workspace_id": str(workspace_id),
        }
    )
    ttl = get_settings().realtime_ticket_ttl_seconds
    await redis.set(_key(token), payload, ex=ttl)
    return token


async def redeem_ticket(redis: Redis, token: str) -> dict | None:
    """Atomically consume *token*, returning its payload or ``None``.

    Uses ``GETDEL`` so the ticket is destroyed on first use — a replayed or
    expired ticket returns ``None``.  The returned dict has ``user_id``,
    ``org_id`` and ``workspace_id`` as :class:`uuid.UUID`.
    """
    if not token:
        return None
    raw = await redis.getdel(_key(token))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return {
            "user_id": uuid.UUID(data["user_id"]),
            "org_id": uuid.UUID(data["org_id"]),
            "workspace_id": uuid.UUID(data["workspace_id"]),
        }
    except (ValueError, TypeError, KeyError):
        return None
