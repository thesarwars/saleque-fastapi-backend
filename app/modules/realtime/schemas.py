"""Pydantic schemas for the realtime module (EPIC-26 / STORY-069)."""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, ConfigDict

# ---------------------------------------------------------------------------
# Web Push subscription
# ---------------------------------------------------------------------------


class PushSubscribeIn(BaseModel):
    """Flat browser PushSubscription shape for the subscribe endpoint.

    Browsers expose: { endpoint, keys: { p256dh, auth } }.
    The API layer accepts this flat form; the endpoint handler may also
    accept the nested keys sub-object and flatten before passing here.
    """

    endpoint: str
    p256dh: str
    auth: str
    user_agent: str | None = None


class PushUnsubscribeIn(BaseModel):
    """Body for unsubscribing a browser endpoint from Web Push."""

    endpoint: str


class PushSubscriptionOut(BaseModel):
    """Public representation of a web_push_subscriptions row."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    endpoint: str
    user_agent: str | None
    last_used_at: datetime.datetime | None
    created_at: datetime.datetime


# ---------------------------------------------------------------------------
# Realtime ticket (short-lived SSE/WebSocket auth token)
# ---------------------------------------------------------------------------


class RealtimeTicketOut(BaseModel):
    """A short-lived signed ticket used to authenticate SSE / WebSocket connections."""

    ticket: str


# ---------------------------------------------------------------------------
# VAPID public key (returned to the browser so it can subscribe)
# ---------------------------------------------------------------------------


class VapidPublicKeyOut(BaseModel):
    """The server's VAPID public key in URL-safe base64 format."""

    public_key: str
