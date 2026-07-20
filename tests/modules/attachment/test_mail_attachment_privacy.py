"""Integration test — EPIC-28 privacy regression fix: mail attachments are
owner-only, even though they live in the shared ``attachments`` module.

Why a non-superuser role is required for the RLS-strict scenario
-------------------------------------------------------------------------
The ``saleque`` DB user is a **superuser** (``rolsuper = true``), and
PostgreSQL superusers implicitly **BYPASSRLS** — every row-level-security
policy is skipped for them, ``FORCE ROW LEVEL SECURITY`` included.
(``FORCE ROW LEVEL SECURITY`` exists precisely to subject a table's
*owner* to its own RLS policies — it is not an exemption. BYPASSRLS is
the separate, stronger attribute that actually exempts a role, and
superusers always have it.) So to prove ``mail_messages``' owner-scoped
RLS policy (migration 039_mailbox) filters rows on its own, the
``rls_strict`` scenario below seeds rows under RLS bypass, then creates a
transient NOSUPERUSER role (``saleque_rls_verify_attach``), ``SET LOCAL
ROLE`` to it, and proves visibility from there.

That RLS policy is NOT what actually protects production traffic, though:
``backend-api-1`` connects as ``saleque`` — the superuser — so the policy
alone is provably inert there (QA reproduced the leak against the live
stack: a colleague's session could read another user's mail attachment).
The real boundary is ``AttachmentRepository._hide_foreign_mail_links``'s
explicit ``mm.owner_user_id = :caller_user_id`` predicate, which holds
regardless of DB role — the RLS ``NOT EXISTS`` wrapper around it is
defence in depth only. ``test_mail_attachment_owner_only_against_superuser_role``
below proves that boundary directly: every check runs as the literal
``saleque`` superuser role (no synthetic role, no ``SET LOCAL ROLE``) and
fails immediately if the explicit predicate is removed.

What's proven (all four ownership scenarios, in both tests)
-------------------------------------------------------------------------
1. A workspace colleague (not the mail message's owner) sees neither the
   mail attachment in ``AttachmentService.list()`` nor via
   ``get_bytes()`` (download) — ``E_NOT_FOUND``.
2. The mail message's owner sees and downloads it normally.
3. A ``parent_kind='deal'`` attachment (non-mail) stays visible to and
   downloadable by BOTH the uploader and a colleague — unchanged behavior;
   only ``mail_message`` links are owner-gated.
4. ``storage_usage()`` (quota) totals are identical for the owner and the
   colleague — the owner-filter used by list()/get_bytes() must never leak
   into quota accounting (mail bytes still count against the workspace).

Mail messages are inserted via the real ``MailboxRepository`` under RLS
bypass — mailbox is a separate module (module-boundary rule); this is
read-only *consumption* of its repository for test setup, not an edit to
that module. Storage is swapped for an in-memory stub (mirrors
``tests/unit/modules/attachment/test_attachment_service.py``) so the test
never touches the filesystem.

All ids use ``uuid.uuid7()`` per project convention (``uuid.uuid4()`` is used
only for random string suffixes, never as an id). Cleanup issues bypass-mode
DELETEs for the transient rows this test creates — this does not violate the
"no hard deletes" application rule, which governs app service/repository
code, not throwaway test fixtures.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from app.core.exceptions import AppError
from app.modules.attachment.schemas import AttachIn
from app.modules.attachment.service import AttachmentService
from app.modules.mailbox.repository import MailboxRepository
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_DB_URL = "postgresql+asyncpg://saleque:saleque@localhost:5432/saleque"
_RLS_TEST_ROLE = "saleque_rls_verify_attach"
_GRANT_TABLES = ["attachments", "attachment_links", "mail_messages", "organizations"]


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _new_session() -> AsyncGenerator[AsyncSession]:
    """Fresh NullPool session — no RLS GUCs set, no bypass."""
    engine = create_async_engine(_DB_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _set_bypass(session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('app.rls_bypass', 'true', true)"))


async def _set_viewer(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
) -> None:
    """Non-bypass RLS context for *user_id*, then drop to the restricted
    role — the same DB-enforced path a real (non-superuser) API connection
    runs under."""
    await session.execute(
        text("SELECT set_config('app.user_id', :v, true)").bindparams(v=str(user_id))
    )
    await session.execute(
        text("SELECT set_config('app.organization_id', :v, true)").bindparams(v=str(org_id))
    )
    await session.execute(
        text("SELECT set_config('app.workspace_id', :v, true)").bindparams(v=str(ws_id))
    )
    await session.execute(text(f"SET LOCAL ROLE {_RLS_TEST_ROLE}"))


async def _set_viewer_as_superuser(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    ws_id: uuid.UUID,
) -> None:
    """Same GUCs as :func:`_set_viewer`, but with **no role switch** — the
    session stays on the connection's real role, ``saleque``, exactly as
    ``backend-api-1`` connects in every environment. ``saleque`` is a
    superuser with BYPASSRLS, so ``mail_messages``' RLS policy is skipped
    entirely here; only the explicit ``mm.owner_user_id = :caller_user_id``
    predicate in ``AttachmentRepository._hide_foreign_mail_links`` can
    close the privacy boundary in this context.
    """
    await session.execute(
        text("SELECT set_config('app.user_id', :v, true)").bindparams(v=str(user_id))
    )
    await session.execute(
        text("SELECT set_config('app.organization_id', :v, true)").bindparams(v=str(org_id))
    )
    await session.execute(
        text("SELECT set_config('app.workspace_id', :v, true)").bindparams(v=str(ws_id))
    )


class _MockStorage:
    """In-memory storage stub shared across sessions — mirrors the unit-test
    double; keeps this an RLS/SQL-focused test with no filesystem
    dependency."""

    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}

    def save(self, workspace_id, key_hint, fileobj, content_type) -> str:
        key = f"{workspace_id}/{uuid.uuid7()}-{key_hint}"
        data = fileobj if isinstance(fileobj, bytes) else fileobj.read()
        self._store[key] = data
        return key

    def open(self, storage_key) -> bytes:
        return self._store[storage_key]

    def delete(self, storage_key) -> None:
        self._store.pop(storage_key, None)

    def exists(self, storage_key) -> bool:
        return storage_key in self._store

    def public_url(self, storage_key) -> str | None:
        return None


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _insert_user(session: AsyncSession, *, label: str) -> uuid.UUID:
    user_id = uuid.uuid7()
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
            "email": f"{slug}@attach-mail-priv-test.example.com",
            "first_name": label,
            "last_name": "User",
            "name": f"{label} User",
        },
    )
    return user_id


async def _seed(session: AsyncSession, *, label: str) -> dict[str, object]:
    """Org + workspace + owner + colleague, one mail-linked attachment owned
    by *owner*, one ``deal``-linked (non-mail) attachment. Returns every id
    the test / cleanup needs."""
    await _set_bypass(session)

    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    owner_id = await _insert_user(session, label=f"{label}-owner")
    colleague_id = await _insert_user(session, label=f"{label}-colleague")
    suffix = f"{label}-{uuid.uuid4().hex[:8]}"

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
            "slug": f"org-{suffix}",
            "owner": str(owner_id),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO workspaces (id, organization_id, name, slug, created_at, updated_at)
            VALUES (:id, :org_id, :name, :slug, now(), now())
            """
        ),
        {"id": str(ws_id), "org_id": str(org_id), "name": f"{label} WS", "slug": f"ws-{suffix}"},
    )

    mailbox_repo = MailboxRepository(session)
    thread = await mailbox_repo.resolve_or_create_thread(
        organization_id=org_id,
        workspace_id=ws_id,
        owner_user_id=owner_id,
        subject="Private numbers",
        counterpart_email="prospect@example.com",
    )
    message = await mailbox_repo.insert_message(
        thread_id=thread.id,
        organization_id=org_id,
        workspace_id=ws_id,
        owner_user_id=owner_id,
        direction="inbound",
        folder="inbox",
        from_email="prospect@example.com",
        subject="Private numbers",
        snippet="see attached",
        is_read=True,
    )
    assert message is not None

    storage = _MockStorage()
    svc = AttachmentService(session, storage=storage)

    mail_upload = await svc.upload(
        fileobj=b"CONFIDENTIAL-NUMBERS",
        filename="numbers.xlsx",
        mime_type="application/vnd.ms-excel",
        size_bytes=len(b"CONFIDENTIAL-NUMBERS"),
        organization_id=org_id,
        workspace_id=ws_id,
        uploaded_by=owner_id,
    )
    await svc.attach(
        AttachIn(
            attachment_ids=[mail_upload.id], parent_kind="mail_message", parent_id=message.id
        ),
        workspace_id=ws_id,
    )

    deal_id = uuid.uuid7()
    deal_upload = await svc.upload(
        fileobj=b"deal proposal",
        filename="proposal.pdf",
        mime_type="application/pdf",
        size_bytes=len(b"deal proposal"),
        organization_id=org_id,
        workspace_id=ws_id,
        uploaded_by=owner_id,
    )
    await svc.attach(
        AttachIn(attachment_ids=[deal_upload.id], parent_kind="deal", parent_id=deal_id),
        workspace_id=ws_id,
    )

    return {
        "org_id": org_id,
        "ws_id": ws_id,
        "owner_id": owner_id,
        "colleague_id": colleague_id,
        "mail_attachment_id": mail_upload.id,
        "deal_attachment_id": deal_upload.id,
        "storage": storage,
    }


async def _cleanup(session: AsyncSession, seeded: dict[str, object]) -> None:
    await _set_bypass(session)
    await session.execute(
        text("DELETE FROM attachment_links WHERE workspace_id = :ws"),
        {"ws": str(seeded["ws_id"])},
    )
    await session.execute(
        text("DELETE FROM attachments WHERE workspace_id = :ws"), {"ws": str(seeded["ws_id"])}
    )
    await session.execute(
        text("DELETE FROM mail_messages WHERE workspace_id = :ws"), {"ws": str(seeded["ws_id"])}
    )
    await session.execute(
        text("DELETE FROM mail_threads WHERE workspace_id = :ws"), {"ws": str(seeded["ws_id"])}
    )
    await session.execute(
        text("DELETE FROM workspaces WHERE id = :id"), {"id": str(seeded["ws_id"])}
    )
    await session.execute(
        text("DELETE FROM organizations WHERE id = :id"), {"id": str(seeded["org_id"])}
    )
    await session.execute(
        text("DELETE FROM users WHERE id = :id"), {"id": str(seeded["owner_id"])}
    )
    await session.execute(
        text("DELETE FROM users WHERE id = :id"), {"id": str(seeded["colleague_id"])}
    )


# ---------------------------------------------------------------------------
# Non-superuser role management
# ---------------------------------------------------------------------------


async def _ensure_rls_role(session: AsyncSession) -> None:
    await session.execute(
        text(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = '{_RLS_TEST_ROLE}'
                ) THEN
                    CREATE ROLE {_RLS_TEST_ROLE} NOSUPERUSER NOCREATEDB
                        NOCREATEROLE NOLOGIN;
                END IF;
            END
            $$;
            """
        )
    )
    for table in _GRANT_TABLES:
        await session.execute(text(f"GRANT SELECT ON {table} TO {_RLS_TEST_ROLE}"))


async def _drop_rls_role(session: AsyncSession) -> None:
    for table in _GRANT_TABLES:
        await session.execute(text(f"REVOKE SELECT ON {table} FROM {_RLS_TEST_ROLE}"))
    await session.execute(text(f"DROP ROLE IF EXISTS {_RLS_TEST_ROLE}"))


# ---------------------------------------------------------------------------
# The test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.rls_strict
async def test_mail_attachment_owner_only_under_rls() -> None:
    async with _new_session() as session, session.begin():
        seeded = await _seed(session, label="rls-mail-att")
    storage = seeded["storage"]

    try:
        async with _new_session() as session, session.begin():
            await _ensure_rls_role(session)
    except Exception as exc:  # noqa: BLE001
        async with _new_session() as session, session.begin():
            await _cleanup(session, seeded)
        pytest.skip(
            f"Cannot create/grant non-superuser role '{_RLS_TEST_ROLE}': {exc!r}. "
            "DB-level RLS strict test requires CREATEROLE privilege."
        )

    try:
        # -------------------------------------------------------------
        # 1 & 3. Colleague: mail attachment invisible, deal attachment visible
        # -------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_viewer(
                session,
                user_id=seeded["colleague_id"],
                org_id=seeded["org_id"],
                ws_id=seeded["ws_id"],
            )
            svc = AttachmentService(session, storage=storage)

            listed = await svc.list(
                workspace_id=seeded["ws_id"], caller_user_id=seeded["colleague_id"]
            )
            listed_ids = {item.id for item in listed.items}
            assert seeded["mail_attachment_id"] not in listed_ids
            assert seeded["deal_attachment_id"] in listed_ids

            with pytest.raises(AppError) as ei:
                await svc.get_bytes(
                    seeded["mail_attachment_id"],
                    workspace_id=seeded["ws_id"],
                    caller_user_id=seeded["colleague_id"],
                )
            assert ei.value.status_code == 404
            assert ei.value.code == "E_NOT_FOUND"

            deal_att, deal_data = await svc.get_bytes(
                seeded["deal_attachment_id"],
                workspace_id=seeded["ws_id"],
                caller_user_id=seeded["colleague_id"],
            )
            assert deal_att.id == seeded["deal_attachment_id"]
            assert deal_data == b"deal proposal"

            colleague_usage = await svc.storage_usage(
                workspace_id=seeded["ws_id"], organization_id=seeded["org_id"]
            )

        # -------------------------------------------------------------
        # 2. Owner: mail attachment visible and downloadable
        # -------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_viewer(
                session,
                user_id=seeded["owner_id"],
                org_id=seeded["org_id"],
                ws_id=seeded["ws_id"],
            )
            svc = AttachmentService(session, storage=storage)

            listed = await svc.list(
                workspace_id=seeded["ws_id"], caller_user_id=seeded["owner_id"]
            )
            listed_ids = {item.id for item in listed.items}
            assert seeded["mail_attachment_id"] in listed_ids
            assert seeded["deal_attachment_id"] in listed_ids

            mail_att, mail_data = await svc.get_bytes(
                seeded["mail_attachment_id"],
                workspace_id=seeded["ws_id"],
                caller_user_id=seeded["owner_id"],
            )
            assert mail_att.id == seeded["mail_attachment_id"]
            assert mail_data == b"CONFIDENTIAL-NUMBERS"

            owner_usage = await svc.storage_usage(
                workspace_id=seeded["ws_id"], organization_id=seeded["org_id"]
            )

        # -------------------------------------------------------------
        # 4. Quota accounting must not depend on the viewer's identity
        # -------------------------------------------------------------
        assert colleague_usage.used_bytes == owner_usage.used_bytes
        assert colleague_usage.used_bytes >= len(b"CONFIDENTIAL-NUMBERS") + len(
            b"deal proposal"
        )
    finally:
        async with _new_session() as session, session.begin():
            await _cleanup(session, seeded)
        try:
            async with _new_session() as session, session.begin():
                await _drop_rls_role(session)
        except Exception:  # noqa: BLE001
            pass


@pytest.mark.asyncio
@pytest.mark.integration
async def test_mail_attachment_owner_only_against_superuser_role() -> None:
    """Proves the boundary holds against the DB role the app actually uses —
    no synthetic role, no ``SET LOCAL ROLE``, no dependency on RLS being
    enforced at all. If ``AttachmentRepository._hide_foreign_mail_links``'s
    explicit ``mm.owner_user_id = :caller_user_id`` predicate is removed
    (leaving only the RLS-shaped ``NOT EXISTS`` wrapper), this test fails
    exactly the way QA's manual repro against ``backend-api-1`` did: the
    colleague's session sees the owner's mail attachment.
    """
    async with _new_session() as session, session.begin():
        seeded = await _seed(session, label="su-mail-att")
    storage = seeded["storage"]

    try:
        # -------------------------------------------------------------
        # 0. Sanity: confirm this session really is the unprivileged-RLS
        #    superuser role QA reproduced the leak against — otherwise this
        #    test would prove nothing.
        # -------------------------------------------------------------
        async with _new_session() as session, session.begin():
            result = await session.execute(
                text(
                    "SELECT rolsuper, rolbypassrls FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            )
            rolsuper, rolbypassrls = result.one()
            assert rolsuper is True, "expected current_user to be a superuser"
            assert rolbypassrls is True, "expected current_user to have BYPASSRLS"

        # -------------------------------------------------------------
        # 1 & 3. Colleague: mail attachment invisible, deal attachment visible
        # -------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_viewer_as_superuser(
                session,
                user_id=seeded["colleague_id"],
                org_id=seeded["org_id"],
                ws_id=seeded["ws_id"],
            )
            svc = AttachmentService(session, storage=storage)

            listed = await svc.list(
                workspace_id=seeded["ws_id"], caller_user_id=seeded["colleague_id"]
            )
            listed_ids = {item.id for item in listed.items}
            assert seeded["mail_attachment_id"] not in listed_ids
            assert seeded["deal_attachment_id"] in listed_ids

            with pytest.raises(AppError) as ei:
                await svc.get_bytes(
                    seeded["mail_attachment_id"],
                    workspace_id=seeded["ws_id"],
                    caller_user_id=seeded["colleague_id"],
                )
            assert ei.value.status_code == 404
            assert ei.value.code == "E_NOT_FOUND"

            deal_att, deal_data = await svc.get_bytes(
                seeded["deal_attachment_id"],
                workspace_id=seeded["ws_id"],
                caller_user_id=seeded["colleague_id"],
            )
            assert deal_att.id == seeded["deal_attachment_id"]
            assert deal_data == b"deal proposal"

            colleague_usage = await svc.storage_usage(
                workspace_id=seeded["ws_id"], organization_id=seeded["org_id"]
            )

        # -------------------------------------------------------------
        # 2. Owner: mail attachment visible and downloadable
        # -------------------------------------------------------------
        async with _new_session() as session, session.begin():
            await _set_viewer_as_superuser(
                session,
                user_id=seeded["owner_id"],
                org_id=seeded["org_id"],
                ws_id=seeded["ws_id"],
            )
            svc = AttachmentService(session, storage=storage)

            listed = await svc.list(
                workspace_id=seeded["ws_id"], caller_user_id=seeded["owner_id"]
            )
            listed_ids = {item.id for item in listed.items}
            assert seeded["mail_attachment_id"] in listed_ids
            assert seeded["deal_attachment_id"] in listed_ids

            mail_att, mail_data = await svc.get_bytes(
                seeded["mail_attachment_id"],
                workspace_id=seeded["ws_id"],
                caller_user_id=seeded["owner_id"],
            )
            assert mail_att.id == seeded["mail_attachment_id"]
            assert mail_data == b"CONFIDENTIAL-NUMBERS"

            owner_usage = await svc.storage_usage(
                workspace_id=seeded["ws_id"], organization_id=seeded["org_id"]
            )

        # -------------------------------------------------------------
        # 4. Quota accounting must not depend on the viewer's identity
        # -------------------------------------------------------------
        assert colleague_usage.used_bytes == owner_usage.used_bytes
        assert colleague_usage.used_bytes >= len(b"CONFIDENTIAL-NUMBERS") + len(
            b"deal proposal"
        )
    finally:
        async with _new_session() as session, session.begin():
            await _cleanup(session, seeded)
