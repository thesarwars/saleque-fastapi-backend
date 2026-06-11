from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.account.models import Account
from app.modules.account.repository import AccountRepository
from app.modules.account.schemas import (
    AccountCreateIn,
    AccountListOut,
    AccountOut,
    AccountUpdateIn,
)
from app.modules.tag.repository import TagRepository
from app.modules.tag.schemas import TagOut

VALID_STATUSES = {"Seed", "Prospect", "Customer", "Churned"}


class AccountService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = AccountRepository(session)
        self._tag_repo = TagRepository(session)

    async def create(
        self,
        payload: AccountCreateIn,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
    ) -> Account:
        if payload.status not in VALID_STATUSES:
            raise AppError("E_INVALID_STATUS", "Invalid account status", status_code=422)
        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            **payload.model_dump(exclude_none=True),
        )

    async def get(
        self, account_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Account:
        account = await self._repo.get(account_id, workspace_id=workspace_id)
        if account is None:
            raise AppError("E_NOT_FOUND", "Account not found", status_code=404)
        tags = await self._tag_repo.get_for_record(
            workspace_id=workspace_id, record_kind="account", record_id=account_id
        )
        account.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]
        return account

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        industry: str | None = None,
        segment: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> AccountListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            owner_user_id=owner_user_id,
            q=q,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count(
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            owner_user_id=owner_user_id,
            q=q,
        )
        items = []
        for r in rows:
            tags = await self._tag_repo.get_for_record(
                workspace_id=workspace_id, record_kind="account", record_id=r.id
            )
            r.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]
            items.append(AccountOut.model_validate(r))
        return AccountListOut(items=items, next_cursor=next_cursor, total=total)

    async def update(
        self,
        account_id: uuid.UUID,
        payload: AccountUpdateIn,
        *,
        workspace_id: uuid.UUID,
    ) -> Account:
        account = await self.get(account_id, workspace_id=workspace_id)
        if payload.status and payload.status not in VALID_STATUSES:
            raise AppError("E_INVALID_STATUS", "Invalid account status", status_code=422)
        updates = payload.model_dump(exclude_unset=True)
        if updates:
            await self._repo.update(account, **updates)
        return account

    async def delete(
        self, account_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> None:
        account = await self.get(account_id, workspace_id=workspace_id)
        await self._repo.soft_delete(account)
