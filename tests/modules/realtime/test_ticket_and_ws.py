"""Ticket service + WebSocket endpoint tests (EPIC-26 / STORY-069).

The ticket tests use a real Redis (``worker_redis()``), exactly like the
presence tests.  The WS tests drive the ASGI app with Starlette's
``TestClient`` (which supports ``websocket_connect``) and seed tickets directly
in Redis so they don't need the full HTTP auth stack.

All ids use ``uuid.uuid7()`` per project convention; the random ticket suffix
uses ``uuid4().hex`` (a non-id random value).
"""

from __future__ import annotations

import json
import uuid

import pytest
import redis as sync_redis
from app.core.config import get_settings
from app.core.redis import worker_redis
from app.main import create_app
from app.modules.realtime import ticket
from app.modules.realtime.manager import manager
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

# ---------------------------------------------------------------------------
# Ticket service (single-use via GETDEL)
# ---------------------------------------------------------------------------


@pytest.mark.integration
async def test_issue_and_redeem_is_single_use() -> None:
    client = worker_redis()
    try:
        uid, oid, wsid = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
        token = await ticket.issue_ticket(
            client, user_id=uid, org_id=oid, workspace_id=wsid
        )

        first = await ticket.redeem_ticket(client, token)
        assert first is not None
        assert first["user_id"] == uid
        assert first["org_id"] == oid
        assert first["workspace_id"] == wsid

        # Second redemption must fail — the ticket is single-use.
        assert await ticket.redeem_ticket(client, token) is None
    finally:
        await client.aclose()


@pytest.mark.integration
async def test_redeem_unknown_or_empty_ticket_returns_none() -> None:
    client = worker_redis()
    try:
        assert await ticket.redeem_ticket(client, "no-such-ticket") is None
        assert await ticket.redeem_ticket(client, "") is None
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ws_client() -> TestClient:  # type: ignore[misc]
    """One context-managed TestClient shared by all WS tests.

    Entering the context runs the app lifespan once, so the realtime broadcaster
    and the ``get_redis()`` singleton bind to a single persistent event loop that
    stays alive for the whole module — mirroring the single-loop uvicorn runtime
    and avoiding the per-test "event loop is closed" artifact of constructing a
    fresh TestClient (and loop) per test.
    """
    with TestClient(create_app()) as client:
        yield client


def _seed_ticket_sync(
    token: str, *, user_id: uuid.UUID, org_id: uuid.UUID, workspace_id: uuid.UUID
) -> None:
    """Write a ticket row directly with a synchronous Redis client.

    Mirrors :func:`ticket.issue_ticket` so the WS test doesn't need the async
    loop or the full HTTP auth stack to mint a ticket.
    """
    settings = get_settings()
    r = sync_redis.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        r.set(
            ticket._key(token),
            json.dumps(
                {
                    "user_id": str(user_id),
                    "org_id": str(org_id),
                    "workspace_id": str(workspace_id),
                }
            ),
            ex=settings.realtime_ticket_ttl_seconds,
        )
    finally:
        r.close()


@pytest.mark.integration
def test_ws_rejects_invalid_ticket(ws_client: TestClient) -> None:
    """An absent/invalid ticket closes the socket with the 4401 code."""
    with (
        pytest.raises(WebSocketDisconnect) as exc,
        ws_client.websocket_connect("/api/internal/ws?ticket=bogus"),
    ):
        pass
    assert exc.value.code == 4401


@pytest.mark.integration
def test_ws_accepts_valid_ticket_sends_ready_and_registers(
    ws_client: TestClient,
) -> None:
    """A valid ticket → accepted, 'ready' envelope sent, connection registered."""
    uid, oid, wsid = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    token = "tok-" + uuid.uuid4().hex
    _seed_ticket_sync(token, user_id=uid, org_id=oid, workspace_id=wsid)

    with ws_client.websocket_connect(f"/api/internal/ws?ticket={token}") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "ready"
        assert "ts" in msg
        # The connection is tracked under both user and workspace registries.
        assert uid in manager._user_conns
        assert wsid in manager._ws_conns


@pytest.mark.integration
def test_ws_ticket_cannot_be_reused(ws_client: TestClient) -> None:
    """The same ticket cannot open a second socket (single-use)."""
    uid, oid, wsid = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    token = "tok-" + uuid.uuid4().hex
    _seed_ticket_sync(token, user_id=uid, org_id=oid, workspace_id=wsid)

    with ws_client.websocket_connect(f"/api/internal/ws?ticket={token}") as ws:
        assert ws.receive_json()["type"] == "ready"

    # Ticket already consumed → second connect is rejected.
    with (
        pytest.raises(WebSocketDisconnect) as exc,
        ws_client.websocket_connect(f"/api/internal/ws?ticket={token}"),
    ):
        pass
    assert exc.value.code == 4401
