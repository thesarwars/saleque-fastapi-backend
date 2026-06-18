from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.custom_field.schemas import (
    CustomFieldCreateIn,
    CustomFieldListOut,
    CustomFieldOut,
    CustomFieldUpdateIn,
    CustomFieldValueIn,
    CustomFieldValueOut,
)
from app.modules.custom_field.service import CustomFieldService

cf_router = APIRouter(prefix="/custom-fields", tags=["custom-fields"])
cf_value_router = APIRouter(prefix="/records", tags=["custom-fields"])


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    field_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type="custom_field",
        resource_id=str(field_id),
        metadata=metadata,
    )


@cf_router.get(
    "",
    response_model=CustomFieldListOut,
    dependencies=[require("read:workspace:org")],
)
async def list_custom_fields(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    applies_to: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> CustomFieldListOut:
    svc = CustomFieldService(session)
    return await svc.list_fields(
        workspace_id=uuid.UUID(claims.workspace_id),
        applies_to=applies_to,
        search=search,
        limit=limit,
        offset=offset,
    )


@cf_router.post(
    "",
    response_model=CustomFieldOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("manage:custom_field:workspace")],
)
async def create_custom_field(
    payload: CustomFieldCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CustomFieldOut:
    svc = CustomFieldService(session)
    field = await svc.create_field(payload, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(
        session, claims, user, "custom_field.created", field.id,
        {"name": field.name, "field_type": field.field_type},
    )
    await session.commit()
    return CustomFieldOut.model_validate(field)


@cf_router.patch(
    "/{field_id}",
    response_model=CustomFieldOut,
    dependencies=[require("manage:custom_field:workspace")],
)
async def update_custom_field(
    field_id: uuid.UUID,
    payload: CustomFieldUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CustomFieldOut:
    svc = CustomFieldService(session)
    field = await svc.update_field(
        field_id, payload, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await _audit(
        session, claims, user, "custom_field.updated", field_id,
        payload.model_dump(exclude_unset=True),
    )
    await session.commit()
    return CustomFieldOut.model_validate(field)


@cf_router.delete(
    "/{field_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:custom_field:workspace")],
)
async def delete_custom_field(
    field_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = CustomFieldService(session)
    await svc.delete_field(field_id, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(session, claims, user, "custom_field.deleted", field_id)
    await session.commit()


@cf_value_router.post(
    "/{kind}/{record_id}/custom-fields/{field_id}",
    response_model=CustomFieldValueOut,
    dependencies=[require("read:workspace:org")],
)
async def set_custom_field_value(
    kind: Annotated[str, Path(pattern="^(lead|account|deal|task)$")],
    record_id: uuid.UUID,
    field_id: uuid.UUID,
    payload: CustomFieldValueIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> CustomFieldValueOut:
    perm = f"update:{kind}:workspace"
    if not has_permission(claims.roles, perm):
        raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
    svc = CustomFieldService(session)
    cfv = await svc.set_value(
        workspace_id=uuid.UUID(claims.workspace_id),
        field_id=field_id,
        record_kind=kind,
        record_id=record_id,
        value=payload.value,
    )
    await session.commit()
    await session.refresh(cfv)
    field = await svc._repo.get(field_id, workspace_id=uuid.UUID(claims.workspace_id))
    from app.modules.custom_field.schemas import CustomFieldOut as CFOut
    return CustomFieldValueOut(field=CFOut.model_validate(field), value=cfv.value)


@cf_value_router.get(
    "/{kind}/{record_id}/custom-fields",
    response_model=list[CustomFieldValueOut],
    dependencies=[require("read:workspace:org")],
)
async def get_custom_field_values(
    kind: Annotated[str, Path(pattern="^(lead|account|deal|task)$")],
    record_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[CustomFieldValueOut]:
    perm = f"read:{kind}:workspace"
    if not has_permission(claims.roles, perm):
        raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
    svc = CustomFieldService(session)
    return await svc.get_record_values(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind=kind,
        record_id=record_id,
    )
