"""Pydantic schemas for the mailbox read API — EPIC-28, STORY-078."""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import BaseModel, Field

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
    # The thread's latest message WITHIN THE REQUESTED FOLDER — sender,
    # paperclip flag, snippet, and (for Scheduled) the real future delivery
    # time (STORY-078 T14 review; folder-awareness + snippet/scheduled_at
    # are the STORY-082 QA fix) — populated by MailboxRepository.list_threads
    # via a lateral join, never a stored column (no sender denorm on
    # mail_threads — see mail_threads.md). None/False when the thread has
    # no message matching the folder's visibility predicate. The frontend
    # should fall back to these when the stored `snippet`/`last_message_at`
    # are empty or wrong for the folder (e.g. a fully-binned thread's
    # `snippet` is cleared by recompute_thread_denorms, and `last_message_at`
    # for Scheduled is compose time, not delivery time).
    last_from_name: str | None = None
    last_from_email: str | None = None
    last_has_attachments: bool = False
    last_snippet: str | None = None
    last_scheduled_at: datetime.datetime | None = None
    # COUNT of the thread's live messages IN THIS FOLDER — unlike
    # `message_count` above (all-folder, zeroed once a thread is fully
    # binned), this stays correct as a Bin-row count badge.
    last_folder_message_count: int = 0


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
    attachments_truncated: bool = False
    importance: str | None = None
    send_error: str | None = None
    scheduled_at: datetime.datetime | None = None
    sent_at: datetime.datetime | None = None
    received_at: datetime.datetime | None = None
    created_at: datetime.datetime
    # Bin lifecycle (STORY-082) — deleted_at set on the first DELETE (Bin);
    # purged_at set on the second (delete-forever) or by the 30-day sweep /
    # Empty Bin. Both None for a live message.
    deleted_at: datetime.datetime | None = None
    purged_at: datetime.datetime | None = None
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


# ---------------------------------------------------------------------------
# Compose / reply / forward — EPIC-28, STORY-079
# ---------------------------------------------------------------------------


class MailComposeIn(BaseModel):
    """Body for ``POST /mail/messages``.

    ``id``, when set, must reference one of the caller's own live
    ``drafts``/``scheduled`` messages — the row is updated in place (no
    duplicate) rather than inserted fresh; omit it for a brand-new compose.
    ``draft=true`` always wins over ``scheduled_at`` (a draft is never sent
    or scheduled). Recipients are plain address strings, validated
    server-side (``MailboxService``) — display names aren't accepted here.
    """

    id: uuid.UUID | None = None
    to: list[str] = []
    cc: list[str] = []
    bcc: list[str] = []
    subject: str = ""
    body_html: str = ""
    body_text: str | None = None
    thread_id: uuid.UUID | None = None
    draft: bool = False
    scheduled_at: datetime.datetime | None = None


class MailReplyIn(BaseModel):
    """Body for ``POST /mail/messages/{id}/reply``.

    Recipients are computed server-side from the source message
    (``MailboxService.reply``) — single reply targets the sender only;
    ``reply_all`` adds the source's original To (minus the caller) and
    preserves its Cc. There is no client-supplied recipient list here.
    """

    reply_all: bool = False
    body_html: str = ""
    body_text: str | None = None
    draft: bool = False
    scheduled_at: datetime.datetime | None = None


class MailForwardIn(BaseModel):
    """Body for ``POST /mail/messages/{id}/forward``.

    Unlike reply, forward recipients are always caller-supplied (forwarding
    to someone new is the whole point) — validated the same way
    ``MailComposeIn.to/cc/bcc`` are.
    """

    to: list[str] = []
    cc: list[str] = []
    bcc: list[str] = []
    body_html: str = ""
    body_text: str | None = None
    draft: bool = False
    scheduled_at: datetime.datetime | None = None


# ---------------------------------------------------------------------------
# Bin lifecycle — EPIC-28, STORY-082
# ---------------------------------------------------------------------------


class MailBinEmptyOut(BaseModel):
    """Response for ``POST /mail/bin/empty`` — the number of messages that
    had ``purged_at`` set (rows remain in the database, D4)."""

    purged: int


# ---------------------------------------------------------------------------
# Bulk thread actions — list-view multi-select
# ---------------------------------------------------------------------------

# What a bulk action does to every one of the selected threads' messages
# WITHIN the requested folder. ``delete`` follows the same Bin lifecycle as
# ``DELETE /mail/messages/{id}``: a live message is binned, an already-binned
# one (i.e. ``folder="bin"``) is purged.
MailBulkAction = Literal[
    "read", "unread", "important", "not_important", "delete", "restore"
]


class MailThreadBulkIn(BaseModel):
    """Body for ``POST /mail/threads/bulk``.

    *folder* is the folder the caller made the selection in — every action
    applies ONLY to the selected threads' messages within it (a thread with
    messages in both Inbox and Sent, deleted from the Inbox list, keeps its
    Sent copy). Capped at 200 threads, comfortably above the largest page
    size ``GET /mail/threads`` will hand back (100).
    """

    thread_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    folder: FolderName
    action: MailBulkAction


class MailThreadBulkOut(BaseModel):
    """Response for ``POST /mail/threads/bulk`` — how many of the caller's
    own threads matched, and how many of their messages the action changed
    (0 when every selected message was already in the requested state)."""

    threads: int
    messages: int
