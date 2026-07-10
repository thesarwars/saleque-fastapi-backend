"""ORM models for the notification module."""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import UUIDPrimaryKey


class Notification(Base, UUIDPrimaryKey):
    """Per-recipient notification record.

    One row per delivery target per event. Does NOT use the Timestamped mixin
    because the schema has only created_at (no updated_at) and uses that for
    ordering. deleted_at is intentionally absent — it would break RLS filtering
    on dedup_key.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_user_read_created", "user_id", "read_at", "created_at"),
        Index("ix_notifications_ws_kind_created", "workspace_id", "event_kind", "created_at"),
        UniqueConstraint("dedup_key", name="uq_notifications_dedup_key"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id"),
        nullable=False,
    )
    event_kind: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    channels: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    deep_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False)
    read_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dismissed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class NotificationPreference(Base, UUIDPrimaryKey):
    """Per-user per-event channel preferences and quiet-hours settings.

    Uses both created_at and updated_at (matches the schema), so uses Timestamped-
    style columns declared inline (the Timestamped mixin also adds updated_at which
    is correct here).
    """

    __tablename__ = "notification_preferences"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "event_kind", name="uq_notification_preferences_user_event"
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_kind: Mapped[str] = mapped_column(Text, nullable=False)
    in_app: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    email: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    sms: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    push: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    quiet_hours_start: Mapped[datetime.time | None] = mapped_column(Time, nullable=True)
    quiet_hours_end: Mapped[datetime.time | None] = mapped_column(Time, nullable=True)
    timezone: Mapped[str] = mapped_column(
        Text, nullable=False, default="UTC", server_default="'UTC'"
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
