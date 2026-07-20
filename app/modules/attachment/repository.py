from __future__ import annotations

import base64
import datetime
import uuid
from typing import Optional

from sqlalchemy import Select, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.attachment.models import Attachment, AttachmentLink


def _encode_cursor(value: str, record_id: uuid.UUID) -> str:
    raw = f"{value}|{record_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    value, id_str = raw.rsplit("|", 1)
    return value, uuid.UUID(id_str)


class AttachmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        uploaded_by: uuid.UUID | None,
        name: str,
        mime_type: str,
        size_bytes: int,
        storage_key: str,
        storage_backend: str,
        source: str,
    ) -> Attachment:
        att = Attachment(
            organization_id=organization_id,
            workspace_id=workspace_id,
            uploaded_by=uploaded_by,
            name=name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            storage_key=storage_key,
            storage_backend=storage_backend,
            source=source,
            is_temporary=True,
        )
        self._session.add(att)
        await self._session.flush()
        return att

    async def get(
        self, attachment_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Attachment | None:
        result = await self._session.execute(
            select(Attachment).where(
                Attachment.id == attachment_id,
                Attachment.workspace_id == workspace_id,
                Attachment.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_for_download(
        self, attachment_id: uuid.UUID, *, workspace_id: uuid.UUID, caller_user_id: uuid.UUID
    ) -> Attachment | None:
        """Same as :meth:`get`, but a mail-message attachment is only returned
        to the mail message's owner (EPIC-28 privacy fix — see
        :meth:`_hide_foreign_mail_links`)."""
        stmt = self._hide_foreign_mail_links(
            select(Attachment).where(
                Attachment.id == attachment_id,
                Attachment.workspace_id == workspace_id,
                Attachment.deleted_at.is_(None),
            ),
            workspace_id=workspace_id,
            caller_user_id=caller_user_id,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    def _hide_foreign_mail_links(
        stmt: Select, *, workspace_id: uuid.UUID, caller_user_id: uuid.UUID
    ) -> Select:
        """Exclude attachments only reachable through another user's private mail.

        EPIC-28 privacy fix: an ``attachment_links`` row with
        ``parent_kind = 'mail_message'`` must be invisible to everyone except
        that message's owner. ``mail_messages`` carries owner-scoped RLS
        (migration 039_mailbox: ``owner_user_id = current_setting(
        'app.user_id')``), but the app DB role (``saleque``) is a superuser
        with BYPASSRLS, so that policy alone never actually filters rows for
        API traffic. The explicit ``mm.owner_user_id = :caller_user_id``
        predicate below is the real boundary — it holds regardless of DB
        role, mirroring the explicit ``owner_user_id ==`` predicate every
        mailbox-repository read already carries (e.g.
        ``MailboxRepository.get_message_for_owner``). The RLS-shaped
        ``NOT EXISTS`` wrapper is kept as defence in depth for any session
        that *does* run under real RLS enforcement. Attachments with no
        mail_message link (or none at all) are untouched by this clause.
        """
        return stmt.where(
            text(
                """
                NOT EXISTS (
                    SELECT 1 FROM attachment_links al
                    WHERE al.attachment_id = attachments.id
                      AND al.workspace_id = :hide_foreign_mail_ws
                      AND al.parent_kind = 'mail_message'
                      AND NOT EXISTS (
                          SELECT 1 FROM mail_messages mm
                          WHERE mm.id = al.parent_id
                            AND mm.owner_user_id = :hide_foreign_mail_caller
                      )
                )
                """
            ).bindparams(
                hide_foreign_mail_ws=workspace_id,
                hide_foreign_mail_caller=caller_user_id,
            )
        )

    async def get_by_storage_key(
        self, storage_key: str, *, workspace_id: uuid.UUID
    ) -> Attachment | None:
        """Look up a non-deleted attachment by its (unique) storage key."""
        result = await self._session.execute(
            select(Attachment).where(
                Attachment.storage_key == storage_key,
                Attachment.workspace_id == workspace_id,
                Attachment.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _apply_filters(
        stmt: Select,
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        parent_kind: str | None = None,
        parent_id: uuid.UUID | None = None,
        usage: str | None = None,
        mime_type: str | None = None,
        uploaded_by: uuid.UUID | None = None,
        is_temporary: bool | None = None,
    ) -> Select:
        stmt = stmt.where(
            Attachment.workspace_id == workspace_id,
            Attachment.deleted_at.is_(None),
        )
        stmt = AttachmentRepository._hide_foreign_mail_links(
            stmt, workspace_id=workspace_id, caller_user_id=caller_user_id
        )
        if mime_type:
            stmt = stmt.where(Attachment.mime_type == mime_type)
        if uploaded_by:
            stmt = stmt.where(Attachment.uploaded_by == uploaded_by)
        if is_temporary is not None:
            stmt = stmt.where(Attachment.is_temporary == is_temporary)

        # Filter by parent requires a join to attachment_links
        if parent_kind or parent_id or usage is not None:
            link_sub = select(AttachmentLink.attachment_id).where(
                AttachmentLink.workspace_id == workspace_id
            )
            if parent_kind:
                link_sub = link_sub.where(AttachmentLink.parent_kind == parent_kind)
            if parent_id:
                link_sub = link_sub.where(AttachmentLink.parent_id == parent_id)
            if usage is not None:
                link_sub = link_sub.where(AttachmentLink.usage == usage)
            stmt = stmt.where(Attachment.id.in_(link_sub))
        return stmt

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        parent_kind: str | None = None,
        parent_id: uuid.UUID | None = None,
        usage: str | None = None,
        mime_type: str | None = None,
        uploaded_by: uuid.UUID | None = None,
        is_temporary: bool | None = None,
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> tuple[list[Attachment], Optional[str]]:
        # Numbered pages need arbitrary jumps, which keyset cursors can't do, so
        # `offset` selects an OFFSET/LIMIT path. `cursor` (keyset) and `offset`
        # are mutually exclusive; offset wins and the cursor is ignored.
        stmt = self._apply_filters(
            select(Attachment),
            workspace_id=workspace_id,
            caller_user_id=caller_user_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            usage=usage,
            mime_type=mime_type,
            uploaded_by=uploaded_by,
            is_temporary=is_temporary,
        )

        if cursor and offset is None:
            pivot_val, pivot_id = _decode_cursor(cursor)
            pivot_ts = datetime.datetime.fromisoformat(pivot_val)
            stmt = stmt.where(
                or_(
                    Attachment.created_at < pivot_ts,
                    (Attachment.created_at == pivot_ts) & (Attachment.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Attachment.created_at.desc(), Attachment.id.desc())

        if offset is not None:
            stmt = stmt.offset(offset).limit(limit)
            result = await self._session.execute(stmt)
            return list(result.scalars().all()), None

        stmt = stmt.limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: Optional[str] = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.created_at.isoformat(), last.id)
        return rows, next_cursor

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        parent_kind: str | None = None,
        parent_id: uuid.UUID | None = None,
        usage: str | None = None,
        mime_type: str | None = None,
        uploaded_by: uuid.UUID | None = None,
        is_temporary: bool | None = None,
    ) -> int:
        stmt = self._apply_filters(
            select(func.count()).select_from(Attachment),
            workspace_id=workspace_id,
            caller_user_id=caller_user_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            usage=usage,
            mime_type=mime_type,
            uploaded_by=uploaded_by,
            is_temporary=is_temporary,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def sum_size_bytes(self, *, workspace_id: uuid.UUID) -> int:
        """Total bytes of all non-deleted attachments in the workspace.

        Temporary (uploaded-but-not-yet-attached) files are included — they
        occupy storage and so count against the workspace quota. Soft-deleted
        rows (deleted_at set) are excluded.
        """
        stmt = select(func.coalesce(func.sum(Attachment.size_bytes), 0)).where(
            Attachment.workspace_id == workspace_id,
            Attachment.deleted_at.is_(None),
        )
        result = await self._session.execute(stmt)
        return int(result.scalar_one())

    async def mark_permanent(
        self,
        attachment: Attachment,
        *,
        attached_at: datetime.datetime,
    ) -> Attachment:
        attachment.is_temporary = False
        attachment.attached_at = attached_at
        attachment.updated_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()
        return attachment

    async def soft_delete(self, attachment: Attachment) -> None:
        attachment.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def list_stale_temporaries(
        self,
        *,
        older_than: datetime.datetime,
        limit: int = 100,
    ) -> list[Attachment]:
        """Return temporary attachments created before *older_than* (for orphan purge)."""
        result = await self._session.execute(
            select(Attachment)
            .where(
                Attachment.is_temporary.is_(True),
                Attachment.created_at < older_than,
                Attachment.deleted_at.is_(None),
            )
            .limit(limit)
        )
        return list(result.scalars().all())


class AttachmentLinkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(
        self,
        *,
        attachment_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        usage: str,
        workspace_id: uuid.UUID,
    ) -> AttachmentLink:
        """Insert a link; do nothing on the unique-key conflict (idempotent)."""
        stmt = (
            pg_insert(AttachmentLink)
            .values(
                attachment_id=attachment_id,
                parent_kind=parent_kind,
                parent_id=parent_id,
                usage=usage,
                workspace_id=workspace_id,
            )
            .on_conflict_do_nothing(
                constraint="uq_attachment_links_attach_parent_usage"
            )
            .returning(AttachmentLink)
        )
        result = await self._session.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            # Row already existed — fetch it
            existing = await self._session.execute(
                select(AttachmentLink).where(
                    AttachmentLink.attachment_id == attachment_id,
                    AttachmentLink.parent_kind == parent_kind,
                    AttachmentLink.parent_id == parent_id,
                    AttachmentLink.usage == usage,
                )
            )
            row = existing.scalar_one()
        return row

    async def get(self, link_id: uuid.UUID, *, workspace_id: uuid.UUID) -> AttachmentLink | None:
        result = await self._session.execute(
            select(AttachmentLink).where(
                AttachmentLink.id == link_id,
                AttachmentLink.workspace_id == workspace_id,
            )
        )
        return result.scalar_one_or_none()

    async def delete(self, link: AttachmentLink) -> None:
        await self._session.delete(link)
        await self._session.flush()

    async def delete_by_parent(
        self,
        *,
        attachment_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        workspace_id: uuid.UUID,
        usage: str | None = None,
    ) -> int:
        """Delete the link(s) joining *attachment_id* to one parent record.

        Removes only the association — the underlying workspace ``Attachment``
        is left intact. When *usage* is None all usages for the (attachment,
        parent) pair are removed. Returns the number of links deleted.
        """
        stmt = select(AttachmentLink).where(
            AttachmentLink.attachment_id == attachment_id,
            AttachmentLink.parent_kind == parent_kind,
            AttachmentLink.parent_id == parent_id,
            AttachmentLink.workspace_id == workspace_id,
        )
        if usage is not None:
            stmt = stmt.where(AttachmentLink.usage == usage)
        result = await self._session.execute(stmt)
        links = list(result.scalars().all())
        for link in links:
            await self._session.delete(link)
        await self._session.flush()
        return len(links)
