from __future__ import annotations

import base64
import datetime
import uuid
from typing import Optional

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.account.models import Account


def _encode_cursor(updated_at: datetime.datetime, account_id: uuid.UUID) -> str:
    raw = f"{updated_at.isoformat()}|{account_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime.datetime, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    ts_str, id_str = raw.split("|", 1)
    return datetime.datetime.fromisoformat(ts_str), uuid.UUID(id_str)


class AccountRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        name: str,
        **fields,
    ) -> Account:
        account = Account(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            name=name,
            **fields,
        )
        self._session.add(account)
        await self._session.flush()
        return account

    async def get(
        self, account_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Account | None:
        result = await self._session.execute(
            select(Account).where(
                Account.id == account_id,
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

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
    ) -> tuple[list[Account], Optional[str]]:
        stmt: Select = select(Account).where(
            Account.workspace_id == workspace_id,
            Account.deleted_at.is_(None),
        )
        if status:
            stmt = stmt.where(Account.status == status)
        if industry:
            stmt = stmt.where(Account.industry == industry)
        if segment:
            stmt = stmt.where(Account.segment == segment)
        if owner_user_id:
            stmt = stmt.where(Account.owner_user_id == owner_user_id)
        if q:
            pattern = f"%{q.lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Account.name).like(pattern),
                    func.lower(Account.email).like(pattern),
                    func.lower(Account.industry).like(pattern),
                )
            )
        if cursor:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    Account.updated_at < pivot_ts,
                    (Account.updated_at == pivot_ts) & (Account.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Account.updated_at.desc(), Account.id.desc()).limit(limit + 1)
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: Optional[str] = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.updated_at, last.id)
        return rows, next_cursor

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        industry: str | None = None,
        segment: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        q: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Account).where(
            Account.workspace_id == workspace_id,
            Account.deleted_at.is_(None),
        )
        if status:
            stmt = stmt.where(Account.status == status)
        if industry:
            stmt = stmt.where(Account.industry == industry)
        if segment:
            stmt = stmt.where(Account.segment == segment)
        if owner_user_id:
            stmt = stmt.where(Account.owner_user_id == owner_user_id)
        if q:
            pattern = f"%{q.lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Account.name).like(pattern),
                    func.lower(Account.email).like(pattern),
                    func.lower(Account.industry).like(pattern),
                )
            )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def update(self, account: Account, **fields) -> Account:
        for key, value in fields.items():
            setattr(account, key, value)
        await self._session.flush()
        return account

    async def soft_delete(self, account: Account) -> None:
        account.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def get_by_ids(
        self, ids: list[uuid.UUID], *, workspace_id: uuid.UUID
    ) -> list[Account]:
        result = await self._session.execute(
            select(Account).where(
                Account.id.in_(ids),
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())
