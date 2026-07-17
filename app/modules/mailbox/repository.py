"""Repository for the mailbox module — EPIC-28, STORY-077.

Every method takes ``owner_user_id`` explicitly (R4 defence-in-depth under
RLS bypass — the inbound sync worker (STORY-081) runs under
``app.rls_bypass``, so the repository must not rely on RLS alone).

Soft-delete semantics: reads that should only see live rows filter
``deleted_at IS NULL`` explicitly. There is NO hard-delete method anywhere
in this module (no-permanent-deletes rule) — Bin/purge/restore land in a
later story as ``deleted_at``/``purged_at`` mutations, never a DELETE.
"""

from __future__ import annotations

import datetime
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.mailbox.models import MailMessage, MailRecipient, MailSyncState, MailThread

# Where-clause text shared with migration 039's partial unique index. Must
# match EXACTLY (Postgres matches ON CONFLICT ... WHERE against the index's
# stored predicate) — do not edit one without the other.
_RFC_MESSAGE_ID_NOT_NULL = text("rfc_message_id IS NOT NULL")

# re:/fwd:/fw: prefixes, stripped repeatedly (a subject can carry several,
# e.g. "Re: Fwd: Re: Quarterly numbers") — case-insensitive.
_SUBJECT_PREFIX_RE = re.compile(r"^\s*(re|fwd|fw)\s*:\s*", re.IGNORECASE)


def normalize_subject(subject: str) -> str:
    """Strip leading re:/fwd:/fw: prefixes (repeatedly) and case-fold.

    The threading fallback key (STORY-077 technical notes) — mirrors the
    ``mail_threads.subject_normalized`` column exactly.
    """
    current = subject or ""
    while True:
        stripped = _SUBJECT_PREFIX_RE.sub("", current)
        if stripped == current:
            break
        current = stripped
    return current.strip().casefold()


def _extract_message_ids(*headers: str | None) -> list[str]:
    """Whitespace-split RFC ``In-Reply-To``/``References`` header values.

    Both headers carry space-joined ``<id>`` tokens; order preserved,
    de-duplicated.
    """
    ids: list[str] = []
    seen: set[str] = set()
    for header in headers:
        if not header:
            continue
        for token in header.split():
            if token not in seen:
                seen.add(token)
                ids.append(token)
    return ids


class MailboxRepository:
    """Async SQLAlchemy repository for the four mailbox tables."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Threading — resolve-or-create (STORY-077 resolution order)
    # ------------------------------------------------------------------

    async def resolve_or_create_thread(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        subject: str,
        counterpart_email: str | None,
        thread_id: uuid.UUID | None = None,
        in_reply_to: str | None = None,
        references_header: str | None = None,
    ) -> MailThread:
        """Resolve the thread a message belongs to, creating one if none matches.

        Resolution order (STORY-077, exact):
          1. explicit *thread_id* (reply/forward within a known thread).
          2. ``In-Reply-To``/``References`` match against an existing
             ``rfc_message_id`` owned by *owner_user_id*.
          3. normalized subject + same counterpart address (as either the
             sender or a to/cc/bcc recipient of an existing message in the
             candidate thread).
          4. new thread.
        """
        normalized = normalize_subject(subject)

        if thread_id is not None:
            candidate = await self._session.get(MailThread, thread_id)
            if candidate is not None and candidate.owner_user_id == owner_user_id:
                return candidate

        candidate_ids = _extract_message_ids(in_reply_to, references_header)
        if candidate_ids:
            result = await self._session.execute(
                select(MailMessage.thread_id)
                .where(
                    MailMessage.owner_user_id == owner_user_id,
                    MailMessage.rfc_message_id.in_(candidate_ids),
                )
                .order_by(MailMessage.created_at.desc())
                .limit(1)
            )
            matched_thread_id = result.scalar_one_or_none()
            if matched_thread_id is not None:
                candidate = await self._session.get(MailThread, matched_thread_id)
                if candidate is not None:
                    return candidate

        if counterpart_email:
            counterpart_exists = (
                select(1)
                .select_from(MailMessage)
                .outerjoin(MailRecipient, MailRecipient.message_id == MailMessage.id)
                .where(
                    MailMessage.thread_id == MailThread.id,
                    or_(
                        MailMessage.from_email == counterpart_email,
                        MailRecipient.email == counterpart_email,
                    ),
                )
            )
            result = await self._session.execute(
                select(MailThread)
                .where(
                    MailThread.owner_user_id == owner_user_id,
                    MailThread.subject_normalized == normalized,
                    exists(counterpart_exists),
                )
                .order_by(MailThread.last_message_at.desc())
                .limit(1)
            )
            candidate = result.scalar_one_or_none()
            if candidate is not None:
                return candidate

        now = datetime.datetime.now(datetime.UTC)
        thread = MailThread(
            id=uuid.uuid7(),
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=subject,
            subject_normalized=normalized,
            snippet=None,
            last_message_at=now,
            message_count=0,
            unread_count=0,
        )
        self._session.add(thread)
        await self._session.flush()
        return thread

    # ------------------------------------------------------------------
    # Message insert — transactional thread denorm update
    # ------------------------------------------------------------------

    async def insert_message(
        self,
        *,
        thread_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        direction: str,
        folder: str,
        from_email: str,
        email_setup_id: uuid.UUID | None = None,
        from_name: str | None = None,
        subject: str = "",
        body_html: str | None = None,
        body_text: str | None = None,
        snippet: str = "",
        rfc_message_id: str | None = None,
        in_reply_to: str | None = None,
        references_header: str | None = None,
        is_read: bool = False,
        is_important: bool = False,
        importance: str | None = "normal",
        sent_at: datetime.datetime | None = None,
        received_at: datetime.datetime | None = None,
        scheduled_at: datetime.datetime | None = None,
        recipients: Sequence[Mapping[str, Any]] = (),
    ) -> MailMessage | None:
        """Insert one message; no-ops (returns ``None``) on duplicate ``rfc_message_id``.

        Ingestion idempotency: the ON CONFLICT target is the partial UNIQUE
        index ``(owner_user_id, rfc_message_id) WHERE rfc_message_id IS NOT
        NULL`` (migration 039) — a duplicate inbound fetch or a draft with
        no ``rfc_message_id`` yet (NULLs never conflict) both behave
        correctly.

        On a successful insert: bulk-inserts *recipients* (via
        :meth:`bulk_insert_recipients`) and updates the parent thread's
        denormalized ``last_message_at`` / ``message_count`` /
        ``unread_count`` / ``snippet`` fields IN THE SAME transaction
        (STORY-077) — no separate commit happens here; the caller's
        transaction boundary covers both writes atomically.
        """
        now = datetime.datetime.now(datetime.UTC)
        message_id = uuid.uuid7()
        row_values: dict[str, Any] = {
            "id": message_id,
            "thread_id": thread_id,
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "owner_user_id": owner_user_id,
            "email_setup_id": email_setup_id,
            "direction": direction,
            "folder": folder,
            "rfc_message_id": rfc_message_id,
            "in_reply_to": in_reply_to,
            "references_header": references_header,
            "from_name": from_name,
            "from_email": from_email,
            "subject": subject,
            "body_html": body_html,
            "body_text": body_text,
            "snippet": snippet,
            "is_read": is_read,
            "is_important": is_important,
            "importance": importance,
            "sent_at": sent_at,
            "received_at": received_at,
            "scheduled_at": scheduled_at,
            "created_at": now,
            "updated_at": now,
        }
        stmt = (
            pg_insert(MailMessage)
            .values(**row_values)
            .on_conflict_do_nothing(
                index_elements=[MailMessage.owner_user_id, MailMessage.rfc_message_id],
                index_where=_RFC_MESSAGE_ID_NOT_NULL,
            )
            .returning(MailMessage)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        message = result.scalar_one_or_none()
        if message is None:
            # Duplicate rfc_message_id for this owner — idempotent no-op.
            # Thread denorms stay untouched (test scenario, STORY-077).
            return None

        if recipients:
            await self.bulk_insert_recipients(
                message_id=message.id,
                owner_user_id=owner_user_id,
                recipients=recipients,
            )

        thread = await self._session.get(MailThread, thread_id)
        if thread is not None:
            effective_at = received_at or sent_at or now
            thread.message_count += 1
            if not is_read:
                thread.unread_count += 1
            thread.snippet = snippet
            thread.last_message_at = effective_at
            thread.updated_at = now

        await self._session.flush()
        return message

    # ------------------------------------------------------------------
    # Recipients — bulk insert
    # ------------------------------------------------------------------

    async def bulk_insert_recipients(
        self,
        *,
        message_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        recipients: Sequence[Mapping[str, Any]],
    ) -> list[MailRecipient]:
        """Insert *recipients* (each a ``{kind, email, name?, position?}`` mapping).

        ``position`` defaults to the mapping's index in *recipients* when
        omitted, preserving header order.
        """
        if not recipients:
            return []
        now = datetime.datetime.now(datetime.UTC)
        rows = [
            MailRecipient(
                id=uuid.uuid7(),
                message_id=message_id,
                owner_user_id=owner_user_id,
                kind=r["kind"],
                email=r["email"],
                name=r.get("name"),
                position=r.get("position", index),
                created_at=now,
            )
            for index, r in enumerate(recipients)
        ]
        self._session.add_all(rows)
        await self._session.flush()
        return rows

    # ------------------------------------------------------------------
    # Folder counts — ONE grouped query
    # ------------------------------------------------------------------

    async def folder_counts(self, *, owner_user_id: uuid.UUID) -> dict[str, dict[str, int]]:
        """Per-folder ``{total, unread}`` counts for *owner_user_id* (live rows only).

        A single grouped query — GET /mail/folders (STORY-078) renders
        directly from this, no N+1 per-folder queries.
        """
        stmt = (
            select(
                MailMessage.folder,
                func.count(MailMessage.id).label("total"),
                func.count(MailMessage.id)
                .filter(MailMessage.is_read.is_(False))
                .label("unread"),
            )
            .where(
                MailMessage.owner_user_id == owner_user_id,
                MailMessage.deleted_at.is_(None),
            )
            .group_by(MailMessage.folder)
        )
        result = await self._session.execute(stmt)
        return {row.folder: {"total": row.total, "unread": row.unread} for row in result.all()}

    # ------------------------------------------------------------------
    # Sync state — read/update
    # ------------------------------------------------------------------

    async def get_sync_state(self, *, email_setup_id: uuid.UUID) -> MailSyncState | None:
        """Return the (single) sync-state row for *email_setup_id*, if any."""
        result = await self._session.execute(
            select(MailSyncState).where(MailSyncState.email_setup_id == email_setup_id)
        )
        return result.scalar_one_or_none()

    async def upsert_sync_state(
        self,
        *,
        email_setup_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        protocol: str,
        values: dict[str, Any] | None = None,
    ) -> MailSyncState:
        """Insert or update the single watermark row for *email_setup_id*.

        ON CONFLICT target: the UNIQUE ``email_setup_id`` index — the
        inbound sync worker (STORY-081) calls this after every poll cycle,
        under ``app.rls_bypass``.
        """
        now = datetime.datetime.now(datetime.UTC)
        row_values: dict[str, Any] = {
            "id": uuid.uuid7(),
            "email_setup_id": email_setup_id,
            "owner_user_id": owner_user_id,
            "protocol": protocol,
            "created_at": now,
            "updated_at": now,
            **(values or {}),
        }
        update_cols = {
            k: v
            for k, v in row_values.items()
            if k not in ("id", "email_setup_id", "created_at")
        }
        stmt = (
            pg_insert(MailSyncState)
            .values(**row_values)
            .on_conflict_do_update(
                index_elements=[MailSyncState.email_setup_id],
                set_=update_cols,
            )
            .returning(MailSyncState)
        )
        result = await self._session.execute(
            stmt, execution_options={"populate_existing": True}
        )
        row = result.scalar_one()
        await self._session.flush()
        return row
