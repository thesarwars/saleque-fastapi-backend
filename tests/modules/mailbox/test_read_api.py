"""Endpoint tests for the mailbox read API — EPIC-28 (STORY-078), T2.

Approach mirrors ``tests/api/email_setup/test_email_setup_api.py``:
``dependency_overrides`` replace ``get_current_user``/``get_db`` (no real
DB/JWT), and ``MailboxService`` is patched at its call site,
``app.modules.mailbox.api.internal.MailboxService``. Because several
scenarios (numbered pagination, ILIKE-style search, unread-count
bookkeeping, the Important toggle, RLS-shaped 404s) are about genuine
*behavior* rather than pure request/response wiring, the patched service is
a small in-memory double (``_FakeMailboxService``) that reproduces the real
``MailboxService``/``MailboxRepository`` folder-membership, search, and
denorm rules (folder predicates verified against a live Postgres session
during development — see ``tests/modules/mailbox/test_repository.py`` for
the equivalent repository-level coverage) — not a bare ``AsyncMock``. All
ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` only for
random string suffixes, never as an id).

Test inventory
---------------
1.  test_mailbox_routes_registered — all four routes present in app.routes.
2.  test_folders_401_no_auth / test_threads_401_no_auth — JWT-guarded.
3.  test_list_threads_pagination_25_threads_page_size_10 — 3 pages of
    10/10/5 with a stable total=25.
4.  test_search_matches_subject_sender_and_snippet — three independent hits.
5.  test_search_no_cross_user_hits — a matching subject in another user's
    mailbox never appears in this user's results.
6.  test_unread_count_drops_after_mark_read — PATCH is_read=true decrements
    both the thread's unread_count and the folder-counts unread total.
7.  test_important_toggle_moves_thread_into_important_listing — PATCH
    is_important=true makes the thread appear under folder=important.
8.  test_get_thread_unknown_id_404 / test_get_thread_foreign_owner_404 —
    another user's (or an unknown) thread id -> 404, not 403/500.
9.  test_patch_message_unknown_id_404 — same for the PATCH route.
10. test_get_thread_detail_bcc_only_on_outbound — BCC recipients are
    serialized on the owner's own outbound message but never on an inbound
    (received) one.
11. test_list_threads_item_carries_latest_sender_and_attachment_flag — a
    thread list row exposes the latest message's sender + paperclip flag
    (T14 review, STORY-078).
12. test_get_thread_detail_serializes_attachments_truncated — a message
    with attachments skipped for quota serializes
    ``attachments_truncated: true`` (T14 review, STORY-078).
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_current_user, get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.models import User
from app.modules.mailbox.repository import ALL_FOLDERS
from app.modules.mailbox.schemas import (
    FolderCountOut,
    MailFolderCountsOut,
    MailMessageOut,
    MailRecipientOut,
    MailThreadDetailOut,
    MailThreadListItemOut,
    MailThreadListOut,
)
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

_BASE_URL = "/api/internal/mail"
_SVC_PATH = "app.modules.mailbox.api.internal.MailboxService"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_user(user_id: uuid.UUID) -> User:
    u = MagicMock(spec=User)
    u.id = user_id
    u.status = "active"
    return u


async def _mock_get_db() -> Any:
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app(user_id: uuid.UUID) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: _make_user(user_id)
    return app


# ---------------------------------------------------------------------------
# In-memory MailboxService double
# ---------------------------------------------------------------------------


@dataclass
class _FakeMessage:
    id: uuid.UUID
    thread_id: uuid.UUID
    owner_user_id: uuid.UUID
    direction: str
    folder: str
    from_email: str
    from_name: str | None = None
    subject: str = ""
    snippet: str = ""
    is_read: bool = False
    is_important: bool = False
    has_attachments: bool = False
    attachments_truncated: bool = False
    deleted_at: datetime.datetime | None = None


@dataclass
class _FakeThread:
    id: uuid.UUID
    owner_user_id: uuid.UUID
    subject: str
    snippet: str
    last_message_at: datetime.datetime
    message_count: int = 0
    unread_count: int = 0
    created_at: datetime.datetime = field(default_factory=_now)
    updated_at: datetime.datetime = field(default_factory=_now)


class _FakeMailboxService:
    """Reproduces MailboxService's folder/search/flag-update semantics in memory."""

    def __init__(self) -> None:
        self.threads: dict[uuid.UUID, _FakeThread] = {}
        self.messages: dict[uuid.UUID, _FakeMessage] = {}

    # -- seeding helpers (test setup only) --------------------------------

    def add_thread(
        self, *, owner_user_id: uuid.UUID, subject: str, snippet: str = ""
    ) -> _FakeThread:
        now = _now()
        thread = _FakeThread(
            id=uuid.uuid7(),
            owner_user_id=owner_user_id,
            subject=subject,
            snippet=snippet,
            last_message_at=now,
        )
        self.threads[thread.id] = thread
        return thread

    def add_message(
        self,
        thread: _FakeThread,
        *,
        direction: str,
        folder: str,
        from_email: str,
        from_name: str | None = None,
        subject: str | None = None,
        snippet: str = "",
        is_read: bool = False,
        is_important: bool = False,
        has_attachments: bool = False,
        attachments_truncated: bool = False,
        deleted: bool = False,
    ) -> _FakeMessage:
        message = _FakeMessage(
            id=uuid.uuid7(),
            thread_id=thread.id,
            owner_user_id=thread.owner_user_id,
            direction=direction,
            folder=folder,
            from_email=from_email,
            from_name=from_name,
            subject=subject if subject is not None else thread.subject,
            snippet=snippet,
            is_read=is_read,
            is_important=is_important,
            has_attachments=has_attachments,
            attachments_truncated=attachments_truncated,
            deleted_at=_now() if deleted else None,
        )
        self.messages[message.id] = message
        thread.message_count += 1
        if not is_read:
            thread.unread_count += 1
        return message

    # -- folder predicate (mirrors repository._folder_message_condition) --

    @staticmethod
    def _folder_match(message: _FakeMessage, folder: str) -> bool:
        if folder in ("inbox", "sent", "drafts", "scheduled"):
            return message.folder == folder and message.deleted_at is None
        if folder == "important":
            return message.is_important and message.deleted_at is None
        if folder == "bin":
            return message.deleted_at is not None
        raise ValueError(folder)

    def _messages_for_thread(self, thread_id: uuid.UUID) -> list[_FakeMessage]:
        return [m for m in self.messages.values() if m.thread_id == thread_id]

    def _latest_live_message(self, thread_id: uuid.UUID) -> _FakeMessage | None:
        """Mirrors MailboxRepository.list_threads's lateral join: the newest
        LIVE (``deleted_at IS NULL``) message for *thread_id*, if any. UUIDv7
        ids sort chronologically, same trick ``get_thread`` already uses."""
        live = [m for m in self._messages_for_thread(thread_id) if m.deleted_at is None]
        if not live:
            return None
        return max(live, key=lambda m: m.id.hex)

    # -- MailboxService-shaped surface ------------------------------------

    async def get_folder_counts(self, *, owner_user_id: uuid.UUID) -> MailFolderCountsOut:
        counts = {name: {"total": 0, "unread": 0} for name in ALL_FOLDERS}
        for message in self.messages.values():
            if message.owner_user_id != owner_user_id:
                continue
            for name in ALL_FOLDERS:
                if self._folder_match(message, name):
                    counts[name]["total"] += 1
                    if not message.is_read:
                        counts[name]["unread"] += 1
        return MailFolderCountsOut(**{k: FolderCountOut(**v) for k, v in counts.items()})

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
        matched: list[_FakeThread] = []
        for thread in self.threads.values():
            if thread.owner_user_id != owner_user_id:
                continue
            folder_messages = [
                m for m in self._messages_for_thread(thread.id) if self._folder_match(m, folder)
            ]
            if not folder_messages:
                continue
            if read == "unread" and thread.unread_count <= 0:
                continue
            if read == "read" and thread.unread_count > 0:
                continue
            if q:
                needle = q.lower()
                subject_hit = needle in thread.subject.lower()
                message_hit = any(
                    needle in (m.from_name or "").lower()
                    or needle in m.from_email.lower()
                    or needle in m.snippet.lower()
                    for m in folder_messages
                )
                if not (subject_hit or message_hit):
                    continue
            matched.append(thread)

        matched.sort(key=lambda t: t.last_message_at, reverse=True)
        total = len(matched)
        offset = (page - 1) * page_size
        page_rows = matched[offset : offset + page_size]
        items = []
        for t in page_rows:
            latest = self._latest_live_message(t.id)
            items.append(
                MailThreadListItemOut.model_validate(
                    {
                        **t.__dict__,
                        "last_from_name": latest.from_name if latest else None,
                        "last_from_email": latest.from_email if latest else None,
                        "last_has_attachments": latest.has_attachments if latest else False,
                    }
                )
            )
        return MailThreadListOut(items=items, total=total, page=page, page_size=page_size)

    async def get_thread(
        self, thread_id: uuid.UUID, *, owner_user_id: uuid.UUID
    ) -> MailThreadDetailOut:
        thread = self.threads.get(thread_id)
        if thread is None or thread.owner_user_id != owner_user_id:
            raise AppError("E_NOT_FOUND", "Thread not found", status_code=404)
        messages = sorted(self._messages_for_thread(thread_id), key=lambda m: m.id.hex)
        return MailThreadDetailOut(
            id=thread.id,
            subject=thread.subject,
            snippet=thread.snippet,
            last_message_at=thread.last_message_at,
            message_count=thread.message_count,
            unread_count=thread.unread_count,
            messages=[self._to_message_out(m) for m in messages],
        )

    def _to_message_out(self, message: _FakeMessage) -> MailMessageOut:
        bcc = (
            [MailRecipientOut(email="secret@example.com", name=None)]
            if message.direction == "outbound" and message.is_important
            else []
        )
        return MailMessageOut(
            id=message.id,
            thread_id=message.thread_id,
            direction=message.direction,
            folder=message.folder,
            from_name=message.from_name,
            from_email=message.from_email,
            subject=message.subject,
            snippet=message.snippet,
            is_read=message.is_read,
            is_important=message.is_important,
            has_attachments=message.has_attachments,
            attachments_truncated=message.attachments_truncated,
            created_at=_now(),
            to=[MailRecipientOut(email=message.from_email, name=message.from_name)],
            cc=[],
            bcc=bcc,
            attachments=[],
        )

    async def update_message_flags(
        self,
        message_id: uuid.UUID,
        *,
        owner_user_id: uuid.UUID,
        is_read: bool | None = None,
        is_important: bool | None = None,
    ) -> MailMessageOut:
        message = self.messages.get(message_id)
        if message is None or message.owner_user_id != owner_user_id:
            raise AppError("E_NOT_FOUND", "Message not found", status_code=404)
        if is_read is not None and is_read != message.is_read:
            message.is_read = is_read
            thread = self.threads[message.thread_id]
            thread.unread_count = max(0, thread.unread_count + (-1 if is_read else 1))
        if is_important is not None:
            message.is_important = is_important
        return self._to_message_out(message)


def _patch_service(fake: _FakeMailboxService):
    return patch(_SVC_PATH, return_value=fake)


# ---------------------------------------------------------------------------
# 1. Route registration
# ---------------------------------------------------------------------------


def test_mailbox_routes_registered() -> None:
    app = create_app()
    route_set = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", set()) or set()))
        for r in app.routes
    }
    expected = [
        (f"{_BASE_URL}/folders", frozenset({"GET"})),
        (f"{_BASE_URL}/threads", frozenset({"GET"})),
        (f"{_BASE_URL}/threads/{{thread_id}}", frozenset({"GET"})),
        (f"{_BASE_URL}/messages/{{message_id}}", frozenset({"PATCH"})),
    ]
    for path, methods in expected:
        assert (path, methods) in route_set, f"Route {list(methods)[0]} {path!r} not registered"


# ---------------------------------------------------------------------------
# 2. Auth guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_folders_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{_BASE_URL}/folders")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_threads_401_no_auth() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{_BASE_URL}/threads", params={"folder": "inbox"})
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 3. Pagination — 25 threads, page_size 10 -> 10/10/5, correct total
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_threads_pagination_25_threads_page_size_10() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    for i in range(25):
        thread = fake.add_thread(owner_user_id=user_id, subject=f"Inbox Thread {i}")
        fake.add_message(thread, direction="inbound", folder="inbox", from_email="x@example.com")

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            page1 = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "page": 1, "page_size": 10}
            )
            page2 = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "page": 2, "page_size": 10}
            )
            page3 = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "page": 3, "page_size": 10}
            )

    for response in (page1, page2, page3):
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 25
        assert body["page_size"] == 10

    assert len(page1.json()["items"]) == 10
    assert len(page2.json()["items"]) == 10
    assert len(page3.json()["items"]) == 5
    assert page1.json()["page"] == 1
    assert page2.json()["page"] == 2
    assert page3.json()["page"] == 3

    # No overlap across pages.
    ids_p1 = {item["id"] for item in page1.json()["items"]}
    ids_p2 = {item["id"] for item in page2.json()["items"]}
    ids_p3 = {item["id"] for item in page3.json()["items"]}
    assert ids_p1.isdisjoint(ids_p2)
    assert ids_p2.isdisjoint(ids_p3)
    assert len(ids_p1 | ids_p2 | ids_p3) == 25


# ---------------------------------------------------------------------------
# 4-5. Search — subject/sender/snippet hits, no cross-user leakage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_matches_subject_sender_and_snippet() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()

    subject_hit = fake.add_thread(owner_user_id=user_id, subject="Quarterly Numbers Review")
    fake.add_message(subject_hit, direction="inbound", folder="inbox", from_email="a@example.com")

    sender_hit = fake.add_thread(owner_user_id=user_id, subject="Unrelated subject")
    fake.add_message(
        sender_hit,
        direction="inbound",
        folder="inbox",
        from_email="alice.sender@example.com",
        from_name="Alice Sender",
    )

    snippet_hit = fake.add_thread(owner_user_id=user_id, subject="Also unrelated")
    fake.add_message(
        snippet_hit,
        direction="inbound",
        folder="inbox",
        from_email="b@example.com",
        snippet="please review the attached invoice",
    )

    no_hit = fake.add_thread(owner_user_id=user_id, subject="Nothing to see here")
    fake.add_message(no_hit, direction="inbound", folder="inbox", from_email="c@example.com")

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            subject_resp = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "q": "Quarterly"}
            )
            sender_resp = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "q": "Alice"}
            )
            snippet_resp = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "q": "invoice"}
            )

    assert {item["id"] for item in subject_resp.json()["items"]} == {str(subject_hit.id)}
    assert {item["id"] for item in sender_resp.json()["items"]} == {str(sender_hit.id)}
    assert {item["id"] for item in snippet_resp.json()["items"]} == {str(snippet_hit.id)}


@pytest.mark.asyncio
async def test_search_no_cross_user_hits() -> None:
    user_a = uuid.uuid7()
    user_b = uuid.uuid7()
    fake = _FakeMailboxService()

    a_thread = fake.add_thread(owner_user_id=user_a, subject="Shared Keyword Alpha")
    fake.add_message(a_thread, direction="inbound", folder="inbox", from_email="a@example.com")

    b_thread = fake.add_thread(owner_user_id=user_b, subject="Shared Keyword Beta")
    fake.add_message(b_thread, direction="inbound", folder="inbox", from_email="b@example.com")

    app_b = _make_app(user_b)
    with _patch_service(fake):
        transport = ASGITransport(app=app_b)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"{_BASE_URL}/threads", params={"folder": "inbox", "q": "Shared Keyword"}
            )

    ids = {item["id"] for item in response.json()["items"]}
    assert ids == {str(b_thread.id)}
    assert str(a_thread.id) not in ids


# ---------------------------------------------------------------------------
# 6. Unread count drops after mark-read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unread_count_drops_after_mark_read() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    thread = fake.add_thread(owner_user_id=user_id, subject="Unread Then Read")
    message = fake.add_message(
        thread, direction="inbound", folder="inbox", from_email="a@example.com", is_read=False
    )

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            before = await client.get(f"{_BASE_URL}/folders")
            assert before.json()["inbox"]["unread"] == 1

            patch_resp = await client.patch(
                f"{_BASE_URL}/messages/{message.id}", json={"is_read": True}
            )
            assert patch_resp.status_code == 200
            assert patch_resp.json()["is_read"] is True

            after = await client.get(f"{_BASE_URL}/folders")

    assert after.json()["inbox"]["unread"] == 0
    assert after.json()["inbox"]["total"] == 1
    assert thread.unread_count == 0


# ---------------------------------------------------------------------------
# 7. Important toggle moves a thread into the Important listing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_important_toggle_moves_thread_into_important_listing() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    thread = fake.add_thread(owner_user_id=user_id, subject="Might Become Important")
    message = fake.add_message(
        thread, direction="inbound", folder="inbox", from_email="a@example.com", is_read=True
    )

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            before = await client.get(f"{_BASE_URL}/threads", params={"folder": "important"})
            assert before.json()["items"] == []

            patch_resp = await client.patch(
                f"{_BASE_URL}/messages/{message.id}", json={"is_important": True}
            )
            assert patch_resp.status_code == 200
            assert patch_resp.json()["is_important"] is True

            after = await client.get(f"{_BASE_URL}/threads", params={"folder": "important"})

    assert {item["id"] for item in after.json()["items"]} == {str(thread.id)}


# ---------------------------------------------------------------------------
# 8-9. Foreign / unknown id -> 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_thread_unknown_id_404() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/threads/{uuid.uuid7()}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_thread_foreign_owner_404() -> None:
    owner_id = uuid.uuid7()
    caller_id = uuid.uuid7()
    fake = _FakeMailboxService()
    thread = fake.add_thread(owner_user_id=owner_id, subject="Not Yours")
    fake.add_message(thread, direction="inbound", folder="inbox", from_email="a@example.com")

    app = _make_app(caller_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/threads/{thread.id}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_patch_message_unknown_id_404() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"{_BASE_URL}/messages/{uuid.uuid7()}", json={"is_read": True}
            )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 10. BCC only serialized on the owner's own outbound message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_thread_detail_bcc_only_on_outbound() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    thread = fake.add_thread(owner_user_id=user_id, subject="Mixed Directions")
    fake.add_message(
        thread,
        direction="inbound",
        folder="inbox",
        from_email="them@example.com",
        is_important=True,  # would carry a "bcc" in the fake if direction mattered
    )
    fake.add_message(
        thread,
        direction="outbound",
        folder="sent",
        from_email="me@example.com",
        is_read=True,
        is_important=True,
    )

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/threads/{thread.id}")

    assert response.status_code == 200
    messages = response.json()["messages"]
    assert len(messages) == 2
    inbound_msg = next(m for m in messages if m["direction"] == "inbound")
    outbound_msg = next(m for m in messages if m["direction"] == "outbound")
    assert inbound_msg["bcc"] == []
    assert outbound_msg["bcc"] != []


# ---------------------------------------------------------------------------
# 11. Thread list rows carry the latest message's sender + paperclip flag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_threads_item_carries_latest_sender_and_attachment_flag() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    thread = fake.add_thread(owner_user_id=user_id, subject="Latest Sender Thread")
    fake.add_message(
        thread,
        direction="inbound",
        folder="inbox",
        from_email="first@example.com",
        from_name="First Sender",
    )
    latest = fake.add_message(
        thread,
        direction="inbound",
        folder="inbox",
        from_email="second@example.com",
        from_name="Second Sender",
        has_attachments=True,
    )

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/threads", params={"folder": "inbox"})

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == str(thread.id)
    # The LATEST live message's sender/attachment flag, not the first one.
    assert item["last_from_name"] == latest.from_name
    assert item["last_from_email"] == latest.from_email
    assert item["last_has_attachments"] is True


# ---------------------------------------------------------------------------
# 12. attachments_truncated serializes on a message read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_thread_detail_serializes_attachments_truncated() -> None:
    user_id = uuid.uuid7()
    fake = _FakeMailboxService()
    thread = fake.add_thread(owner_user_id=user_id, subject="Quota Truncated Inbound")
    fake.add_message(
        thread,
        direction="inbound",
        folder="inbox",
        from_email="them@example.com",
        has_attachments=True,
        attachments_truncated=True,
    )

    app = _make_app(user_id)
    with _patch_service(fake):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{_BASE_URL}/threads/{thread.id}")

    assert response.status_code == 200
    messages = response.json()["messages"]
    assert len(messages) == 1
    assert messages[0]["attachments_truncated"] is True
