"""Repository for ``inoutbound_email_setup`` rows.

USER-scoped table (no organization_id/workspace_id) — mirrors
``CalendarConnectionRepository`` (``app.modules.calendar.repository``).
Every method takes ``user_id`` explicitly (R4 defence-in-depth under RLS
bypass), even though this module never runs a worker under bypass today.

Soft-delete semantics: ``deleted_at IS NULL`` is always applied to queries
that return live rows. Hard-deletes are never performed (no-permanent-
deletes rule). The repository NEVER encrypts/decrypts — callers (the
service layer) always pass already-encrypted ciphertext in and receive
ciphertext back out.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.email_setup.models import InOutBoundEmailSetup

# Where-clause text shared with migration 037's partial unique index. Must
# match EXACTLY (Postgres matches ON CONFLICT ... WHERE against the index's
# stored predicate) — do not edit one without the other.
_ACTIVE_WHERE = text("deleted_at IS NULL")


class EmailSetupRepository:
    """Async SQLAlchemy repository for ``inoutbound_email_setup`` rows."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get_active(self, *, user_id: uuid.UUID) -> InOutBoundEmailSetup | None:
        """Return the live (non-soft-deleted) setup row for *user_id*, if any.

        The partial unique index ``uq_inoutbound_email_setup_user_active``
        guarantees at most one live row per user.
        """
        result = await self._session.execute(
            select(InOutBoundEmailSetup).where(
                InOutBoundEmailSetup.user_id == user_id,
                InOutBoundEmailSetup.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def upsert(
        self, *, user_id: uuid.UUID, values: dict[str, Any]
    ) -> InOutBoundEmailSetup:
        """Insert or update *user_id*'s single setup row.

        ON CONFLICT target: the partial unique index on
        ``(user_id) WHERE deleted_at IS NULL`` — a re-save updates the
        existing row in place rather than violating the unique index or
        leaving stale duplicates. *values* is expected to already contain
        every column this row needs (passwords already Fernet-encrypted by
        the service layer — this repository never sees plaintext).
        """
        now = datetime.datetime.now(datetime.UTC)
        row_values: dict[str, Any] = {
            "id": uuid.uuid7(),
            "user_id": user_id,
            "created_at": now,
            "updated_at": now,
            **values,
        }
        update_cols = {
            k: v for k, v in row_values.items() if k not in ("id", "user_id", "created_at")
        }
        stmt = (
            pg_insert(InOutBoundEmailSetup)
            .values(**row_values)
            .on_conflict_do_update(
                index_elements=[InOutBoundEmailSetup.user_id],
                index_where=_ACTIVE_WHERE,
                set_=update_cols,
            )
            .returning(InOutBoundEmailSetup)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row

    async def patch_enabled(
        self, *, user_id: uuid.UUID, is_enabled: bool
    ) -> InOutBoundEmailSetup | None:
        """Toggle ``is_enabled`` on the live row for *user_id*; return it (or None)."""
        row = await self.get_active(user_id=user_id)
        if row is None:
            return None
        row.is_enabled = is_enabled
        row.updated_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
        return row

    async def update_test_result(
        self,
        *,
        user_id: uuid.UUID,
        status: str,
        error: str | None,
    ) -> InOutBoundEmailSetup | None:
        """Persist the outcome of a ``test_connection`` call on the live row."""
        row = await self.get_active(user_id=user_id)
        if row is None:
            return None
        row.last_tested_at = datetime.datetime.now(datetime.UTC)
        row.last_test_status = status
        row.last_test_error = error
        row.updated_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
        return row

    async def soft_delete(self, *, user_id: uuid.UUID) -> None:
        """Set ``deleted_at`` on the live row for *user_id*, if any.

        Never row-deletes (no-permanent-deletes rule). Frees the partial
        unique slot so a subsequent :meth:`upsert` inserts a fresh row
        rather than conflicting.
        """
        row = await self.get_active(user_id=user_id)
        if row is None:
            return
        row.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
