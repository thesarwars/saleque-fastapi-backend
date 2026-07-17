"""Service layer for the mailbox read API — EPIC-28, STORY-078.

Every method is scoped by ``owner_user_id`` (defence-in-depth under RLS,
matching ``MailboxRepository``'s convention). Any id not visible to the
caller (wrong owner, or unknown) raises ``E_NOT_FOUND`` (404) — never a 403,
so cross-user probing can't distinguish "exists, not yours" from "doesn't
exist" (STORY-078 acceptance criteria).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.attachment.schemas import AttachmentOut
from app.modules.attachment.service import AttachmentService
from app.modules.mailbox.models import MailMessage, MailRecipient
from app.modules.mailbox.repository import ALL_FOLDERS, MailboxRepository
from app.modules.mailbox.schemas import (
    FolderCountOut,
    MailFolderCountsOut,
    MailMessageOut,
    MailRecipientOut,
    MailThreadDetailOut,
    MailThreadListItemOut,
    MailThreadListOut,
)

_EMPTY_COUNT = {"total": 0, "unread": 0}


class MailboxService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = MailboxRepository(session)
        self._attachments = AttachmentService(session)

    # ------------------------------------------------------------------
    # GET /mail/folders
    # ------------------------------------------------------------------

    async def get_folder_counts(self, *, owner_user_id: uuid.UUID) -> MailFolderCountsOut:
        base = await self._repo.folder_counts(owner_user_id=owner_user_id)
        special = await self._repo.important_and_bin_counts(owner_user_id=owner_user_id)
        counts = {**dict.fromkeys(ALL_FOLDERS), **base, **special}
        return MailFolderCountsOut(
            **{
                name: FolderCountOut(**(counts.get(name) or _EMPTY_COUNT))
                for name in ALL_FOLDERS
            }
        )

    # ------------------------------------------------------------------
    # GET /mail/threads
    # ------------------------------------------------------------------

    async def list_threads(
        self,
        *,
        owner_user_id: uuid.UUID,
        folder: str,
        q: str | None = None,
        read: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> MailThreadListOut:
        offset = (page - 1) * page_size
        rows, total = await self._repo.list_threads(
            owner_user_id=owner_user_id,
            folder=folder,
            q=q,
            read=read,
            offset=offset,
            limit=page_size,
        )
        items = [MailThreadListItemOut.model_validate(row) for row in rows]
        return MailThreadListOut(items=items, total=total, page=page, page_size=page_size)

    # ------------------------------------------------------------------
    # GET /mail/threads/{id}
    # ------------------------------------------------------------------

    async def get_thread(
        self, thread_id: uuid.UUID, *, owner_user_id: uuid.UUID
    ) -> MailThreadDetailOut:
        thread = await self._repo.get_thread(thread_id=thread_id, owner_user_id=owner_user_id)
        if thread is None:
            raise AppError("E_NOT_FOUND", "Thread not found", status_code=404)

        messages = await self._repo.list_messages_for_thread(
            thread_id=thread_id, owner_user_id=owner_user_id
        )
        recipients_by_message = await self._repo.list_recipients_for_messages(
            message_ids=[m.id for m in messages], owner_user_id=owner_user_id
        )
        message_outs = [
            await self._to_message_out(m, recipients_by_message.get(m.id, [])) for m in messages
        ]
        return MailThreadDetailOut(
            id=thread.id,
            subject=thread.subject,
            snippet=thread.snippet,
            last_message_at=thread.last_message_at,
            message_count=thread.message_count,
            unread_count=thread.unread_count,
            messages=message_outs,
        )

    async def _to_message_out(
        self, message: MailMessage, recipients: Sequence[MailRecipient]
    ) -> MailMessageOut:
        to = [MailRecipientOut.model_validate(r) for r in recipients if r.kind == "to"]
        cc = [MailRecipientOut.model_validate(r) for r in recipients if r.kind == "cc"]
        # BCC only ever serialized on the owner's own outbound messages — never
        # on a received (inbound) one (mail_recipients.md).
        bcc = (
            [MailRecipientOut.model_validate(r) for r in recipients if r.kind == "bcc"]
            if message.direction == "outbound"
            else []
        )
        attachments = await self._attachment_descriptors(message)
        out = MailMessageOut.model_validate(message)
        out.to = to
        out.cc = cc
        out.bcc = bcc
        out.attachments = attachments
        return out

    async def _attachment_descriptors(self, message: MailMessage) -> list[AttachmentOut]:
        """Attachment descriptors linked to *message* — attachment_links wiring
        lands in a later story (STORY-080); this trivially returns whatever
        the attachment service finds for ``parent_kind='mail_message'`` today
        (empty until STORY-080 ships)."""
        result = await self._attachments.list(
            workspace_id=message.workspace_id,
            parent_kind="mail_message",
            parent_id=message.id,
            limit=100,
        )
        return result.items

    # ------------------------------------------------------------------
    # PATCH /mail/messages/{id}
    # ------------------------------------------------------------------

    async def update_message_flags(
        self,
        message_id: uuid.UUID,
        *,
        owner_user_id: uuid.UUID,
        is_read: bool | None = None,
        is_important: bool | None = None,
    ) -> MailMessageOut:
        message = await self._repo.update_message_flags(
            message_id=message_id,
            owner_user_id=owner_user_id,
            is_read=is_read,
            is_important=is_important,
        )
        if message is None:
            raise AppError("E_NOT_FOUND", "Message not found", status_code=404)

        recipients_by_message = await self._repo.list_recipients_for_messages(
            message_ids=[message.id], owner_user_id=owner_user_id
        )
        return await self._to_message_out(message, recipients_by_message.get(message.id, []))
