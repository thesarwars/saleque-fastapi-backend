"""ORM models for the calendar module — EPIC-19, STORY-072.

Two tables with DIFFERENT scoping (see migration 030_epic19_calendar for the
full design rationale and the matching RLS policies):

``CalendarConnection`` (``calendar_connections``)
    USER-scoped-global. One Google Calendar OAuth connection per user; no
    ``organization_id`` / ``workspace_id``.

``CalendarEventSync`` (``calendar_events_sync``)
    WORKSPACE-scoped. Maps a workspace task to the Google Calendar event
    created for it on the assignee's calendar.

Modular-monolith boundary
--------------------------
Neither model imports ``app.modules.task.models`` or declares an ORM
``relationship()`` to another module's model. ``task_id`` / ``user_id`` on
``CalendarEventSync`` are plain UUID columns; the migration adds DB-level
foreign keys for referential integrity, but there is no ORM-level join —
cross-module data access goes through the owning module's service layer.

RLS itself is NOT declared here (SQLAlchemy has no first-class RLS
construct) — it lives entirely in the migration.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import UUIDPrimaryKey


class CalendarConnection(Base, UUIDPrimaryKey):
    """A user's OAuth connection to a calendar provider (Google Calendar).

    Columns
    -------
    id                      uuid7 PK (via UUIDPrimaryKey mixin)
    user_id                 owning user (FK users.id ON DELETE CASCADE)
    provider                calendar provider identifier, e.g. 'google_calendar'
    scopes                  space-separated OAuth scopes granted (nullable)
    access_token_encrypted  Fernet ciphertext of the provider access token (nullable)
    refresh_token_encrypted Fernet ciphertext of the provider refresh token (nullable)
    token_expires_at        access token expiry (nullable until first connect)
    sync_token              Google Calendar Events.list incremental sync token (nullable)
    channel_id              push-notification watch channel id (nullable;
                             webhook path, env-gated off)
    channel_expiration      watch channel expiry (nullable)
    status                  'connected' | 'disconnected' | 'error' — no ORM-level
                             default (see migration's server_default trap note);
                             the repository/service layer always supplies it
    last_error              last error message surfaced to the user (nullable)
    last_synced_at          last successful sync timestamp (nullable)
    created_at / updated_at plain timestamptz columns (NOT the Timestamped
                             mixin — see note below)
    deleted_at              soft-delete timestamp (D4); no purged_at — this
                             is a user-global setting row, not a trash-listed
                             record

    Note on mixins: this table does NOT use the ``Timestamped`` /
    ``SoftDelete`` mixins because those pull in ``purged_at`` (trash-listing
    semantics) which does not apply here — only ``deleted_at`` is needed.
    ``created_at`` / ``updated_at`` are declared explicitly instead, matching
    the exact migration 030 column set.
    """

    __tablename__ = "calendar_connections"
    __table_args__ = (
        CheckConstraint(
            "status IN ('connected', 'disconnected', 'error')",
            name="ck_calendar_connections_status",
        ),
        Index("ix_calendar_connections_user_id", "user_id"),
        Index(
            "uq_calendar_connections_user_provider_active",
            "user_id",
            "provider",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sync_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel_expiration: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # m5 fix — server_default matches migration 030 exactly (mirrors the
    # Timestamped mixin's own column definitions in app/db/mixins.py; not
    # using the mixin itself here — see the module-level docstring above)
    # so `alembic revision --autogenerate` sees no drift against the DB.
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class CalendarEventSync(Base, UUIDPrimaryKey):
    """Maps a workspace task to the Google Calendar event created for it.

    Columns
    -------
    id                 uuid7 PK (via UUIDPrimaryKey mixin)
    organization_id    org scope (workspace-scoped table — R1)
    workspace_id       workspace scope / RLS scope
    user_id            the assignee whose calendar the event lives on
                        (FK users.id ON DELETE CASCADE); plain column, no
                        ORM relationship (modular-monolith boundary)
    task_id            the synced task (FK tasks.id ON DELETE CASCADE);
                        plain column, no ORM relationship to the task module
    google_event_id    the Google Calendar event id once created (nullable
                        until the outbound sync succeeds)
    etag                Google Calendar event ETag, used for conflict/most-
                        recent-wins comparisons (nullable)
    last_synced_hash    hash of the last-synced task fields, used to skip
                        no-op outbound syncs (nullable)
    status              'pending' | 'synced' | 'error' — no ORM-level
                        default (see migration's server_default trap note)
    created_at / updated_at  plain timestamptz columns (see note on
                        CalendarConnection above — same reasoning)
    deleted_at          soft-delete timestamp (D4) — unmapping never
                        row-deletes; frees the partial unique slot for
                        re-mapping
    """

    __tablename__ = "calendar_events_sync"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'synced', 'error')",
            name="ck_calendar_events_sync_status",
        ),
        Index("ix_calendar_events_sync_ws_user", "workspace_id", "user_id"),
        Index(
            "uq_calendar_events_sync_task_user_active",
            "task_id",
            "user_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    google_event_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    # m5 fix — server_default matches migration 030 exactly (see the same
    # note on CalendarConnection above).
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
