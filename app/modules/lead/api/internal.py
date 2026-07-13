from __future__ import annotations

import datetime
import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.custom_field.service import CustomFieldService
from app.modules.lead.schemas import (
    BulkActionIn,
    ConvertToDealOut,
    LeadCreateIn,
    LeadImportOut,
    LeadListOut,
    LeadOut,
    LeadUpdateIn,
)
from app.modules.lead.service import LeadService
from app.modules.search.service import enqueue_search_index, enqueue_search_index_bulk

router = APIRouter(prefix="/leads", tags=["leads"])


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    lead_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type="lead",
        resource_id=str(lead_id),
        metadata=metadata,
    )


@router.get("", response_model=LeadListOut, dependencies=[require("read:lead:workspace")])
async def list_leads(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Optional[str] = Query(default=None, alias="status"),
    source: Optional[str] = Query(default=None),
    owner_user_id: Optional[uuid.UUID] = Query(default=None),
    account_id: Optional[uuid.UUID] = Query(default=None),
    tag_id: Optional[uuid.UUID] = Query(default=None),
    # Analytics "New Leads" drill-down: leads created within a range.
    created_from: Optional[datetime.datetime] = Query(default=None),
    created_to: Optional[datetime.datetime] = Query(default=None),
    q: Optional[str] = Query(default=None),
    sort: str = Query(default="updated_at", pattern="^(updated_at|name|deal_potential)$"),
    cursor: Optional[str] = Query(default=None),
    # Numbered-page pagination: 0-based row offset. Mutually exclusive with cursor.
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=500),
) -> LeadListOut:
    svc = LeadService(session)
    return await svc.list(
        workspace_id=uuid.UUID(claims.workspace_id),
        status=status_filter,
        source=source,
        owner_user_id=owner_user_id,
        account_id=account_id,
        tag_id=tag_id,
        created_from=created_from,
        created_to=created_to,
        q=q,
        sort=sort,
        cursor=cursor,
        offset=offset,
        limit=limit,
    )


@router.post(
    "",
    response_model=LeadOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:lead")],
)
async def create_lead(
    payload: LeadCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> LeadOut:
    svc = LeadService(session)
    lead = await svc.create(
        payload,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        owner_user_id=user.id,
    )
    await CustomFieldService(session).apply_for_create(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind="lead",
        record_id=lead.id,
        supplied=payload.custom_fields,
    )
    await _audit(session, claims, user, "lead.created", lead.id, {"full_name": lead.full_name})
    await session.commit()
    enqueue_search_index("lead", lead.id, uuid.UUID(claims.workspace_id), "upsert")
    return LeadOut.model_validate(lead)


@router.get("/{lead_id}", response_model=LeadOut, dependencies=[require("read:lead:workspace")])
async def get_lead(
    lead_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> LeadOut:
    svc = LeadService(session)
    lead = await svc.get(lead_id, workspace_id=uuid.UUID(claims.workspace_id))
    return LeadOut.model_validate(lead)


@router.patch(
    "/{lead_id}",
    response_model=LeadOut,
    dependencies=[require("update:lead:workspace")],
)
async def update_lead(
    lead_id: uuid.UUID,
    payload: LeadUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> LeadOut:
    svc = LeadService(session)
    lead = await svc.update(lead_id, payload, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(
        session, claims, user, "lead.updated", lead_id,
        {"fields": sorted(payload.model_dump(exclude_unset=True).keys())},
    )
    await session.refresh(lead)
    await session.commit()
    enqueue_search_index("lead", lead_id, uuid.UUID(claims.workspace_id), "upsert")
    return LeadOut.model_validate(lead)


@router.delete(
    "/{lead_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:lead:workspace")],
)
async def delete_lead(
    lead_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = LeadService(session)
    await svc.delete(lead_id, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(session, claims, user, "lead.deleted", lead_id)
    await session.commit()
    enqueue_search_index("lead", lead_id, uuid.UUID(claims.workspace_id), "delete")


@router.post("/bulk", dependencies=[require("read:lead:workspace")])
async def bulk_leads(
    payload: BulkActionIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    ws = uuid.UUID(claims.workspace_id)
    svc = LeadService(session)

    if payload.action == "delete":
        if not has_permission(claims.roles, "delete:lead:workspace"):
            raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
        result = await svc.bulk_delete(payload.ids, workspace_id=ws)
        await _audit(session, claims, user, "lead.bulk_deleted", "bulk", {"count": result.succeeded})
        await session.commit()
        enqueue_search_index_bulk(payload.ids, "lead", ws, "delete")
        return JSONResponse(result.model_dump(mode="json"))

    if payload.action == "assign_owner":
        if not has_permission(claims.roles, "update:lead:workspace"):
            raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
        if not payload.owner_user_id:
            raise AppError("E_VALIDATION", "owner_user_id is required for assign_owner", status_code=422)
        result = await svc.bulk_assign_owner(payload.ids, payload.owner_user_id, workspace_id=ws)
        await _audit(session, claims, user, "lead.bulk_assigned", "bulk", {"count": result.succeeded, "owner_user_id": str(payload.owner_user_id)})
        await session.commit()
        enqueue_search_index_bulk(payload.ids, "lead", ws, "upsert")
        return JSONResponse(result.model_dump(mode="json"))

    if payload.action == "tag":
        if not has_permission(claims.roles, "update:lead:workspace"):
            raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
        if not payload.tag_name:
            raise AppError("E_VALIDATION", "tag_name is required for tag", status_code=422)
        result = await svc.bulk_tag(payload.ids, payload.tag_name, workspace_id=ws)
        await _audit(session, claims, user, "lead.bulk_tagged", "bulk", {"count": result.succeeded, "tag": payload.tag_name})
        await session.commit()
        enqueue_search_index_bulk(payload.ids, "lead", ws, "upsert")
        return JSONResponse(result.model_dump(mode="json"))

    # action == "export"
    csv_content = await svc.export_csv(payload.ids, workspace_id=ws)
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads.csv"},
    )


@router.post(
    "/import",
    response_model=LeadImportOut,
    status_code=status.HTTP_200_OK,
    dependencies=[require("create:lead")],
)
async def import_leads(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(...),
) -> LeadImportOut:
    content = await file.read()
    svc = LeadService(session)
    result = await svc.import_csv(
        content,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        owner_user_id=user.id,
    )
    await session.commit()
    created_ids = [r.id for r in result.results if r.ok and r.id is not None]
    if created_ids:
        enqueue_search_index_bulk(created_ids, "lead", uuid.UUID(claims.workspace_id), "upsert")
    return result


@router.post(
    "/{lead_id}/convert-to-deal",
    response_model=ConvertToDealOut,
    dependencies=[require("read:lead:workspace")],
)
async def convert_to_deal(
    lead_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ConvertToDealOut:
    svc = LeadService(session)
    prefill = await svc.convert_to_deal(lead_id, workspace_id=uuid.UUID(claims.workspace_id))
    return ConvertToDealOut(prefill=prefill)
