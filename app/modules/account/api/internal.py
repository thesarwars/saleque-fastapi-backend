from __future__ import annotations

import uuid
from typing import Annotated, Optional

from typing import Any

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.account.schemas import (
    AccountCreateIn,
    AccountListOut,
    AccountOut,
    AccountUpdateIn,
)
from app.modules.account.service import AccountService
from app.modules.auth.models import User

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.get("", response_model=AccountListOut, dependencies=[require("read:account:workspace")])
async def list_accounts(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Optional[str] = Query(default=None, alias="status"),
    industry: Optional[str] = Query(default=None),
    segment: Optional[str] = Query(default=None),
    owner_user_id: Optional[uuid.UUID] = Query(default=None),
    q: Optional[str] = Query(default=None),
    cursor: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
) -> AccountListOut:
    svc = AccountService(session)
    return await svc.list(
        workspace_id=uuid.UUID(claims.workspace_id),
        status=status_filter,
        industry=industry,
        segment=segment,
        owner_user_id=owner_user_id,
        q=q,
        cursor=cursor,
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
    await session.commit()
    return AccountOut.model_validate(account)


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
    await session.refresh(account)
    await session.commit()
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
    await session.commit()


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
    limit: int = Query(default=20, ge=1, le=100),
) -> Any:
    from app.modules.lead.service import LeadService
    ws = uuid.UUID(claims.workspace_id)
    svc = LeadService(session)
    return await svc.list(
        workspace_id=ws,
        account_id=account_id,
        cursor=cursor,
        limit=limit,
    )
