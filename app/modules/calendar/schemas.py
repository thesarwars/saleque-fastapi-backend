"""Pydantic schemas for the calendar module — EPIC-19, STORY-072.

All schemas use Pydantic v2 style (``ConfigDict``). Token columns
(``access_token_encrypted`` / ``refresh_token_encrypted``) are deliberately
NEVER exposed on any response schema here — only non-secret connection
metadata is ever serialised back to the client.
"""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, ConfigDict


class CalendarConnectionRead(BaseModel):
    """Public representation of a ``calendar_connections`` row.

    Never includes ``access_token_encrypted`` / ``refresh_token_encrypted`` —
    those are decrypted in-memory only, on the sync worker's write path
    (T8/T9/T10), and never serialised to a client response.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider: str
    status: str
    scopes: str | None = None
    token_expires_at: datetime.datetime | None = None
    last_error: str | None = None
    last_synced_at: datetime.datetime | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime


class CalendarStatusResponse(BaseModel):
    """Response for ``GET /api/internal/calendar/status``.

    ``connected`` is a convenience boolean derived from ``status ==
    'connected'`` so the frontend does not need to know the full status
    enum to render the primary connect/disconnect toggle.
    """

    connected: bool
    provider: str | None = None
    status: str | None = None
    last_synced_at: datetime.datetime | None = None
    last_error: str | None = None


class CalendarConnectStartResponse(BaseModel):
    """Response for ``POST /api/internal/calendar/google/connect``.

    ``auth_url`` is the Google OAuth consent-screen URL the frontend
    redirects the browser to (mirrors ``ConnectResponse`` in the
    integration module).
    """

    auth_url: str


class CalendarAdminSyncResponse(BaseModel):
    """Response for ``POST /api/internal/calendar/jobs/sync`` (T11).

    Enqueue-only — these counts describe what was scheduled, never whether
    the underlying Celery jobs have finished (the endpoint returns 202
    immediately after enqueuing).
    """

    status: str = "enqueued"
    inbound_poll_enqueued: bool
    outbound_reconcile_enqueued: int
