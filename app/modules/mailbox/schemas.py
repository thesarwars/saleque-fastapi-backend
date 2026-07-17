"""Pydantic schemas for the mailbox read API — EPIC-28, STORY-078."""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import BaseModel

from app.modules.attachment.schemas import AttachmentOut

# The six folders GET /mail/folders and GET /mail/threads recognize. Four are
# real ``mail_messages.folder`` values; important/bin are cross-cutting
# predicates (STORY-078, mail_messages.md) — see
# ``app.modules.mailbox.repository._folder_message_condition``.
FolderName = Literal["inbox", "sent", "drafts", "scheduled", "important", "bin"]
ReadFilter = Literal["unread", "read"]


class FolderCountOut(BaseModel):
    total: int
    unread: int


class MailFolderCountsOut(BaseModel):
    inbox: FolderCountOut
    sent: FolderCountOut
    drafts: FolderCountOut
    scheduled: FolderCountOut
    important: FolderCountOut
    bin: FolderCountOut


class MailThreadListItemOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    subject: str
    snippet: str | None = None
    last_message_at: datetime.datetime
    message_count: int
    unread_count: int
    created_at: datetime.datetime
    updated_at: datetime.datetime


class MailThreadListOut(BaseModel):
    items: list[MailThreadListItemOut]
    total: int
    page: int
    page_size: int


class MailRecipientOut(BaseModel):
    model_config = {"from_attributes": True}

    email: str
    name: str | None = None


class MailMessageOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    thread_id: uuid.UUID
    direction: str
    folder: str
    from_name: str | None = None
    from_email: str
    subject: str
    body_html: str | None = None
    body_text: str | None = None
    snippet: str
    is_read: bool
    is_important: bool
    has_attachments: bool
    importance: str | None = None
    scheduled_at: datetime.datetime | None = None
    sent_at: datetime.datetime | None = None
    received_at: datetime.datetime | None = None
    created_at: datetime.datetime
    # Populated by the service, not `from_attributes` (recipients/attachments
    # live in separate tables) — see MailboxService.get_thread.
    to: list[MailRecipientOut] = []
    cc: list[MailRecipientOut] = []
    # Only ever populated on the owner's own outbound messages — never on a
    # received (inbound) message (mail_recipients.md).
    bcc: list[MailRecipientOut] = []
    attachments: list[AttachmentOut] = []


class MailThreadDetailOut(BaseModel):
    id: uuid.UUID
    subject: str
    snippet: str | None = None
    last_message_at: datetime.datetime
    message_count: int
    unread_count: int
    messages: list[MailMessageOut]


class MailMessagePatchIn(BaseModel):
    is_read: bool | None = None
    is_important: bool | None = None
