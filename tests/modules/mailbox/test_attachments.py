"""Integration tests for MailboxService's attachment wiring — EPIC-28 (STORY-080).

Mirrors ``tests/modules/mailbox/test_compose.py``'s approach: a real Postgres
session under RLS bypass exercises the real ``MailboxRepository``. The two
external boundaries are mocked at their consumption point in
``MailboxService``:

- ``EmailSetupService.send_email`` (SMTP), patched at its definition, same as
  ``test_compose.py``.
- ``AttachmentService`` — the mailbox module's ONLY door into the attachment
  module (module-boundary rule) — swapped for ``_FakeAttachmentService``, an
  in-memory stand-in exposing the same three methods ``MailboxService`` calls
  (``list``/``get_bytes``/``attach``). It tracks every stored file and every
  link so a test can assert re-linking on forward never re-uploads a file
  (no new entry in its file store, only a new link).

Test inventory
--------------
1. test_send_with_linked_attachments_included_in_send_email — a draft's
   already-linked attachments are fetched as bytes and handed to
   ``send_email``; the Sent row's ``has_attachments`` is True.
2. test_forward_relinks_source_attachments_without_duplicating_file —
   forwarding a message with an attachment re-links it (a NEW
   ``attachment_links`` row) to the new message, reusing the SAME stored
   file — no re-upload — and includes it in the outbound send.
3. test_thread_detail_includes_attachment_download_urls — GET thread detail
   surfaces each message's attachment descriptors, each carrying a
   download URL.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is
used only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import datetime
import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.modules.attachment.schemas import AttachIn, AttachmentOut
from app.modules.mailbox.models import MailMessage
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.schemas import MailComposeIn, MailForwardIn
from app.modules.mailbox.service import MailboxService
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_SEND_EMAIL_PATH = "app.modules.email_setup.service.EmailSetupService.send_email"


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str, email: str | None = None
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """Insert user + org + workspace; return (org_id, ws_id, user_id, user_email)."""
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only, not an id
    user_email = email or f"{slug}@mbx-attach-test.example.com"
    await session.execute(
        text(
            """
            INSERT INTO users
                (id, email, first_name, last_name, full_name, status, created_at, updated_at)
            VALUES (:id, :email, :first_name, :last_name, :name, 'active', now(), now())
            """
        ),
        {
            "id": str(user_id),
            "email": user_email,
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, slug, owner_user_id, created_at, updated_at)
            VALUES (:id, :name, :slug, :owner, now(), now())
            """
        ),
        {
            "id": str(org_id),
            "name": f"{label} Org",
            "slug": f"org-{slug}",
            "owner": str(user_id),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {
            "id": str(ws_id),
            "org_id": str(org_id),
            "name": f"{label} WS",
            "slug": f"ws-{slug}",
        },
    )
    return org_id, ws_id, user_id, user_email


async def _insert_email_setup(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    email_address: str = "me@mbx-attach-test.example.com",
    is_enabled: bool = True,
) -> uuid.UUID:
    setup_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO inoutbound_email_setup
                (id, user_id, email_address, display_name, smtp_host, smtp_port,
                 smtp_username, smtp_password_encrypted, smtp_security, is_enabled,
                 created_at, updated_at)
            VALUES (:id, :user_id, :email, :display_name, :smtp_host, :smtp_port,
                    :smtp_username, :smtp_password, :smtp_security, :is_enabled, now(), now())
            """
        ),
        {
            "id": str(setup_id),
            "user_id": str(user_id),
            "email": email_address,
            "display_name": "Test Sender",
            "smtp_host": "smtp.mbx-attach-test.example.com",
            "smtp_port": 587,
            "smtp_username": "smtpuser",
            "smtp_password": "ciphertext",
            "smtp_security": "starttls",
            "is_enabled": is_enabled,
        },
    )
    return setup_id


def _compose_payload(**overrides: object) -> MailComposeIn:
    defaults: dict[str, object] = {
        "to": ["recipient@example.com"],
        "cc": [],
        "bcc": [],
        "subject": "Hello there",
        "body_html": "<p>Hi</p>",
        "body_text": "Hi",
        "draft": False,
    }
    defaults.update(overrides)
    return MailComposeIn(**defaults)


# ===========================================================================
# Fake AttachmentService — the mailbox module's only door into attachments
# ===========================================================================


class _FakeAttachmentService:
    """In-memory stand-in for ``AttachmentService`` implementing the exact
    three methods ``MailboxService`` calls (``list``/``get_bytes``/``attach``).

    ``seed()`` registers a stored file (once); ``link()`` pre-links it to a
    parent the way a prior ``POST /attachments/attach`` call would. Every
    ``attach()`` call is recorded, and linking never adds a new file to
    ``_files`` — so a test asserting ``len(fake._files) == 1`` after a
    forward directly proves no re-upload happened.
    """

    def __init__(self, *, organization_id: uuid.UUID) -> None:
        self._org_id = organization_id
        self._files: dict[uuid.UUID, dict[str, object]] = {}
        self._links: dict[uuid.UUID, set[tuple[str, uuid.UUID]]] = {}
        self.attach_calls: list[AttachIn] = []
        self.get_bytes_calls: list[uuid.UUID] = []

    def seed(self, *, name: str, mime_type: str, data: bytes) -> uuid.UUID:
        attachment_id = uuid.uuid7()
        self._files[attachment_id] = {"name": name, "mime_type": mime_type, "data": data}
        self._links[attachment_id] = set()
        return attachment_id

    def link(self, attachment_id: uuid.UUID, parent_kind: str, parent_id: uuid.UUID) -> None:
        self._links[attachment_id].add((parent_kind, parent_id))

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str | None = None,
        parent_id: uuid.UUID | None = None,
        limit: int = 100,
        **_: object,
    ) -> SimpleNamespace:
        now = datetime.datetime.now(datetime.UTC)
        items = [
            AttachmentOut(
                id=attachment_id,
                organization_id=self._org_id,
                workspace_id=workspace_id,
                uploaded_by=None,
                name=info["name"],
                mime_type=info["mime_type"],
                size_bytes=len(info["data"]),
                storage_backend="local",
                source="user_upload",
                is_temporary=False,
                attached_at=now,
                created_at=now,
                updated_at=now,
                url=f"/api/internal/attachments/{attachment_id}/download",
            )
            for attachment_id, info in self._files.items()
            if (parent_kind, parent_id) in self._links.get(attachment_id, set())
        ][:limit]
        return SimpleNamespace(items=items, next_cursor=None, total=len(items))

    async def get_bytes(
        self, attachment_id: uuid.UUID, *, workspace_id: uuid.UUID, caller_user_id: uuid.UUID
    ) -> tuple[SimpleNamespace, bytes]:
        self.get_bytes_calls.append(attachment_id)
        info = self._files[attachment_id]
        att = SimpleNamespace(id=attachment_id, name=info["name"], mime_type=info["mime_type"])
        return att, info["data"]

    async def attach(self, payload: AttachIn, *, workspace_id: uuid.UUID) -> None:
        self.attach_calls.append(payload)
        for attachment_id in payload.attachment_ids:
            self._links.setdefault(attachment_id, set()).add(
                (payload.parent_kind, payload.parent_id)
            )


# ===========================================================================
# 1. Send with linked attachments — bytes reach send_email, has_attachments set
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_send_with_linked_attachments_included_in_send_email() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="att-send")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        svc = MailboxService(session)
        fake = _FakeAttachmentService(organization_id=org_id)
        svc._attachments = fake

        draft = await svc.compose(
            _compose_payload(draft=True, subject="With files", body_html="<p>see attached</p>"),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert draft.folder == "drafts"

        # Simulate the client's prior POST /attachments + POST
        # /attachments/attach(parent_id=draft.id) calls.
        att1 = fake.seed(name="report.pdf", mime_type="application/pdf", data=b"PDF-BYTES")
        att2 = fake.seed(name="logo.png", mime_type="image/png", data=b"PNG-BYTES")
        fake.link(att1, "mail_message", draft.id)
        fake.link(att2, "mail_message", draft.id)

        with patch(
            _SEND_EMAIL_PATH, new=AsyncMock(return_value="<att-send@example.com>")
        ) as mock_send:
            sent = await svc.compose(
                _compose_payload(id=draft.id, draft=False),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        assert sent.id == draft.id
        assert sent.folder == "sent"
        assert sent.has_attachments is True
        assert {a.id for a in sent.attachments} == {att1, att2}
        assert all(a.url for a in sent.attachments)

        _, call_kwargs = mock_send.call_args
        sent_attachments = call_kwargs["attachments"]
        assert sent_attachments is not None
        assert set(sent_attachments) == {
            ("report.pdf", "application/pdf", b"PDF-BYTES"),
            ("logo.png", "image/png", b"PNG-BYTES"),
        }

        row = await session.get(MailMessage, sent.id)
        assert row is not None
        assert row.has_attachments is True

        await session.rollback()


# ===========================================================================
# 2. Forward re-links the source's attachments — no duplicate stored file
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_forward_relinks_source_attachments_without_duplicating_file() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="att-fwd")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        repo = MailboxRepository(session)
        svc = MailboxService(session)
        fake = _FakeAttachmentService(organization_id=org_id)
        svc._attachments = fake

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Quarterly Numbers",
            counterpart_email="prospect@example.com",
        )
        source = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="prospect@example.com",
            subject="Quarterly Numbers",
            body_html="<p>Numbers attached</p>",
            body_text="Numbers attached",
            snippet="Numbers attached",
            is_read=True,
        )
        assert source is not None

        # Simulate an already-persisted inbound attachment on the source message.
        att_id = fake.seed(
            name="numbers.xlsx", mime_type="application/vnd.ms-excel", data=b"XLS-BYTES"
        )
        fake.link(att_id, "mail_message", source.id)

        with patch(
            _SEND_EMAIL_PATH, new=AsyncMock(return_value="<fwd-att@example.com>")
        ) as mock_send:
            forwarded = await svc.forward(
                source.id,
                MailForwardIn(to=["newperson@example.com"], body_html="<p>FYI</p>"),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        assert forwarded.id != source.id
        assert forwarded.has_attachments is True
        assert [a.id for a in forwarded.attachments] == [att_id]

        # No re-upload: still exactly ONE stored file, now referenced by TWO
        # links (the original message's, and the new forwarded message's).
        assert len(fake._files) == 1
        assert fake._links[att_id] == {
            ("mail_message", source.id),
            ("mail_message", forwarded.id),
        }
        assert fake.attach_calls[-1].attachment_ids == [att_id]
        assert fake.attach_calls[-1].parent_id == forwarded.id
        assert fake.attach_calls[-1].parent_kind == "mail_message"

        _, call_kwargs = mock_send.call_args
        assert call_kwargs["attachments"] == [
            ("numbers.xlsx", "application/vnd.ms-excel", b"XLS-BYTES")
        ]

        row = await session.get(MailMessage, forwarded.id)
        assert row is not None
        assert row.has_attachments is True

        # The source message keeps its own link untouched.
        source_row = await session.get(MailMessage, source.id)
        assert source_row is not None

        await session.rollback()


# ===========================================================================
# 3. Thread detail surfaces attachment descriptors with download URLs
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_thread_detail_includes_attachment_download_urls() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, _user_email = await _insert_org_ws_user(
            session, label="att-thread"
        )
        repo = MailboxRepository(session)
        svc = MailboxService(session)
        fake = _FakeAttachmentService(organization_id=org_id)
        svc._attachments = fake

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="With Attachment",
            counterpart_email="prospect@example.com",
        )
        message = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="prospect@example.com",
            subject="With Attachment",
            snippet="see attached",
            is_read=True,
        )
        assert message is not None

        att_id = fake.seed(name="brochure.pdf", mime_type="application/pdf", data=b"BROCHURE")
        fake.link(att_id, "mail_message", message.id)

        detail = await svc.get_thread(thread.id, owner_user_id=user_id)

        assert len(detail.messages) == 1
        [descriptor] = detail.messages[0].attachments
        assert descriptor.id == att_id
        assert descriptor.name == "brochure.pdf"
        assert descriptor.mime_type == "application/pdf"
        assert descriptor.size_bytes == len(b"BROCHURE")
        assert descriptor.url == f"/api/internal/attachments/{att_id}/download"

        await session.rollback()
