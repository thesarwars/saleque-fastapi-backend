"""Pydantic schemas for the notification module."""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, ConfigDict


class NotificationCreate(BaseModel):
    """Input for creating notifications (internal use)."""

    workspace_id: uuid.UUID
    user_id: uuid.UUID
    event_kind: str
    payload: dict
    channels: list[str]
    deep_link: str | None = None
    dedup_key: str


class NotificationOut(BaseModel):
    """Public representation of a notification row."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_kind: str
    payload: dict
    channels: list[str]
    deep_link: str | None
    read_at: datetime.datetime | None
    created_at: datetime.datetime


class UnreadCountOut(BaseModel):
    """Unread notification count."""

    count: int


class NotificationFeedOut(BaseModel):
    """A page of recent notifications."""

    items: list[NotificationOut]


class NotificationPageOut(BaseModel):
    """Cursor-paginated feed of notifications (GET /notifications)."""

    items: list[NotificationOut]
    next_cursor: str | None


class MarkAllReadOut(BaseModel):
    """Result of POST /notifications/read-all."""

    updated: int


# ── Preference matrix (STORY-045) ─────────────────────────────────────────────


class PreferenceOut(BaseModel):
    """Effective per-event-kind channel preference for one user."""

    event_kind: str
    label: str
    in_app: bool
    email: bool
    sms: bool
    push: bool
    quiet_hours_start: datetime.time | None
    quiet_hours_end: datetime.time | None
    timezone: str
    produces_notifications: bool
    push_available: bool = False


class PreferenceMatrixOut(BaseModel):
    """The full preference matrix plus the user-level SMS opt-in flag."""

    items: list[PreferenceOut]
    sms_opt_in: bool


class PreferenceUpdateIn(BaseModel):
    """Partial PATCH of a single event-kind preference.

    All fields optional; only fields explicitly sent are applied (use
    model_dump(exclude_unset=True) so clearing quiet hours to null is
    distinguishable from omitting them).
    """

    in_app: bool | None = None
    email: bool | None = None
    sms: bool | None = None
    push: bool | None = None
    quiet_hours_start: datetime.time | None = None
    quiet_hours_end: datetime.time | None = None
    timezone: str | None = None
