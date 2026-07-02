"""Calendar module repositories — EPIC-19, STORY-072 (T7 scaffold).

Two repository classes, one per table, mirroring the module's one-repo-per-
table convention (see ``app.modules.attachment.repository`` /
``app.modules.notification.repository``).

Soft-delete semantics: ``deleted_at IS NULL`` is always applied to queries
that return live rows. Hard-deletes are never performed (no-permanent-
deletes rule).

RLS + explicit filters (R4)
----------------------------
The session-level RLS GUC (``app.user_id`` / ``app.workspace_id``) enforces
tenant/user isolation at the DB layer for normal (non-bypass) sessions.
Background workers (T9/T10) run under ``set_rls_bypass(True)`` because a
single worker session touches BOTH the user-scoped ``calendar_connections``
table and the workspace-scoped ``calendar_events_sync`` + ``tasks`` tables —
bypass disables the RLS policy entirely, so every method here takes its
scoping id(s) (``user_id`` and/or ``workspace_id``) as an explicit parameter
and filters on it. This explicit filter is what actually enforces isolation
under bypass; callers must never omit it.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calendar.models import CalendarConnection, CalendarEventSync

# Where-clause text shared with migration 030's partial unique indexes. Must
# match EXACTLY (Postgres matches ON CONFLICT ... WHERE against the index's
# stored predicate) — do not edit one without the other.
_CONNECTION_ACTIVE_WHERE = text("deleted_at IS NULL")
_EVENT_SYNC_ACTIVE_WHERE = text("deleted_at IS NULL")


class CalendarConnectionRepository:
    """Async SQLAlchemy repository for ``calendar_connections`` rows.

    USER-scoped table (no organization_id/workspace_id) — every read method
    takes ``user_id`` explicitly (R4 defence-in-depth under RLS bypass).
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get_active_connection(
        self,
        *,
        user_id: uuid.UUID,
        provider: str,
    ) -> CalendarConnection | None:
        """Return the live (non-soft-deleted) connection for (user, provider).

        The partial unique index ``uq_calendar_connections_user_provider_active``
        guarantees at most one live row per (user_id, provider) pair.
        """
        result = await self._session.execute(
            select(CalendarConnection).where(
                CalendarConnection.user_id == user_id,
                CalendarConnection.provider == provider,
                CalendarConnection.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(
        self,
        *,
        connection_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> CalendarConnection | None:
        """Return the connection row by id, scoped to *user_id* (defence in depth)."""
        result = await self._session.execute(
            select(CalendarConnection).where(
                CalendarConnection.id == connection_id,
                CalendarConnection.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_connected(self, *, provider: str) -> list[CalendarConnection]:
        """Return every LIVE, ``status='connected'`` connection for *provider*.

        Used by the T10 inbound poll sweep (``CalendarService.poll_inbound``)
        to enumerate every user whose Google Calendar connection is currently
        active. This is a deliberate full-table scan across users — the
        per-user/per-workspace boundary is enforced downstream, per
        connection, not at this enumeration step.
        """
        result = await self._session.execute(
            select(CalendarConnection).where(
                CalendarConnection.provider == provider,
                CalendarConnection.status == "connected",
                CalendarConnection.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def upsert_connection(
        self,
        *,
        user_id: uuid.UUID,
        provider: str,
        status: str,
        scopes: str | None = None,
        access_token_encrypted: str | None = None,
        refresh_token_encrypted: str | None = None,
        token_expires_at: datetime.datetime | None = None,
        sync_token: str | None = None,
        channel_id: str | None = None,
        channel_expiration: datetime.datetime | None = None,
        last_error: str | None = None,
        last_synced_at: datetime.datetime | None = None,
    ) -> CalendarConnection:
        """Insert or update the (user_id, provider) connection row.

        ON CONFLICT target: the partial unique index on
        ``(user_id, provider) WHERE deleted_at IS NULL`` (R3) — used by the
        T8 OAuth callback so a re-connect updates the existing row in place
        rather than violating the unique index or leaving stale duplicates.

        Tokens are expected to already be Fernet-encrypted ciphertext by the
        time they reach this method (encryption happens in the service
        layer, T8) — the repository never sees plaintext tokens.
        """
        now = datetime.datetime.now(datetime.UTC)
        values: dict[str, Any] = {
            "id": uuid.uuid7(),
            "user_id": user_id,
            "provider": provider,
            "status": status,
            "scopes": scopes,
            "access_token_encrypted": access_token_encrypted,
            "refresh_token_encrypted": refresh_token_encrypted,
            "token_expires_at": token_expires_at,
            "sync_token": sync_token,
            "channel_id": channel_id,
            "channel_expiration": channel_expiration,
            "last_error": last_error,
            "last_synced_at": last_synced_at,
            "created_at": now,
            "updated_at": now,
        }
        update_cols = {
            k: v
            for k, v in values.items()
            if k not in ("id", "user_id", "provider", "created_at")
        }
        stmt = (
            pg_insert(CalendarConnection)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[CalendarConnection.user_id, CalendarConnection.provider],
                index_where=_CONNECTION_ACTIVE_WHERE,
                set_=update_cols,
            )
            .returning(CalendarConnection)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row

    async def soft_delete_connection(self, row: CalendarConnection) -> None:
        """Set ``deleted_at`` to the current UTC timestamp.

        Never row-deletes (no-permanent-deletes rule). NOTE for T8 (H3/D4):
        the day-to-day disconnect flow is expected to set
        ``status='disconnected'`` and null the token columns via
        :meth:`upsert_connection` WITHOUT calling this method — the
        connection row is kept live (deleted_at stays NULL) so the same
        (user_id, provider) row is reused on reconnect. This method exists
        for a harder "remove the connection entirely" path if T8/T15 decide
        one is needed; it mirrors the module's soft-delete convention either
        way.
        """
        row.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()


class CalendarEventSyncRepository:
    """Async SQLAlchemy repository for ``calendar_events_sync`` rows.

    WORKSPACE-scoped table — every read method takes ``workspace_id`` and/or
    ``user_id`` explicitly (R4 defence-in-depth under RLS bypass).
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get_mapping(
        self,
        *,
        task_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> CalendarEventSync | None:
        """Return the live (non-soft-deleted) mapping for (task_id, user_id).

        The partial unique index ``uq_calendar_events_sync_task_user_active``
        guarantees at most one live row per (task_id, user_id) pair.
        """
        result = await self._session.execute(
            select(CalendarEventSync).where(
                CalendarEventSync.task_id == task_id,
                CalendarEventSync.user_id == user_id,
                CalendarEventSync.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_mapping_by_google_event_id(
        self,
        *,
        google_event_id: str,
        user_id: uuid.UUID,
    ) -> CalendarEventSync | None:
        """Return the live mapping matching a Google-side event id, scoped to *user_id*.

        Used by the T10 inbound poll to resolve which local task (if any) a
        changed Google Calendar event corresponds to — R4 explicit user_id
        filter (this method is called while the caller session is under RLS
        bypass, since it also touches the user-scoped
        ``calendar_connections`` table in the same worker session).
        """
        result = await self._session.execute(
            select(CalendarEventSync).where(
                CalendarEventSync.google_event_id == google_event_id,
                CalendarEventSync.user_id == user_id,
                CalendarEventSync.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def list_distinct_workspace_ids_for_user(
        self, *, user_id: uuid.UUID
    ) -> list[uuid.UUID]:
        """Distinct workspace_ids where *user_id* has (or had) a synced task.

        ``calendar_connections`` is USER-scoped-global (R1) and carries no
        workspace context of its own — the T10 auto-disconnect notification
        flow uses THIS (the calendar module's own workspace-scoped table) to
        resolve which workspace(s) to attach a ``calendar.disconnected``
        notification row to (``notifications.workspace_id`` is NOT NULL).
        Includes soft-deleted mappings too — the question being answered is
        "has this user ever used calendar sync in this workspace", not
        "is a mapping currently live".
        """
        result = await self._session.execute(
            select(CalendarEventSync.workspace_id)
            .where(CalendarEventSync.user_id == user_id)
            .distinct()
        )
        return list(result.scalars().all())

    async def list_for_workspace_user(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[CalendarEventSync]:
        """Return all live mappings for *user_id* within *workspace_id*.

        Used by the T10 inbound poll sweep to enumerate the mappings it must
        reconcile for a given (workspace, assignee) pair.
        """
        result = await self._session.execute(
            select(CalendarEventSync)
            .where(
                CalendarEventSync.workspace_id == workspace_id,
                CalendarEventSync.user_id == user_id,
                CalendarEventSync.deleted_at.is_(None),
            )
            .order_by(CalendarEventSync.created_at.asc())
        )
        return list(result.scalars().all())

    async def list_for_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
    ) -> list[CalendarEventSync]:
        """Return every LIVE mapping in *workspace_id*, across all assignees.

        Used by the T11 admin sync trigger (``CalendarService.admin_trigger``)
        to bound its outbound reconcile sweep to exactly this workspace: one
        ``calendar.sync_task_outbound`` enqueue per row returned here, never a
        cross-workspace scan (R4 — the explicit ``workspace_id`` filter is
        what enforces that bound, since the admin route's caller session is a
        normal per-request session, not a bypass worker session).
        """
        result = await self._session.execute(
            select(CalendarEventSync)
            .where(
                CalendarEventSync.workspace_id == workspace_id,
                CalendarEventSync.deleted_at.is_(None),
            )
            .order_by(CalendarEventSync.created_at.asc())
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def upsert_mapping(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        task_id: uuid.UUID,
        status: str,
        google_event_id: str | None = None,
        etag: str | None = None,
        last_synced_hash: str | None = None,
    ) -> CalendarEventSync:
        """Insert or update the (task_id, user_id) event-sync mapping row.

        ON CONFLICT target: the partial unique index on
        ``(task_id, user_id) WHERE deleted_at IS NULL`` (D4/idempotency) —
        used by T9's outbound sync so a replayed create/update is a no-op
        write to the SAME mapping row rather than a duplicate Google Calendar
        event.
        """
        now = datetime.datetime.now(datetime.UTC)
        values: dict[str, Any] = {
            "id": uuid.uuid7(),
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "user_id": user_id,
            "task_id": task_id,
            "status": status,
            "google_event_id": google_event_id,
            "etag": etag,
            "last_synced_hash": last_synced_hash,
            "created_at": now,
            "updated_at": now,
        }
        update_cols = {
            k: v
            for k, v in values.items()
            if k not in ("id", "task_id", "user_id", "organization_id", "created_at")
        }
        stmt = (
            pg_insert(CalendarEventSync)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[CalendarEventSync.task_id, CalendarEventSync.user_id],
                index_where=_EVENT_SYNC_ACTIVE_WHERE,
                set_=update_cols,
            )
            .returning(CalendarEventSync)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row

    async def soft_delete_mapping(self, row: CalendarEventSync) -> None:
        """Set ``deleted_at`` to the current UTC timestamp.

        Never row-deletes (no-permanent-deletes rule). Frees the partial
        unique slot ``(task_id, user_id)`` so a subsequent
        :meth:`upsert_mapping` inserts a fresh row rather than conflicting.
        Used when a task is deleted/completed (T9) or when the Google-side
        event is deleted and the mapping is retired (T10).
        """
        row.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
