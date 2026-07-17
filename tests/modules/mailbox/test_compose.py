"""Integration tests for MailboxService compose/reply/forward — EPIC-28 (STORY-079).

Runs against a real Postgres session under RLS bypass (mirrors
``tests/modules/mailbox/test_repository.py``'s approach — this story's
service orchestrates the same repository whose threading/denorm rules are
already unit-covered there). The only thing mocked is the SMTP boundary:
``EmailSetupService.send_email`` is patched at its definition
(``app.modules.email_setup.service.EmailSetupService.send_email``), which is
the correct patch target regardless of ``MailboxService``'s lazy in-function
import (the lazy import binds the same class object).

Test inventory
--------------
1.  test_compose_send_happy_path_lands_in_sent — mocked send_email returns a
    Message-ID -> Sent folder, rfc_message_id stored, is_read True.
2.  test_compose_send_failure_persists_draft_then_retry_succeeds — SMTP
    failure -> row stays in Drafts with send_error set (one row); a second
    compose() call with the same draft id succeeds -> moves to Sent, same
    row (no duplicate).
3.  test_reply_joins_source_thread_and_threading_headers — reply joins the
    source's thread_id; In-Reply-To == source rfc_message_id; References
    extended.
4.  test_reply_vs_reply_all_recipients — single reply targets sender only;
    reply_all adds original To (self excluded) and preserves Cc, also
    excluding self when the caller was Cc'd on the original (T14 review).
5.  test_compose_draft_dedupe_on_resave — re-saving the same draft id twice
    updates the same row (no second row), latest content wins.
6.  test_bcc_never_serialized_on_a_non_outbound_view — compose's own bcc is
    visible on the owner's outbound message, but never on an inbound
    (received) message view, even if a bcc row exists there.
7.  test_compose_send_no_enabled_smtp_422 — no active/enabled SMTP setup ->
    422 E_VALIDATION with the UI-facing settings message; nothing persisted.
8.  test_compose_send_invalid_address_422_names_field — a malformed address
    in "to" -> 422 E_VALIDATION naming the field.
9.  test_forward_creates_new_thread_with_quote — forward never joins the
    source thread; body carries the quoted forwarded-message block.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is
used only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import pytest
from app.core.exceptions import AppError
from app.modules.mailbox.models import MailMessage, MailRecipient, MailThread
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.schemas import MailComposeIn, MailForwardIn, MailReplyIn
from app.modules.mailbox.service import MailboxService
from sqlalchemy import select, text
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
    user_email = email or f"{slug}@mbx-compose-test.example.com"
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
    email_address: str = "me@mbx-compose-test.example.com",
    is_enabled: bool = True,
    with_smtp: bool = True,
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
            "smtp_host": "smtp.mbx-compose-test.example.com" if with_smtp else None,
            "smtp_port": 587 if with_smtp else None,
            "smtp_username": "smtpuser" if with_smtp else None,
            "smtp_password": "ciphertext" if with_smtp else None,
            "smtp_security": "starttls" if with_smtp else None,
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
# 1. Compose+send happy path -> Sent
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_send_happy_path_lands_in_sent() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="send-ok")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        svc = MailboxService(session)

        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<generated-id@example.com>")):
            result = await svc.compose(
                _compose_payload(to=["recipient@example.com"], cc=["cc@example.com"]),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name="Fallback Name",
            )

        assert result.folder == "sent"
        assert result.is_read is True
        assert result.send_error is None

        row = await session.get(MailMessage, result.id)
        assert row is not None
        assert row.folder == "sent"
        assert row.rfc_message_id == "<generated-id@example.com>"
        assert row.is_read is True
        assert row.sent_at is not None

        sent_count = (
            await session.execute(
                select(MailMessage).where(
                    MailMessage.owner_user_id == user_id, MailMessage.folder == "sent"
                )
            )
        ).scalars().all()
        assert len(sent_count) == 1

        await session.rollback()


# ===========================================================================
# 2. SMTP failure persists a Drafts row with send_error; retry succeeds
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_send_failure_persists_draft_then_retry_succeeds() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="send-fail")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        svc = MailboxService(session)

        with patch(
            _SEND_EMAIL_PATH, new=AsyncMock(side_effect=ConnectionRefusedError("boom"))
        ):
            failed = await svc.compose(
                _compose_payload(),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        assert failed.folder == "drafts"
        assert failed.send_error == "boom"

        # Only one row exists for this owner — the failed send never lost
        # the message, and never duplicated it either.
        all_rows = (
            await session.execute(
                select(MailMessage).where(MailMessage.owner_user_id == user_id)
            )
        ).scalars().all()
        assert len(all_rows) == 1
        draft_id = all_rows[0].id

        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<retry-ok@example.com>")):
            retried = await svc.compose(
                _compose_payload(id=draft_id),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        assert retried.id == draft_id
        assert retried.folder == "sent"
        assert retried.send_error is None

        retried_row = await session.get(MailMessage, draft_id)
        assert retried_row is not None
        assert retried_row.rfc_message_id == "<retry-ok@example.com>"

        all_rows_after = (
            await session.execute(
                select(MailMessage).where(MailMessage.owner_user_id == user_id)
            )
        ).scalars().all()
        assert len(all_rows_after) == 1, "Retry must update the same row, not insert a new one"

        await session.rollback()


# ===========================================================================
# 3. Reply threading — joins source thread, In-Reply-To / References
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reply_joins_source_thread_and_threading_headers() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="reply-thr")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Original Subject",
            counterpart_email="prospect@example.com",
        )
        source_rfc_id = f"<{uuid.uuid4().hex}@example.com>"
        source = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="prospect@example.com",
            subject="Original Subject",
            snippet="Hi there",
            rfc_message_id=source_rfc_id,
            is_read=True,
        )
        assert source is not None

        svc = MailboxService(session)
        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<reply-id@example.com>")):
            result = await svc.reply(
                source.id,
                MailReplyIn(reply_all=False, body_html="<p>Thanks!</p>", body_text="Thanks!"),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        assert result.thread_id == thread.id
        assert result.subject == "Re: Original Subject"

        row = await session.get(MailMessage, result.id)
        assert row is not None
        assert row.in_reply_to == source_rfc_id
        assert row.references_header == source_rfc_id

        recipients = (
            await session.execute(
                select(MailRecipient).where(MailRecipient.message_id == row.id)
            )
        ).scalars().all()
        assert [r.email for r in recipients if r.kind == "to"] == ["prospect@example.com"]

        await session.rollback()


# ===========================================================================
# 4. Reply vs reply-all recipient computation
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reply_vs_reply_all_recipients() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(
            session, label="reply-all", email="me@mbx-compose-test.example.com"
        )
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        repo = MailboxRepository(session)

        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Team Thread",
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
            subject="Team Thread",
            snippet="See attached",
            rfc_message_id=f"<{uuid.uuid4().hex}@example.com>",
            is_read=True,
            recipients=[
                {"kind": "to", "email": user_email},
                {"kind": "to", "email": "colleague@example.com"},
                {"kind": "cc", "email": "boss@example.com"},
                # The caller was ALSO Cc'd on the original — reply-all must
                # not re-add self via Cc either (T14 review).
                {"kind": "cc", "email": user_email},
            ],
        )
        assert source is not None

        svc = MailboxService(session)

        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<single@example.com>")):
            single = await svc.reply(
                source.id,
                MailReplyIn(reply_all=False, body_html="<p>Ok</p>"),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        assert [r.email for r in single.to] == ["prospect@example.com"]
        assert single.cc == []

        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<all@example.com>")):
            reply_all = await svc.reply(
                source.id,
                MailReplyIn(reply_all=True, body_html="<p>Ok all</p>"),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        to_emails = {r.email for r in reply_all.to}
        assert to_emails == {"prospect@example.com", "colleague@example.com"}
        assert user_email not in to_emails, "Self must be excluded from reply-all's To"

        cc_emails = [r.email for r in reply_all.cc]
        assert cc_emails == ["boss@example.com"]
        assert user_email not in cc_emails, "Self must be excluded from reply-all's Cc too"

        await session.rollback()


# ===========================================================================
# 5. Draft dedupe — re-saving the same draft id updates in place
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_draft_dedupe_on_resave() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="draft-dd")
        svc = MailboxService(session)

        first = await svc.compose(
            _compose_payload(draft=True, subject="First cut", body_html="<p>v1</p>"),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert first.folder == "drafts"

        second = await svc.compose(
            _compose_payload(
                id=first.id, draft=True, subject="Second cut", body_html="<p>v2</p>"
            ),
            owner_user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            fallback_email=user_email,
            fallback_name=None,
        )
        assert second.id == first.id
        assert second.subject == "Second cut"
        assert second.body_html == "<p>v2</p>"

        all_rows = (
            await session.execute(
                select(MailMessage).where(MailMessage.owner_user_id == user_id)
            )
        ).scalars().all()
        assert len(all_rows) == 1, "Re-saving a draft must update the same row"
        assert all_rows[0].subject == "Second cut"

        await session.rollback()


# ===========================================================================
# 6. BCC exclusion — never serialized on a non-outbound view
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bcc_never_serialized_on_a_non_outbound_view() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="bcc")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        svc = MailboxService(session)

        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<bcc-id@example.com>")):
            sent = await svc.compose(
                _compose_payload(bcc=["secret@example.com"]),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        # The owner's own outbound message DOES show its own bcc.
        assert [r.email for r in sent.bcc] == ["secret@example.com"]

        # An inbound (received) message that — hypothetically — carries a
        # bcc row (e.g. defensive-against-bad-ingest-data) must never
        # surface it, regardless of how that row got there.
        repo = MailboxRepository(session)
        thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Inbound With Stray Bcc",
            counterpart_email="them@example.com",
        )
        inbound = await repo.insert_message(
            thread_id=thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="them@example.com",
            subject="Inbound With Stray Bcc",
            snippet="hi",
            recipients=[{"kind": "bcc", "email": "should-never-show@example.com"}],
        )
        assert inbound is not None

        detail = await svc.get_thread(thread.id, owner_user_id=user_id)
        assert detail.messages[0].bcc == []

        await session.rollback()


# ===========================================================================
# 7. 422 when no enabled SMTP setup
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_send_no_enabled_smtp_422() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="no-smtp")
        svc = MailboxService(session)

        with pytest.raises(AppError) as exc_info:
            await svc.compose(
                _compose_payload(),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        assert exc_info.value.code == "E_VALIDATION"
        assert exc_info.value.status_code == 422
        assert "Configure outgoing mail in Settings" in exc_info.value.message

        all_rows = (
            await session.execute(
                select(MailMessage).where(MailMessage.owner_user_id == user_id)
            )
        ).scalars().all()
        assert all_rows == [], "Nothing should be persisted when SMTP isn't configured"

        await session.rollback()


# ===========================================================================
# 8. 422 on a malformed address, naming the field
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_compose_send_invalid_address_422_names_field() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="bad-addr")
        svc = MailboxService(session)

        with pytest.raises(AppError) as exc_info:
            await svc.compose(
                _compose_payload(to=["not-an-email"]),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )
        assert exc_info.value.code == "E_VALIDATION"
        assert exc_info.value.status_code == 422
        assert "'to'" in exc_info.value.message

        await session.rollback()


# ===========================================================================
# 9. Forward creates a new thread with the quoted forwarded-message block
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_forward_creates_new_thread_with_quote() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id, user_email = await _insert_org_ws_user(session, label="fwd")
        await _insert_email_setup(session, user_id=user_id, email_address=user_email)
        repo = MailboxRepository(session)

        source_thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            subject="Quarterly Report",
            counterpart_email="prospect@example.com",
        )
        source = await repo.insert_message(
            thread_id=source_thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=user_id,
            direction="inbound",
            folder="inbox",
            from_email="prospect@example.com",
            from_name="Prospect Person",
            subject="Quarterly Report",
            body_html="<p>Numbers attached</p>",
            body_text="Numbers attached",
            snippet="Numbers attached",
            is_read=True,
        )
        assert source is not None

        svc = MailboxService(session)
        with patch(_SEND_EMAIL_PATH, new=AsyncMock(return_value="<fwd-id@example.com>")):
            forwarded = await svc.forward(
                source.id,
                MailForwardIn(to=["newperson@example.com"], body_html="<p>FYI</p>"),
                owner_user_id=user_id,
                organization_id=org_id,
                workspace_id=ws_id,
                fallback_email=user_email,
                fallback_name=None,
            )

        assert forwarded.subject == "Fwd: Quarterly Report"
        assert forwarded.thread_id != source_thread.id, "Forward must start a NEW thread"
        assert "---------- Forwarded message ----------" in (forwarded.body_html or "")
        assert [r.email for r in forwarded.to] == ["newperson@example.com"]

        row = await session.get(MailMessage, forwarded.id)
        assert row is not None
        assert row.in_reply_to is None

        thread_count = (
            await session.execute(
                select(MailThread).where(MailThread.owner_user_id == user_id)
            )
        ).scalars().all()
        assert len(thread_count) == 2

        await session.rollback()
