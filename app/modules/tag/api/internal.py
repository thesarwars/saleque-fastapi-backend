from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.tag.schemas import RecordTagIn, TagCreateIn, TagListOut, TagOut
from app.modules.tag.service import TagService

tag_router = APIRouter(prefix="/tags", tags=["tags"])
record_tag_router = APIRouter(prefix="/records", tags=["tags"])

_VALID_KINDS = {"lead", "account", "deal", "task"}


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    tag_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type="tag",
        resource_id=str(tag_id),
        metadata=metadata,
    )


@tag_router.get("", response_model=TagListOut, dependencies=[require("read:tag:workspace")])
async def list_tags(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=10, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> TagListOut:
    svc = TagService(session)
    return await svc.list_tags(
        workspace_id=uuid.UUID(claims.workspace_id), limit=limit, offset=offset
    )


@tag_router.post(
    "",
    response_model=TagOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:tag:workspace")],
)
async def create_tag(
    payload: TagCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TagOut:
    svc = TagService(session)
    tag = await svc.create_tag(
        workspace_id=uuid.UUID(claims.workspace_id),
        name=payload.name,
        color=payload.color,
    )
    await _audit(session, claims, user, "tag.created", tag.id, {"name": tag.name})
    await session.commit()
    return TagOut.model_validate(tag)


@tag_router.delete(
    "/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:tag:workspace")],
)
async def delete_tag(
    tag_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = TagService(session)
    await svc.delete_tag(tag_id, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(session, claims, user, "tag.deleted", tag_id)
    await session.commit()


def _require_kind_permission(claims: AccessClaims, kind: str, perm_action: str) -> None:
    perm = f"{perm_action}:{kind}:workspace"
    if not has_permission(claims.roles, perm):
        raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)


@record_tag_router.post(
    "/{kind}/{record_id}/tags",
    response_model=TagOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("read:tag:workspace")],
)
async def tag_record(
    kind: Annotated[str, Path(pattern="^(lead|account|deal|task)$")],
    record_id: uuid.UUID,
    payload: RecordTagIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TagOut:
    _require_kind_permission(claims, kind, "update")
    svc = TagService(session)
    tag = await svc.tag_record(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind=kind,
        record_id=record_id,
        tag_id=payload.tag_id,
        name=payload.name,
        color=payload.color,
        allow_create=has_permission(claims.roles, "create:tag:workspace"),
    )
    await session.commit()
    return TagOut.model_validate(tag)


@record_tag_router.delete(
    "/{kind}/{record_id}/tags/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("read:tag:workspace")],
)
async def untag_record(
    kind: Annotated[str, Path(pattern="^(lead|account|deal|task)$")],
    record_id: uuid.UUID,
    tag_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    _require_kind_permission(claims, kind, "update")
    svc = TagService(session)
    await svc.untag_record(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind=kind,
        record_id=record_id,
        tag_id=tag_id,
    )
    await session.commit()
