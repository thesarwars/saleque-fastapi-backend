from __future__ import annotations

import uuid
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.account.schemas import (
    AccountCreateIn,
    AccountListOut,
    AccountOut,
    AccountUpdateIn,
    BulkActionIn,
)
from app.modules.account.service import AccountService
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.custom_field.service import CustomFieldService
from app.modules.search.service import enqueue_search_index, enqueue_search_index_bulk

router = APIRouter(prefix="/accounts", tags=["accounts"])


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    account_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type="account",
        resource_id=str(account_id),
        metadata=metadata,
    )


@router.get("", response_model=AccountListOut, dependencies=[require("read:account:workspace")])
async def list_accounts(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Optional[str] = Query(default=None, alias="status"),
    industry: Optional[str] = Query(default=None),
    segment: Optional[str] = Query(default=None),
    region: Optional[str] = Query(default=None),
    owner_user_id: Optional[uuid.UUID] = Query(default=None),
    tag_id: Optional[uuid.UUID] = Query(default=None),
    q: Optional[str] = Query(default=None),
    sort: str = Query(default="updated_at", pattern="^(updated_at|name|last_activity)$"),
    cursor: Optional[str] = Query(default=None),
    # Numbered-page pagination: 0-based row offset. Mutually exclusive with cursor.
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> AccountListOut:
    svc = AccountService(session)
    return await svc.list(
        workspace_id=uuid.UUID(claims.workspace_id),
        status=status_filter,
        industry=industry,
        segment=segment,
        region=region,
        owner_user_id=owner_user_id,
        tag_id=tag_id,
        q=q,
        sort=sort,
        cursor=cursor,
        offset=offset,
        limit=limit,
    )


@router.post(
    "",
    response_model=AccountOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:account")],
)
async def create_account(
    payload: AccountCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AccountOut:
    svc = AccountService(session)
    account = await svc.create(
        payload,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        owner_user_id=user.id,
    )
    await CustomFieldService(session).apply_for_create(
        workspace_id=uuid.UUID(claims.workspace_id),
        record_kind="account",
        record_id=account.id,
        supplied=payload.custom_fields,
    )
    await _audit(session, claims, user, "account.created", account.id, {"name": account.name})
    await session.commit()
    enqueue_search_index("account", account.id, uuid.UUID(claims.workspace_id), "upsert")
    return AccountOut.model_validate(account)


@router.post("/bulk", dependencies=[require("read:account:workspace")])
async def bulk_accounts(
    payload: BulkActionIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    ws = uuid.UUID(claims.workspace_id)
    svc = AccountService(session)

    if payload.action == "delete":
        if not has_permission(claims.roles, "delete:account:workspace"):
            raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
        result = await svc.bulk_delete(payload.ids, workspace_id=ws)
        await _audit(session, claims, user, "account.bulk_deleted", "bulk", {"count": result.succeeded})
        await session.commit()
        enqueue_search_index_bulk(payload.ids, "account", ws, "delete")
        return JSONResponse(result.model_dump(mode="json"))

    if payload.action == "assign_owner":
        if not has_permission(claims.roles, "update:account:workspace"):
            raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
        if not payload.owner_user_id:
            raise AppError("E_VALIDATION", "owner_user_id is required for assign_owner", status_code=422)
        result = await svc.bulk_assign_owner(payload.ids, payload.owner_user_id, workspace_id=ws)
        await _audit(session, claims, user, "account.bulk_assigned", "bulk", {"count": result.succeeded, "owner_user_id": str(payload.owner_user_id)})
        await session.commit()
        enqueue_search_index_bulk(payload.ids, "account", ws, "upsert")
        return JSONResponse(result.model_dump(mode="json"))

    if payload.action == "tag":
        if not has_permission(claims.roles, "update:account:workspace"):
            raise AppError("E_PERM_DENIED", "You don't have permission to perform this action", status_code=403)
        if not payload.tag_name:
            raise AppError("E_VALIDATION", "tag_name is required for tag", status_code=422)
        result = await svc.bulk_tag(payload.ids, payload.tag_name, workspace_id=ws)
        await _audit(session, claims, user, "account.bulk_tagged", "bulk", {"count": result.succeeded, "tag": payload.tag_name})
        await session.commit()
        enqueue_search_index_bulk(payload.ids, "account", ws, "upsert")
        return JSONResponse(result.model_dump(mode="json"))

    # action == "export"
    csv_content = await svc.export_csv(payload.ids, workspace_id=ws)
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=accounts.csv"},
    )


@router.get(
    "/{account_id}",
    response_model=AccountOut,
    dependencies=[require("read:account:workspace")],
)
async def get_account(
    account_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AccountOut:
    svc = AccountService(session)
    account = await svc.get(account_id, workspace_id=uuid.UUID(claims.workspace_id))
    return AccountOut.model_validate(account)


@router.patch(
    "/{account_id}",
    response_model=AccountOut,
    dependencies=[require("update:account:workspace")],
)
async def update_account(
    account_id: uuid.UUID,
    payload: AccountUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AccountOut:
    svc = AccountService(session)
    account = await svc.update(
        account_id, payload, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await _audit(
        session, claims, user, "account.updated", account_id,
        {"fields": sorted(payload.model_dump(exclude_unset=True).keys())},
    )
    await session.refresh(account)
    await session.commit()
    enqueue_search_index("account", account_id, uuid.UUID(claims.workspace_id), "upsert")
    return AccountOut.model_validate(account)


@router.delete(
    "/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("delete:account:workspace")],
)
async def delete_account(
    account_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = AccountService(session)
    await svc.delete(account_id, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(session, claims, user, "account.deleted", account_id)
    await session.commit()
    enqueue_search_index("account", account_id, uuid.UUID(claims.workspace_id), "delete")


@router.get(
    "/{account_id}/contacts",
    dependencies=[require("read:lead:workspace")],
)
async def get_account_contacts(
    account_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    cursor: Optional[str] = Query(default=None),
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> Any:
    from app.modules.lead.service import LeadService
    ws = uuid.UUID(claims.workspace_id)
    svc = LeadService(session)
    return await svc.list(
        workspace_id=ws,
        account_id=account_id,
        cursor=cursor,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/{account_id}/deals",
    dependencies=[require("read:account:workspace")],
)
async def get_account_deals(
    account_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    cursor: Optional[str] = Query(default=None),
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> Any:
    from app.modules.deal.service import DealService

    ws = uuid.UUID(claims.workspace_id)
    # Verify account exists and is scoped to this workspace (raises 404 if not).
    account_svc = AccountService(session)
    await account_svc.get(account_id, workspace_id=ws)
    deal_svc = DealService(session)
    return await deal_svc.list(
        workspace_id=ws,
        account_id=account_id,
        cursor=cursor,
        offset=offset,
        limit=limit,
    )
