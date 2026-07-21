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

from sqlalchemy import and_, delete, exists, func, or_, select, text, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.modules.mailbox.models import MailMessage, MailRecipient, MailSyncState, MailThread

# The six mailbox "folders" the read API (STORY-078) exposes. Four are real
# ``mail_messages.folder`` values; ``important``/``bin`` are cross-cutting
# predicates (is_important / deleted_at), never a ``folder`` column value —
# see ``mail_messages.md``.
BASE_FOLDERS = ("inbox", "sent", "drafts", "scheduled")
ALL_FOLDERS = (*BASE_FOLDERS, "important", "bin")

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


def _folder_message_condition(folder: str) -> ColumnElement[bool]:
    """The ``mail_messages`` predicate a live row must satisfy to belong to *folder*.

    Shared by folder listing/counts and thread listing (STORY-078) so the
    "what belongs in this folder" rule is defined exactly once.
    """
    if folder in BASE_FOLDERS:
        return and_(MailMessage.folder == folder, MailMessage.deleted_at.is_(None))
    if folder == "important":
        return and_(MailMessage.is_important.is_(True), MailMessage.deleted_at.is_(None))
    if folder == "bin":
        return and_(MailMessage.deleted_at.isnot(None), MailMessage.purged_at.is_(None))
    raise ValueError(f"Unknown mailbox folder: {folder!r}")


def _ilike_pattern(q: str) -> str:
    """``%q%`` with LIKE wildcards inside *q* escaped.

    Without this a search for ``100%`` or ``user_name`` would treat the ``%``/
    ``_`` as wildcards and match far too much. Callers must pass
    ``escape="\\\\"`` to every ``ilike()`` built from this.
    """
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _bin_or_purge(message: MailMessage, *, now: datetime.datetime) -> bool:
    """Advance *message* one step along the Bin lifecycle (STORY-082).

    Not yet binned -> sets ``deleted_at`` (``folder`` preserved so restore
    knows where it came from); already binned -> "delete forever" (sets
    ``purged_at``); already purged -> no-op. Returns whether the row
    changed. Defined once here so the single-message route
    (:meth:`MailboxRepository.bin_or_purge_message`) and the list-view bulk
    path (:func:`_apply_bulk_action`) can't drift apart.
    """
    if message.deleted_at is None:
        message.deleted_at = now
    elif message.purged_at is None:
        message.purged_at = now
    else:
        return False
    message.updated_at = now
    return True


def _apply_bulk_action(message: MailMessage, *, action: str, now: datetime.datetime) -> bool:
    """Apply one bulk *action* to *message*, returning whether it changed.

    Flag actions are no-ops when the message is already in the requested
    state; ``delete`` defers to :func:`_bin_or_purge`; ``restore`` only
    applies to a binned-not-purged row (a purged one is gone for good, D4).
    Thread denorms are NOT touched — the caller recomputes them per thread.
    """
    if action in ("read", "unread"):
        is_read = action == "read"
        if message.is_read == is_read:
            return False
        message.is_read = is_read
    elif action in ("important", "not_important"):
        is_important = action == "important"
        if message.is_important == is_important:
            return False
        message.is_important = is_important
    elif action == "delete":
        return _bin_or_purge(message, now=now)
    elif action == "restore":
        if message.deleted_at is None or message.purged_at is not None:
            return False
        message.deleted_at = None
    else:
        raise ValueError(f"Unknown bulk mailbox action: {action!r}")
    message.updated_at = now
    return True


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
        send_error: str | None = None,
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
            "send_error": send_error,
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

    async def replace_recipients(
        self,
        *,
        message_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        recipients: Sequence[Mapping[str, Any]],
    ) -> list[MailRecipient]:
        """Delete-then-bulk-insert *message_id*'s recipient rows (STORY-079 draft
        re-save / retry-send — the request always carries the FULL to/cc/bcc
        list, so recipients are replaced wholesale rather than diffed).
        Recipient rows carry no identity of their own and aren't covered by
        the no-hard-delete rule (that governs the message/thread rows
        themselves, which this never touches) — mirrors the CASCADE
        semantics already documented on ``mail_recipients``.
        """
        await self._session.execute(
            delete(MailRecipient).where(MailRecipient.message_id == message_id)
        )
        return await self.bulk_insert_recipients(
            message_id=message_id, owner_user_id=owner_user_id, recipients=recipients
        )

    # ------------------------------------------------------------------
    # Message lookup — single row, owner-scoped
    # ------------------------------------------------------------------

    async def get_message_for_owner(
        self, *, message_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> MailMessage | None:
        """Return *message_id* if owned by *owner_user_id* and not purged, else ``None``.

        Shared by STORY-079 compose (draft edit target) and reply/forward
        (source message lookup) — same live-row shape as
        :meth:`update_message_flags`'s lookup.
        """
        result = await self._session.execute(
            select(MailMessage).where(
                MailMessage.id == message_id,
                MailMessage.owner_user_id == owner_user_id,
                MailMessage.purged_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Outbound compose — insert-or-update-in-place (STORY-079)
    # ------------------------------------------------------------------

    async def save_outbound_message(
        self,
        *,
        message_id: uuid.UUID | None,
        thread_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        folder: str,
        from_email: str,
        from_name: str | None,
        subject: str,
        body_html: str | None,
        body_text: str | None,
        snippet: str,
        rfc_message_id: str | None,
        in_reply_to: str | None,
        references_header: str | None,
        email_setup_id: uuid.UUID | None,
        sent_at: datetime.datetime | None,
        scheduled_at: datetime.datetime | None,
        send_error: str | None,
        recipients: Sequence[Mapping[str, Any]],
    ) -> MailMessage | None:
        """Insert a new outbound (drafts/scheduled/sent) message, or update
        *message_id* in place when given — STORY-079 draft re-save / retry-send
        never creates a duplicate row. Always ``direction='outbound'``,
        ``is_read=True`` (``mail_messages.md``: outbound rows default true,
        set by the service). Recipients are always replaced wholesale (the
        request always carries the full to/cc/bcc list). Returns ``None``
        when *message_id* is given but doesn't resolve to a live row owned by
        *owner_user_id* (caller raises 404) — or, on the insert path, on the
        same ``rfc_message_id`` dedupe no-op :meth:`insert_message` already
        defines.
        """
        now = datetime.datetime.now(datetime.UTC)

        if message_id is None:
            return await self.insert_message(
                thread_id=thread_id,
                organization_id=organization_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
                direction="outbound",
                folder=folder,
                from_email=from_email,
                email_setup_id=email_setup_id,
                from_name=from_name,
                subject=subject,
                body_html=body_html,
                body_text=body_text,
                snippet=snippet,
                rfc_message_id=rfc_message_id,
                in_reply_to=in_reply_to,
                references_header=references_header,
                is_read=True,
                sent_at=sent_at,
                scheduled_at=scheduled_at,
                send_error=send_error,
                recipients=recipients,
            )

        message = await self.get_message_for_owner(
            message_id=message_id, owner_user_id=owner_user_id
        )
        if message is None:
            return None

        message.thread_id = thread_id
        message.folder = folder
        message.from_email = from_email
        message.from_name = from_name
        message.email_setup_id = email_setup_id
        message.subject = subject
        message.body_html = body_html
        message.body_text = body_text
        message.snippet = snippet
        message.rfc_message_id = rfc_message_id
        message.in_reply_to = in_reply_to
        message.references_header = references_header
        message.is_read = True
        message.sent_at = sent_at
        message.scheduled_at = scheduled_at
        message.send_error = send_error
        message.updated_at = now

        await self.replace_recipients(
            message_id=message.id, owner_user_id=owner_user_id, recipients=recipients
        )

        thread = await self._session.get(MailThread, thread_id)
        if thread is not None:
            thread.snippet = snippet
            thread.last_message_at = sent_at or now
            thread.updated_at = now

        await self._session.flush()
        return message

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

    async def important_and_bin_counts(
        self, *, owner_user_id: uuid.UUID
    ) -> dict[str, dict[str, int]]:
        """Message-based ``{total, unread}`` counts for Important/Bin (STORY-078).

        Kept separate from :meth:`folder_counts` — Important/Bin are
        cross-cutting predicates over ``is_important``/``deleted_at``, not
        ``folder`` column values, so they can't share that method's GROUP BY.
        Still a single query (one round trip), per the "no N+1" rule.
        """
        important_cond = _folder_message_condition("important")
        bin_cond = _folder_message_condition("bin")
        stmt = select(
            func.count(MailMessage.id).filter(important_cond).label("important_total"),
            func.count(MailMessage.id)
            .filter(and_(important_cond, MailMessage.is_read.is_(False)))
            .label("important_unread"),
            func.count(MailMessage.id).filter(bin_cond).label("bin_total"),
            func.count(MailMessage.id)
            .filter(and_(bin_cond, MailMessage.is_read.is_(False)))
            .label("bin_unread"),
        ).where(MailMessage.owner_user_id == owner_user_id)
        row = (await self._session.execute(stmt)).one()
        return {
            "important": {"total": row.important_total, "unread": row.important_unread},
            "bin": {"total": row.bin_total, "unread": row.bin_unread},
        }

    # ------------------------------------------------------------------
    # Thread listing — numbered pagination, folder + q + read filters
    # ------------------------------------------------------------------

    async def list_threads(
        self,
        *,
        owner_user_id: uuid.UUID,
        folder: str,
        q: str | None = None,
        read: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[MailThread], int]:
        """Threads with >=1 live message matching *folder*, newest first.

        Folder membership derives from ``mail_messages`` (not a thread-level
        column) — a thread is "in" a folder when it has at least one live
        message satisfying :func:`_folder_message_condition`. ``q`` matches
        the thread subject OR — within that same folder's messages — the
        sender name/address, message subject, snippet, full ``body_text``, or
        any recipient address/name, all case-insensitive (ILIKE, with
        wildcards in *q* escaped by :func:`_ilike_pattern`). Recipients and
        body text matter for Sent/Drafts/Scheduled, where every message's
        sender is the owner and the snippet covers only the first 200
        characters. ``read`` filters on the thread's denormalized
        ``unread_count``.

        Each returned ``MailThread`` additionally carries six transient
        (non-column) attributes describing its latest message WITHIN
        *folder* (per :func:`_folder_message_condition`, the same "what
        belongs in this folder" rule folder membership above is checked
        against — never a hardcoded "any live message" predicate, so e.g.
        Bin rows resolve from the thread's latest binned-not-purged message
        rather than matching nothing): ``last_from_name``,
        ``last_from_email``, ``last_has_attachments``, ``last_snippet``,
        ``last_scheduled_at`` (STORY-078 T14 review; folder-awareness +
        snippet/scheduled_at/count are the STORY-082 QA fix). Also
        ``last_folder_message_count`` — a COUNT of *folder*'s live messages
        in the thread, since the stored ``mail_threads.message_count``
        denorm counts ALL live messages across every folder (and is zeroed
        by :meth:`recompute_thread_denorms` once a thread is fully binned),
        so it cannot back a folder-scoped count badge. None of this ever
        assigns the real mapped columns (``snippet``/``message_count``/
        ``unread_count``) — only ever these transient attributes, so the
        ORM instance is never marked dirty on this read path. Resolved via
        a single ``LEFT JOIN LATERAL`` + a correlated scalar subquery (one
        query, no N+1), leveraging the same ``(thread_id, created_at)``
        shape as ``ix_mail_messages_thread_created``.
        """
        folder_cond = _folder_message_condition(folder)
        membership = select(MailMessage.id).where(
            MailMessage.thread_id == MailThread.id,
            MailMessage.owner_user_id == owner_user_id,
            folder_cond,
        )
        conditions = [MailThread.owner_user_id == owner_user_id, exists(membership)]

        if read == "unread":
            conditions.append(MailThread.unread_count > 0)
        elif read == "read":
            conditions.append(MailThread.unread_count == 0)

        if q:
            pattern = _ilike_pattern(q)
            recipient_hit = select(MailRecipient.id).where(
                MailRecipient.message_id == MailMessage.id,
                or_(
                    MailRecipient.email.ilike(pattern, escape="\\"),
                    MailRecipient.name.ilike(pattern, escape="\\"),
                ),
            )
            message_hit = select(MailMessage.id).where(
                MailMessage.thread_id == MailThread.id,
                MailMessage.owner_user_id == owner_user_id,
                folder_cond,
                or_(
                    MailMessage.from_name.ilike(pattern, escape="\\"),
                    MailMessage.from_email.ilike(pattern, escape="\\"),
                    MailMessage.subject.ilike(pattern, escape="\\"),
                    MailMessage.snippet.ilike(pattern, escape="\\"),
                    # Full body, not just the 200-char snippet — a word deep in
                    # a long email is exactly what people search for. Only the
                    # text part: body_html would match markup/CSS noise.
                    MailMessage.body_text.ilike(pattern, escape="\\"),
                    # Recipients — the ONLY way to find a message in Sent /
                    # Drafts / Scheduled by who it went to (the sender there is
                    # always the owner).
                    exists(recipient_hit),
                ),
            )
            conditions.append(
                or_(MailThread.subject.ilike(pattern, escape="\\"), exists(message_hit))
            )

        total = (
            await self._session.execute(
                select(func.count()).select_from(select(MailThread.id).where(*conditions).subquery())
            )
        ).scalar_one()

        latest_message = (
            select(
                MailMessage.from_name.label("last_from_name"),
                MailMessage.from_email.label("last_from_email"),
                MailMessage.has_attachments.label("last_has_attachments"),
                MailMessage.snippet.label("last_snippet"),
                MailMessage.scheduled_at.label("last_scheduled_at"),
            )
            .where(MailMessage.thread_id == MailThread.id, folder_cond)
            .order_by(MailMessage.created_at.desc())
            .limit(1)
            .correlate(MailThread)
            .subquery()
            .lateral("latest_message")
        )
        folder_message_count = (
            select(func.count(MailMessage.id))
            .where(MailMessage.thread_id == MailThread.id, folder_cond)
            .correlate(MailThread)
            .scalar_subquery()
        )

        rows = (
            await self._session.execute(
                select(
                    MailThread,
                    latest_message.c.last_from_name,
                    latest_message.c.last_from_email,
                    latest_message.c.last_has_attachments,
                    latest_message.c.last_snippet,
                    latest_message.c.last_scheduled_at,
                    folder_message_count.label("last_folder_message_count"),
                )
                .join(latest_message, true(), isouter=True)
                .where(*conditions)
                .order_by(MailThread.last_message_at.desc())
                .offset(offset)
                .limit(limit)
            )
        ).all()

        threads: list[MailThread] = []
        for (
            thread,
            last_from_name,
            last_from_email,
            last_has_attachments,
            last_snippet,
            last_scheduled_at,
            last_folder_message_count,
        ) in rows:
            thread.last_from_name = last_from_name
            thread.last_from_email = last_from_email
            thread.last_has_attachments = bool(last_has_attachments)
            thread.last_snippet = last_snippet
            thread.last_scheduled_at = last_scheduled_at
            thread.last_folder_message_count = last_folder_message_count
            threads.append(thread)
        return threads, total

    # ------------------------------------------------------------------
    # Thread detail — messages + recipients
    # ------------------------------------------------------------------

    async def get_thread(
        self, *, thread_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> MailThread | None:
        """Return *thread_id* if owned by *owner_user_id*, else ``None`` (-> 404)."""
        result = await self._session.execute(
            select(MailThread).where(
                MailThread.id == thread_id, MailThread.owner_user_id == owner_user_id
            )
        )
        return result.scalar_one_or_none()

    async def list_messages_for_thread(
        self, *, thread_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> list[MailMessage]:
        """Oldest -> newest, excluding purged (never-shown) rows."""
        result = await self._session.execute(
            select(MailMessage)
            .where(
                MailMessage.thread_id == thread_id,
                MailMessage.owner_user_id == owner_user_id,
                MailMessage.purged_at.is_(None),
            )
            .order_by(MailMessage.created_at.asc())
        )
        return list(result.scalars().all())

    async def list_recipients_for_messages(
        self, *, message_ids: Sequence[uuid.UUID], owner_user_id: uuid.UUID
    ) -> dict[uuid.UUID, list[MailRecipient]]:
        """One query for every *message_ids* row's recipients, grouped by message_id."""
        if not message_ids:
            return {}
        result = await self._session.execute(
            select(MailRecipient)
            .where(
                MailRecipient.message_id.in_(message_ids),
                MailRecipient.owner_user_id == owner_user_id,
            )
            .order_by(MailRecipient.message_id, MailRecipient.kind, MailRecipient.position)
        )
        grouped: dict[uuid.UUID, list[MailRecipient]] = {}
        for recipient in result.scalars().all():
            grouped.setdefault(recipient.message_id, []).append(recipient)
        return grouped

    # ------------------------------------------------------------------
    # Message flags — is_read / is_important, thread unread_count in sync
    # ------------------------------------------------------------------

    async def update_message_flags(
        self,
        *,
        message_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        is_read: bool | None = None,
        is_important: bool | None = None,
    ) -> MailMessage | None:
        """Patch flags on *message_id*; keeps the parent thread's ``unread_count``
        denorm consistent in the SAME transaction (no separate commit here —
        mirrors :meth:`insert_message`)."""
        result = await self._session.execute(
            select(MailMessage).where(
                MailMessage.id == message_id,
                MailMessage.owner_user_id == owner_user_id,
                MailMessage.purged_at.is_(None),
            )
        )
        message = result.scalar_one_or_none()
        if message is None:
            return None

        now = datetime.datetime.now(datetime.UTC)
        if is_read is not None and is_read != message.is_read:
            message.is_read = is_read
            thread = await self._session.get(MailThread, message.thread_id)
            if thread is not None:
                thread.unread_count = max(0, thread.unread_count + (-1 if is_read else 1))
                thread.updated_at = now
        if is_important is not None:
            message.is_important = is_important
        message.updated_at = now

        await self._session.flush()
        return message

    # ------------------------------------------------------------------
    # Thread denorm recompute — Bin lifecycle (STORY-082)
    # ------------------------------------------------------------------

    async def recompute_thread_denorms(self, *, thread_id: uuid.UUID) -> None:
        """Recompute *thread_id*'s ``message_count``/``unread_count``/
        ``last_message_at``/``snippet`` from its CURRENTLY-VISIBLE
        (``deleted_at IS NULL AND purged_at IS NULL``) messages — called
        transactionally after every bin/restore/purge transition (STORY-082)
        so sidebar folder counts stay correct (binned/purged messages drop
        out; restored ones re-enter). Uses the same ``effective_at``
        (``received_at`` or ``sent_at`` or ``created_at``) rule
        :meth:`insert_message` sets ``last_message_at`` from, so a restored
        thread's sort position matches what it would have been had the
        message never been binned. Also sets/clears ``mail_threads.
        deleted_at`` per ``mail_threads.md`` ("set when every message in the
        thread is binned"). A no-op when *thread_id* is unknown (defensive
        only — every caller resolves it from a live message row first).
        """
        thread = await self._session.get(MailThread, thread_id)
        if thread is None:
            return

        visible = and_(
            MailMessage.thread_id == thread_id,
            MailMessage.deleted_at.is_(None),
            MailMessage.purged_at.is_(None),
        )
        effective_at = func.coalesce(
            MailMessage.received_at, MailMessage.sent_at, MailMessage.created_at
        )

        message_count, unread_count = (
            await self._session.execute(
                select(
                    func.count(MailMessage.id),
                    func.count(MailMessage.id).filter(MailMessage.is_read.is_(False)),
                ).where(visible)
            )
        ).one()

        latest = (
            await self._session.execute(
                select(MailMessage.snippet, effective_at.label("effective_at"))
                .where(visible)
                .order_by(effective_at.desc())
                .limit(1)
            )
        ).one_or_none()

        now = datetime.datetime.now(datetime.UTC)
        thread.message_count = message_count
        thread.unread_count = unread_count
        thread.snippet = latest.snippet if latest is not None else None
        if latest is not None:
            thread.last_message_at = latest.effective_at
        thread.deleted_at = None if message_count > 0 else (thread.deleted_at or now)
        thread.updated_at = now
        await self._session.flush()

    # ------------------------------------------------------------------
    # Bin lifecycle — delete / restore / empty (STORY-082)
    # ------------------------------------------------------------------

    async def get_message_row(
        self, *, message_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> MailMessage | None:
        """Return *message_id* if owned by *owner_user_id*, in ANY state —
        live, binned, or purged — unlike :meth:`get_message_for_owner`,
        which excludes purged rows. The Bin lifecycle needs to see purged
        rows too (a repeat DELETE on an already-purged row must be an
        idempotent 200, not a 404)."""
        result = await self._session.execute(
            select(MailMessage).where(
                MailMessage.id == message_id,
                MailMessage.owner_user_id == owner_user_id,
            )
        )
        return result.scalar_one_or_none()

    async def bin_or_purge_message(
        self, *, message_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> MailMessage | None:
        """``DELETE /mail/messages/{id}`` (STORY-082): not yet binned ->
        sets ``deleted_at`` (moves to Bin, ``folder`` value preserved so
        restore knows where it came from); already binned -> "delete
        forever" (sets ``purged_at``), idempotent — a repeat call on an
        already-purged row changes nothing. Returns ``None`` only when
        *message_id* isn't owned by *owner_user_id* (caller raises 404)."""
        message = await self.get_message_row(message_id=message_id, owner_user_id=owner_user_id)
        if message is None:
            return None
        # Already purged -> _bin_or_purge no-ops (idempotent repeat DELETE).
        _bin_or_purge(message, now=datetime.datetime.now(datetime.UTC))
        await self._session.flush()
        return message

    async def restore_message(
        self, *, message_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> MailMessage | None:
        """``POST /mail/messages/{id}/restore`` (STORY-082): clears
        ``deleted_at`` so the message returns to its original ``folder``
        (preserved through the Bin transition) with ``is_read`` untouched.
        Returns ``None`` when *message_id* isn't owned by *owner_user_id*,
        isn't currently binned, or has already been purged (caller raises
        404 — a purged row is gone for good, D4)."""
        message = await self.get_message_row(message_id=message_id, owner_user_id=owner_user_id)
        if message is None or message.deleted_at is None or message.purged_at is not None:
            return None
        message.deleted_at = None
        message.updated_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
        return message

    async def empty_bin(self, *, owner_user_id: uuid.UUID) -> list[MailMessage]:
        """``POST /mail/bin/empty`` (STORY-082): sets ``purged_at`` on every
        one of *owner_user_id*'s binned (``deleted_at IS NOT NULL AND
        purged_at IS NULL``) messages. Rows are never hard-deleted (D4) —
        returns the purged rows so the caller can recompute every affected
        thread's denorms."""
        now = datetime.datetime.now(datetime.UTC)
        result = await self._session.execute(
            select(MailMessage).where(
                MailMessage.owner_user_id == owner_user_id,
                MailMessage.deleted_at.isnot(None),
                MailMessage.purged_at.is_(None),
            )
        )
        rows = list(result.scalars().all())
        for row in rows:
            row.purged_at = now
            row.updated_at = now
        await self._session.flush()
        return rows

    # ------------------------------------------------------------------
    # Bulk thread actions — list-view multi-select
    # ------------------------------------------------------------------

    async def list_folder_messages_for_threads(
        self, *, thread_ids: Sequence[uuid.UUID], owner_user_id: uuid.UUID, folder: str
    ) -> list[MailMessage]:
        """Every message of *thread_ids* that belongs to *folder*, owner-scoped.

        Folder membership uses the same :func:`_folder_message_condition`
        rule the listing and counts use, so a bulk action touches exactly
        the messages the folder's list rows were rendered from — a thread
        with messages in two folders keeps the other folder's copies
        untouched. One query, no N+1 per thread.
        """
        if not thread_ids:
            return []
        result = await self._session.execute(
            select(MailMessage).where(
                MailMessage.thread_id.in_(thread_ids),
                MailMessage.owner_user_id == owner_user_id,
                _folder_message_condition(folder),
            )
        )
        return list(result.scalars().all())

    async def bulk_apply_to_messages(
        self, *, messages: Sequence[MailMessage], action: str
    ) -> int:
        """Apply *action* to already-resolved, owner-scoped *messages*,
        returning how many rows actually changed (0 when every one was
        already in the requested state).

        Delete/restore reuse the SAME Bin-lifecycle rules as the
        single-message routes (:func:`_apply_bulk_action`). Thread denorms
        are left to the caller (``MailboxService.bulk_thread_action`` runs
        :meth:`recompute_thread_denorms` once per affected thread), which is
        exact for any number of messages.
        """
        now = datetime.datetime.now(datetime.UTC)
        changed = sum(
            1 for message in messages if _apply_bulk_action(message, action=action, now=now)
        )
        await self._session.flush()
        return changed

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
