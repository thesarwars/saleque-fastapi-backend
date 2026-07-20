"""Integration tests for ``MailboxService.ingest_inbound`` — EPIC-28 (STORY-081, T10).

Protocol-free (no IMAP/POP3): every test hands raw RFC822 bytes read from a
fixture ``.eml`` file under ``tests/fixtures/mailbox/`` straight to
``ingest_inbound`` — mirrors ``tests/modules/mailbox/test_compose.py``'s
approach (a real Postgres session under RLS bypass exercises the real
``MailboxRepository``), extended with a real ``OrganizationService`` (the
workspace-attribution resolver, STORY-081) and a real ``AttachmentService``
whose storage driver is swapped for an in-memory fake (mirrors
``tests/unit/modules/attachment/test_attachment_service.py``'s
``_MockStorage`` — no filesystem writes from a test run) so the quota check
(``AttachmentService._resolve_quota_bytes`` / ``_check_quota``) still runs
for real against the real ``attachments`` table.

Test inventory
--------------
1. test_references_header_joins_existing_thread — References matches an
   existing rfc_message_id -> the new message joins that thread.
2. test_fresh_subject_creates_new_thread — no References/In-Reply-To and an
   unrelated subject -> a brand-new thread.
3. test_double_delivery_same_message_id_dedupes — the exact same raw bytes
   ingested twice -> a single row; the second call is a silent no-op (denorm
   unchanged).
4. test_multipart_html_text_two_attachments_are_linked — both bodies parsed,
   both attachments uploaded + linked (``has_attachments`` True,
   ``attachments_truncated`` False), recipients (to/cc) persisted.
5. test_quota_exceeded_stores_message_and_truncates_attachments — an
   artificially tiny quota -> the message is still stored, no attachment is
   linked, ``attachments_truncated`` is True.
6. test_disallowed_mime_attachment_skipped_message_still_stored — one part
   with a disallowed MIME type (``text/calendar``) alongside one valid part
   -> the message (subject/body) is still stored, only the valid attachment
   is linked, ``attachments_truncated`` is True (BLOCKER fix: previously
   ``E_INVALID_MIME`` propagated out of ``ingest_inbound`` and the whole
   message was lost).

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is
used only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.modules.mailbox.models import MailMessage, MailThread
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.service import MailboxService
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "mailbox"


def _raw(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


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


async def _member_role_id(session: AsyncSession) -> uuid.UUID:
    result = await session.execute(
        text("SELECT id FROM roles WHERE organization_id IS NULL LIMIT 1")
    )
    return result.scalar_one()


async def _insert_org_ws_user(
    session: AsyncSession, *, label: str, email: str = "me@ingest-test.example.com"
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert user + org + a default workspace + an ACTIVE membership linking
    them — the full scaffold ``OrganizationService.resolve_default_context``
    (STORY-081 inbound workspace attribution) needs. Returns
    (org_id, ws_id, user_id)."""
    user_id = uuid.uuid7()
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    slug = f"{label}-{uuid.uuid4().hex[:8]}"  # uuid4 for random suffix only, not an id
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
            "email": email,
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
            INSERT INTO workspaces
                (id, organization_id, name, slug, is_default, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, true, now(), now())
            """
        ),
        {
            "id": str(ws_id),
            "org_id": str(org_id),
            "name": f"{label} WS",
            "slug": f"ws-{slug}",
        },
    )
    role_id = await _member_role_id(session)
    await session.execute(
        text(
            """
            INSERT INTO memberships
                (id, user_id, organization_id, role_id, status, joined_at, created_at, updated_at)
            VALUES (:id, :user_id, :org_id, :role_id, 'active', now(), now(), now())
            """
        ),
        {
            "id": str(uuid.uuid7()),
            "user_id": str(user_id),
            "org_id": str(org_id),
            "role_id": str(role_id),
        },
    )
    return org_id, ws_id, user_id


async def _insert_email_setup(session: AsyncSession, *, user_id: uuid.UUID) -> uuid.UUID:
    setup_id = uuid.uuid7()
    await session.execute(
        text(
            """
            INSERT INTO inoutbound_email_setup
                (id, user_id, email_address, display_name, is_enabled, created_at, updated_at)
            VALUES (:id, :user_id, :email, :display_name, true, now(), now())
            """
        ),
        {
            "id": str(setup_id),
            "user_id": str(user_id),
            "email": "me@ingest-test.example.com",
            "display_name": "Ingest Test",
        },
    )
    return setup_id


class _FakeStorage:
    """In-memory ``StorageService`` stand-in — no filesystem writes from a test
    run (mirrors ``tests/unit/modules/attachment/test_attachment_service.py``'s
    ``_MockStorage``). The quota check itself stays real (real
    ``attachments`` table row + real ``sum_size_bytes`` query)."""

    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}

    def save(self, workspace_id: str, key_hint: str, fileobj, content_type: str) -> str:
        key = f"{workspace_id}/{uuid.uuid7()}-{key_hint}"
        data = fileobj if isinstance(fileobj, bytes) else fileobj.read()
        self._store[key] = data
        return key

    def open(self, storage_key: str) -> bytes:
        return self._store[storage_key]

    def delete(self, storage_key: str) -> None:
        self._store.pop(storage_key, None)

    def public_url(self, storage_key: str) -> str | None:
        return None


async def _make_account(
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, SimpleNamespace]:
    """Full scaffold + an ``inoutbound_email_setup`` row; returns
    (org_id, ws_id, account) where *account* is the ``(id, user_id)`` shape
    ``ingest_inbound`` reads."""
    org_id, ws_id, user_id = await _insert_org_ws_user(session, label=label)
    setup_id = await _insert_email_setup(session, user_id=user_id)
    return org_id, ws_id, SimpleNamespace(id=setup_id, user_id=user_id)


# ===========================================================================
# 1. References header joins an existing thread
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_references_header_joins_existing_thread() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, account = await _make_account(session, label="ref-join")
        repo = MailboxRepository(session)

        existing_thread = await repo.resolve_or_create_thread(
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=account.user_id,
            subject="Quarterly Numbers",
            counterpart_email="prospect@example.com",
        )
        original = await repo.insert_message(
            thread_id=existing_thread.id,
            organization_id=org_id,
            workspace_id=ws_id,
            owner_user_id=account.user_id,
            direction="outbound",
            folder="sent",
            from_email="me@ingest-test.example.com",
            subject="Quarterly Numbers",
            snippet="Here are the numbers",
            rfc_message_id="<original-001@example.com>",
            is_read=True,
        )
        assert original is not None

        svc = MailboxService(session)
        message = await svc.ingest_inbound(_raw("reply_thread.eml"), account)

        assert message is not None
        assert message.thread_id == existing_thread.id
        assert message.direction == "inbound"
        assert message.folder == "inbox"
        assert message.is_read is False
        assert message.is_important is False
        assert message.in_reply_to == "<original-001@example.com>"
        assert message.from_email == "prospect@example.com"
        assert message.from_name == "Prospect Person"

        thread_row = await session.get(MailThread, existing_thread.id)
        assert thread_row is not None
        assert thread_row.message_count == 2

        await session.rollback()


# ===========================================================================
# 2. Fresh/unrelated subject -> a brand-new thread
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_fresh_subject_creates_new_thread() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, account = await _make_account(session, label="fresh")

        svc = MailboxService(session)
        message = await svc.ingest_inbound(_raw("fresh_thread.eml"), account)

        assert message is not None
        assert message.subject == "Totally unrelated topic"

        threads = (
            await session.execute(
                select(MailThread).where(MailThread.owner_user_id == account.user_id)
            )
        ).scalars().all()
        assert len(threads) == 1
        assert threads[0].id == message.thread_id
        assert threads[0].organization_id == org_id
        assert threads[0].workspace_id == ws_id
        assert threads[0].message_count == 1

        await session.rollback()


# ===========================================================================
# 3. Same Message-ID delivered twice -> single row, denorm unchanged
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_double_delivery_same_message_id_dedupes() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        _org_id, _ws_id, account = await _make_account(session, label="dupe")
        svc = MailboxService(session)
        raw = _raw("fresh_thread.eml")

        first = await svc.ingest_inbound(raw, account)
        assert first is not None

        second = await svc.ingest_inbound(raw, account)
        assert second is None

        rows = (
            await session.execute(
                select(MailMessage).where(MailMessage.owner_user_id == account.user_id)
            )
        ).scalars().all()
        assert len(rows) == 1

        thread_row = await session.get(MailThread, first.thread_id)
        assert thread_row is not None
        assert thread_row.message_count == 1, "Duplicate delivery must not bump the denorm"

        await session.rollback()


# ===========================================================================
# 4. Multipart HTML + text + 2 attachments — both bodies + both files linked
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_multipart_html_text_two_attachments_are_linked() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        _org_id, ws_id, account = await _make_account(session, label="attach")
        svc = MailboxService(session)
        svc._attachments._storage = _FakeStorage()

        message = await svc.ingest_inbound(_raw("with_attachments.eml"), account)

        assert message is not None
        assert message.body_html == "<p>Please see the two attached files.</p>\n"
        assert message.body_text == "Please see the two attached files.\n"
        assert message.has_attachments is True
        assert message.attachments_truncated is False

        repo = MailboxRepository(session)
        recipients_by_message = await repo.list_recipients_for_messages(
            message_ids=[message.id], owner_user_id=account.user_id
        )
        recipients = recipients_by_message[message.id]
        assert {r.email for r in recipients if r.kind == "to"} == {"me@ingest-test.example.com"}
        assert {r.email for r in recipients if r.kind == "cc"} == {"colleague@example.com"}

        linked = await svc._attachments.list(
            workspace_id=ws_id,
            caller_user_id=account.user_id,
            parent_kind="mail_message",
            parent_id=message.id,
        )
        assert {a.name for a in linked.items} == {"report.txt", "notes.txt"}
        assert linked.total == 2

        await session.rollback()


# ===========================================================================
# 5. Over-quota inbound attachment — message kept, files skipped, flagged
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_quota_exceeded_stores_message_and_truncates_attachments() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        _org_id, ws_id, account = await _make_account(session, label="quota")
        svc = MailboxService(session)
        svc._attachments._storage = _FakeStorage()
        # Tinier than even the first 5-byte attachment -> exceeded immediately.
        svc._attachments._resolve_quota_bytes = AsyncMock(return_value=1)

        message = await svc.ingest_inbound(_raw("with_attachments.eml"), account)

        assert message is not None, "The message itself must still be stored"
        assert message.body_text == "Please see the two attached files.\n"
        assert message.has_attachments is False
        assert message.attachments_truncated is True

        linked = await svc._attachments.list(
            workspace_id=ws_id,
            caller_user_id=account.user_id,
            parent_kind="mail_message",
            parent_id=message.id,
        )
        assert linked.items == []

        await session.rollback()


# ===========================================================================
# 6. Disallowed-MIME inbound attachment — message kept, only that part skipped
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_disallowed_mime_attachment_skipped_message_still_stored() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        _org_id, ws_id, account = await _make_account(session, label="badmime")
        svc = MailboxService(session)
        svc._attachments._storage = _FakeStorage()

        message = await svc.ingest_inbound(_raw("with_disallowed_attachment.eml"), account)

        assert message is not None, "One unstorable attachment must never drop the message"
        assert message.subject == "Meeting invite plus notes"
        assert message.body_text == "Please see the invite and my notes attached.\n"
        assert message.attachments_truncated is True

        linked = await svc._attachments.list(
            workspace_id=ws_id,
            caller_user_id=account.user_id,
            parent_kind="mail_message",
            parent_id=message.id,
        )
        assert {a.name for a in linked.items} == {"notes.txt"}, (
            "the valid attachment must still be linked; the disallowed-MIME "
            "part (invite.ics) must be skipped, not linked"
        )

        await session.rollback()
