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
