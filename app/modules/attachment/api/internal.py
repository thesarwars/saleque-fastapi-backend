from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.attachment.schemas import (
    AttachIn,
    AttachListOut,
    AttachmentOut,
    AttachOut,
    StorageUsageOut,
)
from app.modules.attachment.service import AttachmentService
from app.modules.auth.models import User

router = APIRouter(prefix="/attachments", tags=["attachments"])


def _is_manager(claims: AccessClaims) -> bool:
    return has_permission(claims.roles, "delete:attachment:own") and has_permission(
        claims.roles, "read:attachment:workspace"
    )


def _can_manage(claims: AccessClaims) -> bool:
    """True if the caller has workspace-level delete (admin/manager/owner)."""
    return has_permission(claims.roles, "delete:attachment:own")


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:attachment")],
)
async def upload_attachment(
    file: UploadFile,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AttachmentOut:
    if file.filename is None or file.filename == "":
        raise AppError("E_INVALID_FILE", "File must have a filename", status_code=400)

    content = await file.read()
    size_bytes = len(content)
    content_type = file.content_type or "application/octet-stream"

    svc = AttachmentService(session)
    out = await svc.upload(
        fileobj=content,
        filename=file.filename,
        mime_type=content_type,
        size_bytes=size_bytes,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        uploaded_by=user.id,
    )
    await session.commit()
    return out


# ---------------------------------------------------------------------------
# Attach
# ---------------------------------------------------------------------------


@router.post(
    "/attach",
    response_model=AttachOut,
    status_code=status.HTTP_200_OK,
    dependencies=[require("create:attachment")],
)
async def attach_files(
    payload: AttachIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AttachOut:
    svc = AttachmentService(session)
    out = await svc.attach(payload, workspace_id=uuid.UUID(claims.workspace_id))
    await session.commit()
    return out


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=AttachListOut,
    dependencies=[require("read:attachment:workspace")],
)
async def list_attachments(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    parent_kind: Optional[str] = Query(default=None),
    parent_id: Optional[uuid.UUID] = Query(default=None),
    usage: Optional[str] = Query(default=None),
    mime_type: Optional[str] = Query(default=None),
    uploaded_by: Optional[uuid.UUID] = Query(default=None),
    is_temporary: Optional[bool] = Query(default=None),
    cursor: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
) -> AttachListOut:
    svc = AttachmentService(session)
    return await svc.list(
        workspace_id=uuid.UUID(claims.workspace_id),
        parent_kind=parent_kind,
        parent_id=parent_id,
        usage=usage,
        mime_type=mime_type,
        uploaded_by=uploaded_by,
        is_temporary=is_temporary,
        cursor=cursor,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# Storage usage
# ---------------------------------------------------------------------------


@router.get(
    "/usage",
    response_model=StorageUsageOut,
    dependencies=[require("read:attachment:workspace")],
)
async def storage_usage(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> StorageUsageOut:
    svc = AttachmentService(session)
    return await svc.storage_usage(
        workspace_id=uuid.UUID(claims.workspace_id),
        organization_id=uuid.UUID(claims.org_id),
    )


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


@router.get(
    "/{attachment_id}/download",
    dependencies=[require("read:attachment:workspace")],
    # response_class omitted so we can return a plain Response with the raw bytes
)
async def download_attachment(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    svc = AttachmentService(session)
    att, data = await svc.get_bytes(
        attachment_id, workspace_id=uuid.UUID(claims.workspace_id)
    )
    return Response(
        content=data,
        media_type=att.mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{att.name}"',
            "Content-Length": str(len(data)),
        },
    )


# ---------------------------------------------------------------------------
# Delete (soft)
# ---------------------------------------------------------------------------


@router.delete(
    "/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:attachment:own")],
)
async def delete_attachment(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = AttachmentService(session)
    is_mgr = has_permission(claims.roles, "delete:attachment:own") and has_permission(
        claims.roles, "update:task:workspace"
    )
    await svc.delete(
        attachment_id,
        workspace_id=uuid.UUID(claims.workspace_id),
        caller_user_id=user.id,
        is_manager=is_mgr,
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Detach a single link
# ---------------------------------------------------------------------------


@router.delete(
    "/{attachment_id}/links/{link_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:attachment:own")],
)
async def detach_link(
    attachment_id: uuid.UUID,
    link_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = AttachmentService(session)
    await svc.detach(link_id, workspace_id=uuid.UUID(claims.workspace_id))
    await session.commit()


# ---------------------------------------------------------------------------
# Detach from a parent record (remove the link, keep the workspace file)
# ---------------------------------------------------------------------------


@router.delete(
    "/{attachment_id}/links",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:attachment:own")],
)
async def detach_from_parent(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    parent_kind: str = Query(...),
    parent_id: uuid.UUID = Query(...),
    usage: Optional[str] = Query(default=None),
) -> None:
    svc = AttachmentService(session)
    await svc.detach_from_parent(
        attachment_id,
        parent_kind=parent_kind,
        parent_id=parent_id,
        workspace_id=uuid.UUID(claims.workspace_id),
        usage=usage,
    )
    await session.commit()
