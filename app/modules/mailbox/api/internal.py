"""Internal API for the mailbox surface — EPIC-28, STORY-078 (read) + STORY-079
(compose/reply/forward/drafts).

Routes
------
GET    /api/internal/mail/folders                  folder totals + unread counts   (JWT)
GET    /api/internal/mail/threads                   numbered-page thread listing    (JWT)
POST   /api/internal/mail/threads/bulk              bulk action on selected threads (JWT)
GET    /api/internal/mail/threads/{id}              thread detail (messages)        (JWT)
PATCH  /api/internal/mail/messages/{id}             toggle is_read / is_important   (JWT)
POST   /api/internal/mail/messages                  compose/send/draft/schedule     (JWT)
POST   /api/internal/mail/messages/{id}/reply       reply / reply-all               (JWT)
POST   /api/internal/mail/messages/{id}/forward     forward                         (JWT)
DELETE /api/internal/mail/messages/{id}             bin, then delete-forever        (JWT)
POST   /api/internal/mail/messages/{id}/restore     restore from Bin                (JWT)
POST   /api/internal/mail/bin/empty                 Empty Bin (purge all binned)    (JWT)

Every route is guarded by ``get_current_user`` ONLY — the mailbox is a
per-user, spans-all-workspaces resource (mirrors ``email-setup`` /
``calendar``), so no ``require(...)`` permission dependency is used; RLS
(user-keyed) plus the repository's explicit ``owner_user_id`` scoping
enforce isolation. Any id not visible to the caller — wrong owner or
unknown — raises 404 (never 403), so cross-user probing learns nothing.

Compose/reply/forward additionally depend on ``get_access_claims`` to
attach the caller's ACTING organization/workspace to newly-created
``mail_threads``/``mail_messages`` rows (the mailbox is user-global, but
those two columns exist for quota/billing attribution — see
``app.modules.mailbox.models`` and the EPIC-28 risk note: "compose attaches
in the acting workspace").

Router registration note: this router is included from
``app/api/internal.py`` (the module-router aggregation seam), NOT from
``app/core/routers.py``. Final paths: ``/api/internal`` (mounted in
``app/core/routers.py``) + ``/mail`` (this router's prefix) + the
per-route path.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.mailbox.schemas import (
    FolderName,
    MailBinEmptyOut,
    MailComposeIn,
    MailFolderCountsOut,
    MailForwardIn,
    MailMessageOut,
    MailMessagePatchIn,
    MailReplyIn,
    MailThreadBulkIn,
    MailThreadBulkOut,
    MailThreadDetailOut,
    MailThreadListOut,
    ReadFilter,
)
from app.modules.mailbox.service import MailboxService

router = APIRouter(prefix="/mail", tags=["mailbox"])


@router.get("/folders", response_model=MailFolderCountsOut)
async def get_folder_counts(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailFolderCountsOut:
    svc = MailboxService(session)
    return await svc.get_folder_counts(owner_user_id=user.id)


@router.get("/threads", response_model=MailThreadListOut)
async def list_threads(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    folder: Annotated[FolderName, Query()],
    q: Annotated[str | None, Query()] = None,
    read: Annotated[ReadFilter | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> MailThreadListOut:
    svc = MailboxService(session)
    return await svc.list_threads(
        owner_user_id=user.id,
        folder=folder,
        q=q,
        read=read,
        page=page,
        page_size=page_size,
    )


@router.post("/threads/bulk", response_model=MailThreadBulkOut)
async def bulk_thread_action(
    payload: MailThreadBulkIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailThreadBulkOut:
    """Mark read/unread, flag/unflag Important, bin/delete-forever, or
    restore every selected thread's messages within ``payload.folder``
    (list-view multi-select). Ids that aren't the caller's match nothing —
    the response reports what actually applied."""
    svc = MailboxService(session)
    result = await svc.bulk_thread_action(
        thread_ids=payload.thread_ids,
        owner_user_id=user.id,
        folder=payload.folder,
        action=payload.action,
    )
    await session.commit()
    return result


@router.get("/threads/{thread_id}", response_model=MailThreadDetailOut)
async def get_thread(
    thread_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailThreadDetailOut:
    svc = MailboxService(session)
    return await svc.get_thread(thread_id, owner_user_id=user.id)


@router.patch("/messages/{message_id}", response_model=MailMessageOut)
async def update_message_flags(
    message_id: uuid.UUID,
    payload: MailMessagePatchIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailMessageOut:
    svc = MailboxService(session)
    result = await svc.update_message_flags(
        message_id,
        owner_user_id=user.id,
        is_read=payload.is_read,
        is_important=payload.is_important,
    )
    await session.commit()
    return result


@router.delete("/messages/{message_id}", response_model=MailMessageOut)
async def delete_message(
    message_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailMessageOut:
    """Bin lifecycle (STORY-082): not yet binned -> moves to Bin; already
    binned -> delete-forever (``purged_at``), idempotent — a repeat call on
    an already-purged row is a 200 no-op, never a 404."""
    svc = MailboxService(session)
    result = await svc.delete_message(message_id, owner_user_id=user.id)
    await session.commit()
    return result


@router.post("/messages/{message_id}/restore", response_model=MailMessageOut)
async def restore_message(
    message_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailMessageOut:
    svc = MailboxService(session)
    result = await svc.restore_message(message_id, owner_user_id=user.id)
    await session.commit()
    return result


@router.post("/bin/empty", response_model=MailBinEmptyOut)
async def empty_bin(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailBinEmptyOut:
    svc = MailboxService(session)
    result = await svc.empty_bin(owner_user_id=user.id)
    await session.commit()
    return result


@router.post("/messages", response_model=MailMessageOut, status_code=status.HTTP_201_CREATED)
async def compose_message(
    payload: MailComposeIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailMessageOut:
    svc = MailboxService(session)
    result = await svc.compose(
        payload,
        owner_user_id=user.id,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        fallback_email=user.email,
        fallback_name=user.full_name,
    )
    await session.commit()
    return result


@router.post(
    "/messages/{message_id}/reply",
    response_model=MailMessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def reply_message(
    message_id: uuid.UUID,
    payload: MailReplyIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailMessageOut:
    svc = MailboxService(session)
    result = await svc.reply(
        message_id,
        payload,
        owner_user_id=user.id,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        fallback_email=user.email,
        fallback_name=user.full_name,
    )
    await session.commit()
    return result


@router.post(
    "/messages/{message_id}/forward",
    response_model=MailMessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def forward_message(
    message_id: uuid.UUID,
    payload: MailForwardIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MailMessageOut:
    svc = MailboxService(session)
    result = await svc.forward(
        message_id,
        payload,
        owner_user_id=user.id,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        fallback_email=user.email,
        fallback_name=user.full_name,
    )
    await session.commit()
    return result
