"""Service layer for the mailbox module — EPIC-28, STORY-078 (read) + STORY-079
(compose/reply/forward/drafts).

Every method is scoped by ``owner_user_id`` (defence-in-depth under RLS,
matching ``MailboxRepository``'s convention). Any id not visible to the
caller (wrong owner, or unknown) raises ``E_NOT_FOUND`` (404) — never a 403,
so cross-user probing can't distinguish "exists, not yours" from "doesn't
exist" (STORY-078 acceptance criteria).

Compose/reply/forward (STORY-079) call ``EmailSetupService`` for the
owner's outbound identity and the actual SMTP send — always via a
lazy in-function import (module-boundary rule: consume another module only
through its ``service.py``, imported lazily to avoid an import cycle at
package-load time). An SMTP send failure never loses the message: it is
persisted to Drafts with ``send_error`` set and returned normally (never
raised as an HTTP error) so the caller always gets back a saved row.

``ingest_inbound`` (STORY-081) is the protocol-free inbound ingestion
primitive: it takes already-fetched raw RFC822 bytes (never touches
IMAP/POP3 itself, so unit tests run against fixture ``.eml`` files) and an
``inoutbound_email_setup`` row, and persists an Inbox message — full RFC
parse, STORY-077 threading, and STORY-080 attachment linking. The actual
poll loop (fetch + watermarking + notification fan-out) is a later story
(the beat worker calling this method per account).
"""

from __future__ import annotations

import dataclasses
import datetime
import email
import email.policy
import html as _html
import logging
import re
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.attachment.schemas import AttachIn, AttachmentOut
from app.modules.attachment.service import AttachmentService
from app.modules.mailbox.models import MailMessage, MailRecipient
from app.modules.mailbox.repository import ALL_FOLDERS, MailboxRepository
from app.modules.mailbox.schemas import (
    FolderCountOut,
    MailBinEmptyOut,
    MailComposeIn,
    MailFolderCountsOut,
    MailForwardIn,
    MailMessageOut,
    MailRecipientOut,
    MailReplyIn,
    MailThreadBulkOut,
    MailThreadDetailOut,
    MailThreadListItemOut,
    MailThreadListOut,
)

logger = logging.getLogger(__name__)

_EMPTY_COUNT = {"total": 0, "unread": 0}

# Per-file AttachmentService.upload validation errors — these mean THIS ONE
# file is unstorable (bad MIME / too large), never that the message itself
# is invalid, so the file is skipped rather than aborting the whole ingest
# (BLOCKER fix — a single disallowed-MIME or oversize attachment part must
# never drop an entire inbound email).
_INBOUND_ATTACHMENT_SKIP_CODES = frozenset({"E_INVALID_MIME", "E_FILE_TOO_LARGE"})

# Basic RFC-ish address shape — good enough to catch typos server-side
# without pulling in a full RFC 5322 parser (STORY-079 acceptance criteria).
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_TAG_RE = re.compile(r"<[^>]+>")


def _validate_addresses(field: str, addresses: list[str]) -> None:
    """Raise ``E_VALIDATION`` (422) naming *field* on the first malformed address."""
    for address in addresses:
        if not _EMAIL_RE.match((address or "").strip()):
            raise AppError(
                "E_VALIDATION",
                f"Invalid email address in {field!r}: {address!r}",
                status_code=422,
            )


def _require_future_schedule(scheduled_at: datetime.datetime) -> None:
    """Raise ``E_VALIDATION`` (422) unless *scheduled_at* is strictly in the
    future (STORY-082 acceptance criteria) — a naive datetime is treated as
    UTC (mirrors :func:`_ensure_aware`, used for inbound parsing)."""
    aware = scheduled_at if scheduled_at.tzinfo is not None else scheduled_at.replace(
        tzinfo=datetime.UTC
    )
    if aware <= datetime.datetime.now(datetime.UTC):
        raise AppError(
            "E_VALIDATION", "scheduled_at must be in the future", status_code=422
        )


def _dedup_preserve_order(addresses: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for address in addresses:
        key = address.lower()
        if key not in seen:
            seen.add(key)
            result.append(address)
    return result


def _recipient_rows(*, to: list[str], cc: list[str], bcc: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for kind, addresses in (("to", to), ("cc", cc), ("bcc", bcc)):
        for position, address in enumerate(addresses):
            rows.append({"kind": kind, "email": address, "position": position})
    return rows


def _plain_snippet(
    body_text: str | None, body_html: str | None, *, max_len: int = 200
) -> str:
    source = body_text if body_text else _TAG_RE.sub(" ", body_html or "")
    return " ".join(source.split())[:max_len]


def _ensure_prefix(subject: str, prefix: str) -> str:
    """Prefix *subject* with ``"{prefix}: "`` unless it already carries it."""
    if re.match(rf"^\s*{re.escape(prefix)}\s*:", subject or "", re.IGNORECASE):
        return subject
    return f"{prefix}: {subject}".strip()


def _msgid_chain(*headers: str | None) -> list[str]:
    """Whitespace-split + de-duplicate RFC ``Message-ID`` tokens, order preserved.

    A local copy of the same rule ``MailboxRepository._extract_message_ids``
    applies for thread resolution — kept independent since that helper is
    module-private to ``repository.py``.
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


def _forward_quote(source: MailMessage) -> tuple[str, str]:
    """Build the ``---------- Forwarded message ----------`` HTML + text blocks."""
    sender = f"{source.from_name} <{source.from_email}>" if source.from_name else source.from_email
    header_lines = [
        f"From: {sender}",
        f"Date: {source.created_at.isoformat()}",
        f"Subject: {source.subject}",
    ]
    text_block = "\n".join(
        ["---------- Forwarded message ----------", *header_lines, "", source.body_text or ""]
    )
    html_header = "<br/>".join(_html.escape(line) for line in header_lines)
    html_body = source.body_html or f"<p>{_html.escape(source.body_text or '')}</p>"
    html_block = f"<p>---------- Forwarded message ----------</p><p>{html_header}</p>{html_body}"
    return html_block, text_block


# ---------------------------------------------------------------------------
# Inbound RFC822 parsing — STORY-081 ``ingest_inbound`` (protocol-free)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _ParsedAttachment:
    filename: str
    mime_type: str
    content: bytes


@dataclasses.dataclass(frozen=True)
class _ParsedInboundMessage:
    message_id: str | None
    in_reply_to: str | None
    references_header: str | None
    subject: str
    from_email: str
    from_name: str | None
    body_html: str | None
    body_text: str | None
    received_at: datetime.datetime | None
    recipients: list[dict[str, Any]]
    attachments: list[_ParsedAttachment]


def _address_list(msg: Any, header: str) -> list[tuple[str, str | None]]:
    """(email, display_name) pairs from an address-type header.

    Empty when the header is absent or carries no parseable address (a
    malformed inbound message must never crash ingestion).
    """
    value = msg.get(header)
    addresses = getattr(value, "addresses", None) if value is not None else None
    if not addresses:
        return []
    return [(a.addr_spec, a.display_name or None) for a in addresses if a.addr_spec]


def _ensure_aware(dt: datetime.datetime | None) -> datetime.datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.UTC)


def _parse_inbound(raw_bytes: bytes) -> _ParsedInboundMessage:
    """Full RFC822 parse of one inbound message (STORY-081 technical notes):
    ``Message-ID``/``In-Reply-To``/``References``, From (name+address),
    To/Cc recipients, MIME-decoded Subject, HTML + text bodies, ``Date``, and
    attachment parts. Uses the stdlib ``email`` package's modern API
    (``policy.default``), which MIME-decodes headers automatically and
    exposes ``get_body``/``iter_attachments`` for the multipart walk.
    """
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)

    message_id = str(msg.get("Message-ID")) if msg.get("Message-ID") else None
    in_reply_to = str(msg.get("In-Reply-To")) if msg.get("In-Reply-To") else None
    references_header = str(msg.get("References")) if msg.get("References") else None
    subject = str(msg.get("Subject", ""))

    senders = _address_list(msg, "From")
    from_email, from_name = senders[0] if senders else ("", None)

    recipients: list[dict[str, Any]] = []
    for kind, header in (("to", "To"), ("cc", "Cc")):
        for position, (addr, name) in enumerate(_address_list(msg, header)):
            recipients.append({"kind": kind, "email": addr, "name": name, "position": position})

    html_part = msg.get_body(preferencelist=("html",))
    body_html = html_part.get_content() if html_part is not None else None
    text_part = msg.get_body(preferencelist=("plain",))
    body_text = text_part.get_content() if text_part is not None else None

    date_header = msg.get("Date")
    received_at = _ensure_aware(getattr(date_header, "datetime", None))

    attachments: list[_ParsedAttachment] = []
    for index, part in enumerate(msg.iter_attachments()):
        content = part.get_content()
        if isinstance(content, str):
            content = content.encode("utf-8")
        attachments.append(
            _ParsedAttachment(
                filename=part.get_filename() or f"attachment-{index + 1}",
                mime_type=part.get_content_type(),
                content=content,
            )
        )

    return _ParsedInboundMessage(
        message_id=message_id,
        in_reply_to=in_reply_to,
        references_header=references_header,
        subject=subject,
        from_email=from_email,
        from_name=from_name,
        body_html=body_html,
        body_text=body_text,
        received_at=received_at,
        recipients=recipients,
        attachments=attachments,
    )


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
            # A whitespace-only box is no search at all — normalize here so the
            # repository never builds a `%   %` pattern that matches everything.
            q=(q or "").strip() or None,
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
        # Explicit for clarity, though from_attributes already covers plain
        # scalar columns — the FE's "some attachments weren't saved" notice
        # (STORY-080) depends on this being surfaced (T14 review).
        out.attachments_truncated = message.attachments_truncated
        return out

    async def _attachment_descriptors(self, message: MailMessage) -> list[AttachmentOut]:
        """Attachment descriptors linked to *message* (STORY-080) — each carries
        a download ``url`` populated by ``AttachmentService`` (presigned object
        URL, or the ``/attachments/{id}/download`` route as a fallback)."""
        result = await self._attachments.list(
            workspace_id=message.workspace_id,
            caller_user_id=message.owner_user_id,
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

    # ------------------------------------------------------------------
    # DELETE/RESTORE /mail/messages/{id}, POST /mail/bin/empty — STORY-082
    # ------------------------------------------------------------------

    async def delete_message(
        self, message_id: uuid.UUID, *, owner_user_id: uuid.UUID
    ) -> MailMessageOut:
        """Not yet binned -> moves to Bin (``deleted_at`` set, ``folder``
        preserved so restore knows where it came from). Already binned ->
        "delete forever" (``purged_at`` set); idempotent — calling this
        again on an already-purged row changes nothing but still returns
        200 (STORY-082)."""
        message = await self._repo.bin_or_purge_message(
            message_id=message_id, owner_user_id=owner_user_id
        )
        if message is None:
            raise AppError("E_NOT_FOUND", "Message not found", status_code=404)
        await self._repo.recompute_thread_denorms(thread_id=message.thread_id)
        return await self._to_saved_out(message)

    async def restore_message(
        self, message_id: uuid.UUID, *, owner_user_id: uuid.UUID
    ) -> MailMessageOut:
        """Clears ``deleted_at`` -> the message returns to its original
        ``folder`` with ``is_read`` untouched (STORY-082). 404 when the id
        is unknown, not owned by the caller, not currently binned, or
        already purged (gone for good, D4)."""
        message = await self._repo.restore_message(
            message_id=message_id, owner_user_id=owner_user_id
        )
        if message is None:
            raise AppError("E_NOT_FOUND", "Message not found", status_code=404)
        await self._repo.recompute_thread_denorms(thread_id=message.thread_id)
        return await self._to_saved_out(message)

    async def bulk_thread_action(
        self,
        *,
        thread_ids: Sequence[uuid.UUID],
        owner_user_id: uuid.UUID,
        folder: str,
        action: str,
    ) -> MailThreadBulkOut:
        """Apply *action* to every message of *thread_ids* WITHIN *folder*
        (list-view multi-select).

        Folder-scoped on purpose: deleting a selection made in the Inbox
        bins only the inbox-side messages, leaving the same thread's Sent
        copies alone — the same rule the list rows were rendered with
        (``MailboxRepository.list_folder_messages_for_threads``).

        ``delete`` follows the single-message Bin lifecycle exactly: a live
        message is binned, and a selection made in the Bin (already binned)
        is purged. ``restore`` is Bin-only (422 elsewhere — nothing to
        restore). Unknown/unowned thread ids simply match no messages rather
        than 404-ing, so a stale list page can't fail a whole bulk action;
        the response reports what actually matched.
        """
        if action == "restore" and folder != "bin":
            raise AppError(
                "E_VALIDATION", "restore is only available in the Bin", status_code=422
            )

        messages = await self._repo.list_folder_messages_for_threads(
            thread_ids=thread_ids, owner_user_id=owner_user_id, folder=folder
        )
        changed = await self._repo.bulk_apply_to_messages(messages=messages, action=action)
        affected_threads = {m.thread_id for m in messages}
        for thread_id in affected_threads:
            await self._repo.recompute_thread_denorms(thread_id=thread_id)
        return MailThreadBulkOut(threads=len(affected_threads), messages=changed)

    async def empty_bin(self, *, owner_user_id: uuid.UUID) -> MailBinEmptyOut:
        """Sets ``purged_at`` on every one of the caller's binned messages —
        rows remain in the database forever (D4, STORY-082)."""
        rows = await self._repo.empty_bin(owner_user_id=owner_user_id)
        for thread_id in {row.thread_id for row in rows}:
            await self._repo.recompute_thread_denorms(thread_id=thread_id)
        return MailBinEmptyOut(purged=len(rows))

    # ------------------------------------------------------------------
    # POST /mail/messages — compose/send/draft/schedule — STORY-079
    # ------------------------------------------------------------------

    async def compose(
        self,
        payload: MailComposeIn,
        *,
        owner_user_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        fallback_email: str,
        fallback_name: str | None,
    ) -> MailMessageOut:
        """Compose a new message, or re-save/send an existing draft in place.

        ``draft=true`` always wins over ``scheduled_at`` (a draft is never
        sent). Re-saving the same ``payload.id`` updates that row rather than
        inserting a duplicate; the id must belong to a live drafts/scheduled
        row owned by the caller (404 otherwise, 422 if it's already sent).
        """
        _validate_addresses("to", payload.to)
        _validate_addresses("cc", payload.cc)
        _validate_addresses("bcc", payload.bcc)

        existing: MailMessage | None = None
        if payload.id is not None:
            existing = await self._repo.get_message_for_owner(
                message_id=payload.id, owner_user_id=owner_user_id
            )
            if existing is None:
                raise AppError("E_NOT_FOUND", "Draft not found", status_code=404)
            if existing.folder not in ("drafts", "scheduled"):
                raise AppError(
                    "E_VALIDATION", "Only drafts can be edited", status_code=422
                )

        if not payload.draft and not payload.to:
            raise AppError(
                "E_VALIDATION", "to must include at least one recipient", status_code=422
            )

        setup, from_email, from_name = await self._resolve_identity(
            owner_user_id=owner_user_id,
            fallback_email=fallback_email,
            fallback_name=fallback_name,
        )

        thread = await self._repo.resolve_or_create_thread(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=payload.subject,
            counterpart_email=payload.to[0] if payload.to else None,
            thread_id=existing.thread_id if existing is not None else payload.thread_id,
        )

        # Files the client already attached to this draft (POST /attachments
        # + POST /attachments/attach with parent_id=existing draft id, before
        # this call) travel with it into the send — STORY-080.
        attachment_ids: list[uuid.UUID] = []
        if existing is not None:
            attachment_ids = [a.id for a in await self._attachment_descriptors(existing)]

            # Race guard (MINOR-4): reload *existing*'s CURRENT folder/
            # scheduled_at right before the update below — a plain re-SELECT
            # would return the identity-mapped (potentially stale) object,
            # so a real refresh is needed to see a commit made in the
            # meantime by the scheduled-send sweep (``fire_scheduled_send``,
            # which row-locks and sends independently of this request). A
            # message already sent, or already due and about to fire, must
            # be rejected here rather than silently reverted back to
            # Drafts/Scheduled by this interactive re-save.
            await self._session.refresh(existing)
            if existing.folder == "sent" or (
                existing.folder == "scheduled"
                and existing.scheduled_at is not None
                and _ensure_aware(existing.scheduled_at)
                <= datetime.datetime.now(datetime.UTC)
            ):
                raise AppError(
                    "E_VALIDATION",
                    "This scheduled message is already being sent",
                    status_code=422,
                )

        return await self._finalize_outbound(
            message_id=existing.id if existing is not None else None,
            thread_id=thread.id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=payload.subject,
            body_html=payload.body_html,
            body_text=payload.body_text,
            to=payload.to,
            cc=payload.cc,
            bcc=payload.bcc,
            draft=payload.draft,
            scheduled_at=payload.scheduled_at if not payload.draft else None,
            in_reply_to=None,
            references_header=None,
            setup=setup,
            from_email=from_email,
            from_name=from_name,
            attachment_ids=attachment_ids,
        )

    # ------------------------------------------------------------------
    # POST /mail/messages/{id}/reply — STORY-079
    # ------------------------------------------------------------------

    async def reply(
        self,
        message_id: uuid.UUID,
        payload: MailReplyIn,
        *,
        owner_user_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        fallback_email: str,
        fallback_name: str | None,
    ) -> MailMessageOut:
        """Reply (or reply-all) to *message_id*, joining its thread.

        Single reply targets the source's sender only; ``reply_all`` adds the
        source's original To (minus the caller's own resolved identity) and
        preserves its Cc, minus that same identity — a caller who was Cc'd
        on the original never gets re-added on reply-all (T14 review).
        ``In-Reply-To``/``References`` are derived from the source message —
        never client-supplied.
        """
        source = await self._repo.get_message_for_owner(
            message_id=message_id, owner_user_id=owner_user_id
        )
        if source is None:
            raise AppError("E_NOT_FOUND", "Message not found", status_code=404)

        setup, from_email, from_name = await self._resolve_identity(
            owner_user_id=owner_user_id,
            fallback_email=fallback_email,
            fallback_name=fallback_name,
        )

        recipients_by_message = await self._repo.list_recipients_for_messages(
            message_ids=[source.id], owner_user_id=owner_user_id
        )
        source_recipients = recipients_by_message.get(source.id, [])

        to_list = [source.from_email]
        cc_list: list[str] = []
        if payload.reply_all:
            original_to = [
                r.email
                for r in source_recipients
                if r.kind == "to" and r.email.lower() != from_email.lower()
            ]
            to_list = _dedup_preserve_order([source.from_email, *original_to])
            cc_list = [
                r.email
                for r in source_recipients
                if r.kind == "cc" and r.email.lower() != from_email.lower()
            ]

        subject = _ensure_prefix(source.subject, "Re")
        references_chain = _msgid_chain(source.references_header, source.rfc_message_id)
        references_header = " ".join(references_chain) if references_chain else None

        thread = await self._repo.resolve_or_create_thread(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=subject,
            counterpart_email=None,
            thread_id=source.thread_id,
        )

        return await self._finalize_outbound(
            message_id=None,
            thread_id=thread.id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=subject,
            body_html=payload.body_html,
            body_text=payload.body_text,
            to=to_list,
            cc=cc_list,
            bcc=[],
            draft=payload.draft,
            scheduled_at=payload.scheduled_at if not payload.draft else None,
            in_reply_to=source.rfc_message_id,
            references_header=references_header,
            setup=setup,
            from_email=from_email,
            from_name=from_name,
        )

    # ------------------------------------------------------------------
    # POST /mail/messages/{id}/forward — STORY-079
    # ------------------------------------------------------------------

    async def forward(
        self,
        message_id: uuid.UUID,
        payload: MailForwardIn,
        *,
        owner_user_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        fallback_email: str,
        fallback_name: str | None,
    ) -> MailMessageOut:
        """Forward *message_id* to caller-supplied recipients in a brand-new thread.

        ``counterpart_email=None`` on the thread resolution call skips both
        the header-match and subject+counterpart fallback steps, so a
        forward is guaranteed to land in a NEW thread, never the source's.

        The source message's own attachments (if any) travel with the
        forward: their descriptors are re-linked to the new forwarded
        message (new ``attachment_links`` rows pointing at the SAME stored
        ``Attachment`` — no re-upload) and included in the outbound send
        (STORY-080).
        """
        source = await self._repo.get_message_for_owner(
            message_id=message_id, owner_user_id=owner_user_id
        )
        if source is None:
            raise AppError("E_NOT_FOUND", "Message not found", status_code=404)

        source_attachments = await self._attachment_descriptors(source)

        _validate_addresses("to", payload.to)
        _validate_addresses("cc", payload.cc)
        _validate_addresses("bcc", payload.bcc)
        if not payload.draft and not payload.to:
            raise AppError(
                "E_VALIDATION", "to must include at least one recipient", status_code=422
            )

        setup, from_email, from_name = await self._resolve_identity(
            owner_user_id=owner_user_id,
            fallback_email=fallback_email,
            fallback_name=fallback_name,
        )

        subject = _ensure_prefix(source.subject, "Fwd")
        quoted_html, quoted_text = _forward_quote(source)
        body_html = f"{payload.body_html}<br/>{quoted_html}" if payload.body_html else quoted_html
        body_text = (
            f"{payload.body_text}\n\n{quoted_text}" if payload.body_text else quoted_text
        )

        thread = await self._repo.resolve_or_create_thread(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=subject,
            counterpart_email=None,
            thread_id=None,
        )

        return await self._finalize_outbound(
            message_id=None,
            thread_id=thread.id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            to=payload.to,
            cc=payload.cc,
            bcc=payload.bcc,
            draft=payload.draft,
            scheduled_at=payload.scheduled_at if not payload.draft else None,
            in_reply_to=None,
            references_header=None,
            setup=setup,
            from_email=from_email,
            from_name=from_name,
            attachment_ids=[a.id for a in source_attachments],
        )

    # ------------------------------------------------------------------
    # Shared compose/reply/forward internals
    # ------------------------------------------------------------------

    async def _resolve_identity(
        self,
        *,
        owner_user_id: uuid.UUID,
        fallback_email: str,
        fallback_name: str | None,
    ) -> tuple[Any | None, str, str | None]:
        """Resolve the "from" identity: the owner's saved email setup when one
        exists (any state — drafting doesn't require SMTP to be enabled),
        else *fallback_email*/*fallback_name* (the caller's account email —
        supplied by the API layer from ``get_current_user``). This is also
        "self" for reply-all's To-minus-self computation — module boundary:
        ``EmailSetupService``, lazy import.
        """
        from app.modules.email_setup.service import EmailSetupService

        setup = await EmailSetupService(self._session).get(user_id=owner_user_id)
        if setup is not None:
            return setup, setup.email_address, setup.display_name
        return None, fallback_email, fallback_name

    async def _finalize_outbound(
        self,
        *,
        message_id: uuid.UUID | None,
        thread_id: uuid.UUID,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        subject: str,
        body_html: str | None,
        body_text: str | None,
        to: list[str],
        cc: list[str],
        bcc: list[str],
        draft: bool,
        scheduled_at: datetime.datetime | None,
        in_reply_to: str | None,
        references_header: str | None,
        setup: Any | None,
        from_email: str,
        from_name: str | None,
        attachment_ids: Sequence[uuid.UUID] = (),
    ) -> MailMessageOut:
        """Persist as Drafts/Scheduled, or send now via ``EmailSetupService`` and
        persist as Sent. An SMTP send failure persists the row to Drafts with
        ``send_error`` set and returns it normally — the message is never
        lost and the caller always gets a saved row back (STORY-079).

        *attachment_ids* (STORY-080) are the files this outbound message
        carries — a compose draft's own previously-attached files, or a
        forward's re-linked source-message files. On every branch below the
        persisted row is (re)linked to them (idempotent — no-op if already
        linked, e.g. an unchanged draft id) and ``has_attachments`` is kept
        in sync; on the send path their bytes are fetched and handed to
        ``EmailSetupService.send_email``.
        """
        if not draft and scheduled_at is not None:
            _require_future_schedule(scheduled_at)

        recipients = _recipient_rows(to=to, cc=cc, bcc=bcc)
        snippet = _plain_snippet(body_text, body_html)
        email_setup_id = setup.id if setup is not None else None

        if draft or scheduled_at is not None:
            message = await self._repo.save_outbound_message(
                message_id=message_id,
                thread_id=thread_id,
                organization_id=organization_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
                folder="drafts" if draft else "scheduled",
                from_email=from_email,
                from_name=from_name,
                subject=subject,
                body_html=body_html,
                body_text=body_text,
                snippet=snippet,
                rfc_message_id=None,
                in_reply_to=in_reply_to,
                references_header=references_header,
                email_setup_id=email_setup_id,
                sent_at=None,
                scheduled_at=None if draft else scheduled_at,
                send_error=None,
                recipients=recipients,
            )
            await self._link_attachments(
                message, attachment_ids, workspace_id=workspace_id
            )
            return await self._to_saved_out(message)

        if setup is None or not setup.is_enabled or not setup.smtp_host:
            raise AppError(
                "E_VALIDATION",
                "Configure outgoing mail in Settings → Email Account",
                status_code=422,
            )

        from app.modules.email_setup.service import EmailSetupService

        try:
            send_attachments = await self._fetch_send_attachments(
                attachment_ids, workspace_id=workspace_id, caller_user_id=owner_user_id
            )
            rfc_message_id = await EmailSetupService(self._session).send_email(
                user_id=owner_user_id,
                to=to,
                cc=cc or None,
                bcc=bcc or None,
                subject=subject,
                html_body=body_html or "",
                text_body=body_text,
                in_reply_to=in_reply_to,
                references=_msgid_chain(references_header) or None,
                attachments=send_attachments or None,
            )
        except Exception as exc:  # noqa: BLE001 — persisted as send_error, message never lost
            message = await self._repo.save_outbound_message(
                message_id=message_id,
                thread_id=thread_id,
                organization_id=organization_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
                folder="drafts",
                from_email=from_email,
                from_name=from_name,
                subject=subject,
                body_html=body_html,
                body_text=body_text,
                snippet=snippet,
                rfc_message_id=None,
                in_reply_to=in_reply_to,
                references_header=references_header,
                email_setup_id=email_setup_id,
                sent_at=None,
                scheduled_at=None,
                send_error=str(exc),
                recipients=recipients,
            )
            await self._link_attachments(
                message, attachment_ids, workspace_id=workspace_id
            )
            return await self._to_saved_out(message)

        message = await self._repo.save_outbound_message(
            message_id=message_id,
            thread_id=thread_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            folder="sent",
            from_email=from_email,
            from_name=from_name,
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            snippet=snippet,
            rfc_message_id=rfc_message_id,
            in_reply_to=in_reply_to,
            references_header=references_header,
            email_setup_id=email_setup_id,
            sent_at=datetime.datetime.now(datetime.UTC),
            scheduled_at=None,
            send_error=None,
            recipients=recipients,
        )
        await self._link_attachments(message, attachment_ids, workspace_id=workspace_id)
        return await self._to_saved_out(message)

    async def _fetch_send_attachments(
        self,
        attachment_ids: Sequence[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID,
    ) -> list[tuple[str, str, bytes]]:
        """Resolve *attachment_ids* to ``(filename, mime_type, bytes)`` tuples
        for ``EmailSetupService.send_email`` (STORY-080). Consumes
        ``AttachmentService`` only — never touches storage directly."""
        tuples: list[tuple[str, str, bytes]] = []
        for attachment_id in attachment_ids:
            att, data = await self._attachments.get_bytes(
                attachment_id, workspace_id=workspace_id, caller_user_id=caller_user_id
            )
            tuples.append((att.name, att.mime_type, data))
        return tuples

    async def _link_attachments(
        self,
        message: MailMessage | None,
        attachment_ids: Sequence[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> None:
        """(Re-)link *attachment_ids* to *message* and sync ``has_attachments``.

        Uses ``AttachmentService.attach`` — the same upload+attach path every
        other module uses — so a compose draft's already-linked files stay
        linked (idempotent upsert, same parent id) and a forward's
        source-message files get NEW ``attachment_links`` rows pointing at
        the SAME stored ``Attachment`` (no re-upload, STORY-080).
        """
        if message is None:
            return
        message.has_attachments = bool(attachment_ids)
        if attachment_ids:
            await self._attachments.attach(
                AttachIn(
                    attachment_ids=list(attachment_ids),
                    parent_kind="mail_message",
                    parent_id=message.id,
                ),
                workspace_id=workspace_id,
            )
        await self._session.flush()

    async def _to_saved_out(self, message: MailMessage | None) -> MailMessageOut:
        if message is None:
            raise AppError("E_NOT_FOUND", "Draft not found", status_code=404)
        recipients_by_message = await self._repo.list_recipients_for_messages(
            message_ids=[message.id], owner_user_id=message.owner_user_id
        )
        return await self._to_message_out(message, recipients_by_message.get(message.id, []))

    # ------------------------------------------------------------------
    # Scheduled send — fire ONE due message (STORY-082; worker-invoked)
    # ------------------------------------------------------------------

    async def fire_scheduled_send(
        self, message_id: uuid.UUID, *, owner_user_id: uuid.UUID
    ) -> MailMessageOut | None:
        """Fire ONE due ``folder='scheduled'`` message: send it via the
        owner's SMTP through the SAME ``_finalize_outbound`` path
        compose/reply/forward use (threading headers, attachment re-link,
        Sent persistence) — reused rather than duplicated (STORY-082).

        Called by ``mail.scheduled_send_sweep`` (``app/workers/tasks/
        mail_scheduled_send.py``) AFTER it has already row-locked
        *message_id* within the same DB transaction (``FOR UPDATE SKIP
        LOCKED``) — that lock, not anything in this method, is what makes
        concurrent sweeps never double-send.

        An SMTP failure at send time is handled by ``_finalize_outbound``'s
        own existing failure path (persists to Drafts with ``send_error``,
        never raises). The owner's SMTP having been removed/disabled since
        the message was scheduled is handled explicitly below instead — the
        interactive compose path correctly raises a 422 for that, but a
        background sweep must never raise; the message is moved to Drafts
        with ``send_error`` set exactly the same way. Either way the
        message is never silently lost.

        Returns ``None`` when *message_id* is no longer a live scheduled row
        for *owner_user_id* (already fired/binned/purged by a concurrent
        actor) — a defensive re-check, not the primary concurrency guard.
        """
        message = await self._repo.get_message_for_owner(
            message_id=message_id, owner_user_id=owner_user_id
        )
        if message is None or message.folder != "scheduled" or message.deleted_at is not None:
            return None

        recipients_by_message = await self._repo.list_recipients_for_messages(
            message_ids=[message.id], owner_user_id=owner_user_id
        )
        recipients = recipients_by_message.get(message.id, [])
        to = [r.email for r in recipients if r.kind == "to"]
        cc = [r.email for r in recipients if r.kind == "cc"]
        bcc = [r.email for r in recipients if r.kind == "bcc"]
        attachment_ids = [a.id for a in await self._attachment_descriptors(message)]

        from app.modules.email_setup.service import EmailSetupService

        setup = await EmailSetupService(self._session).get(user_id=owner_user_id)
        if setup is None or not setup.is_enabled or not setup.smtp_host:
            saved = await self._repo.save_outbound_message(
                message_id=message.id,
                thread_id=message.thread_id,
                organization_id=message.organization_id,
                workspace_id=message.workspace_id,
                owner_user_id=owner_user_id,
                folder="drafts",
                from_email=message.from_email,
                from_name=message.from_name,
                subject=message.subject,
                body_html=message.body_html,
                body_text=message.body_text,
                snippet=message.snippet,
                rfc_message_id=None,
                in_reply_to=message.in_reply_to,
                references_header=message.references_header,
                email_setup_id=message.email_setup_id,
                sent_at=None,
                scheduled_at=None,
                send_error="Outgoing mail is not configured or is disabled.",
                recipients=_recipient_rows(to=to, cc=cc, bcc=bcc),
            )
            await self._link_attachments(
                saved, attachment_ids, workspace_id=message.workspace_id
            )
            return await self._to_saved_out(saved)

        return await self._finalize_outbound(
            message_id=message.id,
            thread_id=message.thread_id,
            organization_id=message.organization_id,
            workspace_id=message.workspace_id,
            owner_user_id=owner_user_id,
            subject=message.subject,
            body_html=message.body_html,
            body_text=message.body_text,
            to=to,
            cc=cc,
            bcc=bcc,
            draft=False,
            scheduled_at=None,
            in_reply_to=message.in_reply_to,
            references_header=message.references_header,
            setup=setup,
            from_email=setup.email_address,
            from_name=setup.display_name,
            attachment_ids=attachment_ids,
        )

    # ------------------------------------------------------------------
    # Inbound ingestion — STORY-081 (protocol-free; caller supplies raw bytes)
    # ------------------------------------------------------------------

    async def ingest_inbound(self, raw_bytes: bytes, account: Any) -> MailMessage | None:
        """Ingest one raw RFC822 inbound message fetched for *account* (an
        ``inoutbound_email_setup`` row) into *account.user_id*'s Inbox.

        Protocol-free by design (STORY-081): the caller (a future IMAP/POP3
        poll worker, or a test) already fetched the raw bytes — this method
        never opens a mail connection itself, so tests run entirely against
        fixture ``.eml`` files.

        Returns the persisted ``mail_messages`` row, or ``None`` when
        ``(owner_user_id, rfc_message_id)`` is already present — a silent,
        idempotent no-op (no insert, no thread denorm change), matching
        ``MailboxRepository.insert_message``'s ON CONFLICT DO NOTHING.
        """
        owner_user_id = account.user_id
        parsed = _parse_inbound(raw_bytes)
        organization_id, workspace_id = await self._resolve_inbound_workspace(owner_user_id)

        thread = await self._repo.resolve_or_create_thread(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            subject=parsed.subject,
            counterpart_email=parsed.from_email or None,
            in_reply_to=parsed.in_reply_to,
            references_header=parsed.references_header,
        )

        message = await self._repo.insert_message(
            thread_id=thread.id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            direction="inbound",
            folder="inbox",
            from_email=parsed.from_email,
            from_name=parsed.from_name,
            email_setup_id=account.id,
            subject=parsed.subject,
            body_html=parsed.body_html,
            body_text=parsed.body_text,
            snippet=_plain_snippet(parsed.body_text, parsed.body_html),
            rfc_message_id=parsed.message_id,
            in_reply_to=parsed.in_reply_to,
            references_header=parsed.references_header,
            is_read=False,
            is_important=False,
            received_at=parsed.received_at,
            recipients=parsed.recipients,
        )
        if message is None:
            return None  # duplicate (owner_user_id, rfc_message_id) — idempotent no-op

        if parsed.attachments:
            message.attachments_truncated = await self._store_inbound_attachments(
                message,
                parsed.attachments,
                organization_id=organization_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
            )
            await self._session.flush()

        return message

    async def _resolve_inbound_workspace(
        self, owner_user_id: uuid.UUID
    ) -> tuple[uuid.UUID, uuid.UUID]:
        """The (organization_id, workspace_id) an inbound message attributes to:
        the owner's default workspace (STORY-081 technical notes / epic Risks
        decision) — module boundary: ``OrganizationService``, lazy import.
        """
        from app.modules.organization.service import OrganizationService

        return await OrganizationService(self._session).resolve_default_context(owner_user_id)

    async def _store_inbound_attachments(
        self,
        message: MailMessage,
        attachments: Sequence[_ParsedAttachment],
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
    ) -> bool:
        """Upload+link *attachments* to *message* via ``AttachmentService`` — the
        same upload-then-``attach`` path :meth:`_link_attachments` uses for
        outbound mail (STORY-080), so inbound files show up the same way.

        If persisting a file would exceed the workspace's storage quota, the
        message itself is still kept (already inserted by the caller) and
        every remaining file is skipped rather than raised — one over-quota
        mailbox must never lose an otherwise-valid message. Same for a file
        that fails ``AttachmentService.upload``'s own validation (disallowed
        MIME type, or over the max size) — that part alone is skipped;
        ``upload`` validates MIME/size BEFORE the quota check, so those
        errors can arrive for any part regardless of quota (BLOCKER fix:
        previously any non-quota ``AppError`` re-raised here and rolled back
        the whole message via the worker's per-message savepoint). Returns
        whether any file was skipped (``mail_messages.attachments_truncated``).
        """
        attachment_ids: list[uuid.UUID] = []
        truncated = False
        for part in attachments:
            try:
                uploaded = await self._attachments.upload(
                    fileobj=part.content,
                    filename=part.filename,
                    mime_type=part.mime_type,
                    size_bytes=len(part.content),
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    uploaded_by=owner_user_id,
                )
            except AppError as exc:
                if exc.code == "E_STORAGE_QUOTA_EXCEEDED":
                    logger.warning(
                        "Inbound attachment skipped (storage quota exceeded): %s",
                        part.filename,
                        extra={"workspace_id": str(workspace_id)},
                    )
                    truncated = True
                    break  # subsequent files will also exceed quota
                if exc.code in _INBOUND_ATTACHMENT_SKIP_CODES:
                    logger.warning(
                        "Inbound attachment skipped (%s): %s",
                        exc.code,
                        part.filename,
                        extra={"workspace_id": str(workspace_id)},
                    )
                    truncated = True
                    continue  # skip THIS file, keep the message + remaining files
                raise  # only truly unexpected errors abort the message
            attachment_ids.append(uploaded.id)

        await self._link_attachments(message, attachment_ids, workspace_id=workspace_id)
        return truncated
