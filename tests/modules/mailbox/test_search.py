"""Integration tests for mailbox thread search (``GET /mail/threads?q=``).

Runs against a real Postgres session under RLS bypass — unlike the
fake-service coverage in ``test_read_api.py``, these prove the actual SQL
predicate (``MailboxRepository.list_threads``), which is where the search
rules live.

Test inventory
---------------
1.  test_search_matches_recipient_in_sent — a Sent message is findable by who
    it went TO (its sender is always the owner, so recipient matching is the
    only way).
2.  test_search_matches_body_text_beyond_snippet — a word past the 200-char
    snippet still matches.
3.  test_search_escapes_like_wildcards — a literal ``%``/``_`` typed into the
    box matches itself instead of acting as a wildcard.
4.  test_search_is_folder_scoped — a Sent-only match never surfaces in Inbox.
5.  test_search_blank_query_is_not_a_filter — a whitespace-only box returns
    the unfiltered folder.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is used
only for random string suffixes, never as an id).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.modules.mailbox.repository import MailboxRepository
from app.modules.mailbox.service import MailboxService
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"

# Longer than the 200-char snippet the ingest/compose paths store, so a match
# on the tail can only have come from body_text.
_LONG_BODY = ("filler sentence to push the needle past the snippet cutoff. " * 6) + (
    "The magic word is zarquon."
)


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
    session: AsyncSession, *, label: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert user + org + workspace; return (org_id, ws_id, user_id)."""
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
            "email": f"{slug}@mbx-search-test.example.com",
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
        {"id": str(org_id), "name": f"{label} Org", "slug": f"org-{slug}", "owner": str(user_id)},
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "name": f"{label} WS", "slug": f"ws-{slug}"},
    )
    return org_id, ws_id, user_id


async def _thread_with_message(
    repo: MailboxRepository,
    *,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    subject: str,
    folder: str = "inbox",
    from_email: str = "them@example.com",
    snippet: str | None = None,
    body_text: str | None = None,
    recipients: list[dict[str, object]] | None = None,
) -> uuid.UUID:
    """One thread carrying a single message; returns the thread id."""
    thread = await repo.resolve_or_create_thread(
        organization_id=org_id,
        workspace_id=ws_id,
        owner_user_id=user_id,
        subject=subject,
        counterpart_email=None,
    )
    message = await repo.insert_message(
        thread_id=thread.id,
        organization_id=org_id,
        workspace_id=ws_id,
        owner_user_id=user_id,
        direction="inbound" if folder == "inbox" else "outbound",
        folder=folder,
        from_email=from_email,
        subject=subject,
        snippet=snippet if snippet is not None else subject,
        body_text=body_text,
        is_read=True,
        recipients=recipients or [],
    )
    assert message is not None
    return thread.id


async def _search(
    session: AsyncSession, *, user_id: uuid.UUID, folder: str, q: str | None
) -> set[str]:
    """Thread ids the search returns, as strings."""
    result = await MailboxService(session).list_threads(
        owner_user_id=user_id, folder=folder, q=q, page=1, page_size=50
    )
    return {str(item.id) for item in result.items}


# ===========================================================================
# 1. Recipient match — the only way to find a Sent message by who it went to
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_matches_recipient_in_sent() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="search-recipient")
        repo = MailboxRepository(session)
        sent_to_dana = await _thread_with_message(
            repo,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            subject="Weekly update",
            folder="sent",
            from_email="me@mine.example.com",
            recipients=[{"kind": "to", "email": "dana@client.example.com", "name": "Dana Fox"}],
        )
        await _thread_with_message(
            repo,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            subject="Another update",
            folder="sent",
            from_email="me@mine.example.com",
            recipients=[{"kind": "to", "email": "sam@other.example.com", "name": "Sam Ray"}],
        )

        by_address = await _search(session, user_id=user_id, folder="sent", q="dana@client")
        by_name = await _search(session, user_id=user_id, folder="sent", q="Dana Fox")

        assert by_address == {str(sent_to_dana)}, "Sent must be searchable by recipient address"
        assert by_name == {str(sent_to_dana)}, "Sent must be searchable by recipient name"

        await session.rollback()


# ===========================================================================
# 2. Body text past the snippet cutoff
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_matches_body_text_beyond_snippet() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="search-body")
        repo = MailboxRepository(session)
        long_email = await _thread_with_message(
            repo,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            subject="Nothing telling in the subject",
            snippet=_LONG_BODY[:200],
            body_text=_LONG_BODY,
        )

        assert "zarquon" not in _LONG_BODY[:200], "fixture must place the word past the snippet"
        hits = await _search(session, user_id=user_id, folder="inbox", q="zarquon")

        assert hits == {str(long_email)}, "a word past the snippet must still match"

        await session.rollback()


# ===========================================================================
# 3. LIKE wildcards typed into the box are literals
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_escapes_like_wildcards() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="search-wildcard")
        repo = MailboxRepository(session)
        discount = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Save 50% today"
        )
        await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="No offer here"
        )

        percent = await _search(session, user_id=user_id, folder="inbox", q="50%")
        bare_wildcard = await _search(session, user_id=user_id, folder="inbox", q="%")

        assert percent == {str(discount)}
        assert bare_wildcard == {str(discount)}, "a lone % matches messages containing '%', not all"

        await session.rollback()


# ===========================================================================
# 4. Folder scoping
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_is_folder_scoped() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="search-scope")
        repo = MailboxRepository(session)
        sent_thread = await _thread_with_message(
            repo,
            org_id=org_id,
            ws_id=ws_id,
            user_id=user_id,
            subject="Proposal draft xyzzy",
            folder="sent",
            from_email="me@mine.example.com",
        )

        in_sent = await _search(session, user_id=user_id, folder="sent", q="xyzzy")
        in_inbox = await _search(session, user_id=user_id, folder="inbox", q="xyzzy")

        assert in_sent == {str(sent_thread)}
        assert in_inbox == set(), "search stays inside the folder being listed"

        await session.rollback()


# ===========================================================================
# 5. Whitespace-only query is not a filter
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.integration
async def test_search_blank_query_is_not_a_filter() -> None:
    async with _new_session() as session, session.begin():
        await _set_bypass(session)
        org_id, ws_id, user_id = await _insert_org_ws_user(session, label="search-blank")
        repo = MailboxRepository(session)
        first = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="First"
        )
        second = await _thread_with_message(
            repo, org_id=org_id, ws_id=ws_id, user_id=user_id, subject="Second"
        )

        blank = await _search(session, user_id=user_id, folder="inbox", q="   ")
        none_q = await _search(session, user_id=user_id, folder="inbox", q=None)

        assert blank == {str(first), str(second)} == none_q

        await session.rollback()
