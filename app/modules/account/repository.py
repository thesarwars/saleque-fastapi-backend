from __future__ import annotations

import base64
import datetime
import uuid
from typing import Optional

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.account.models import Account
from app.modules.tag.models import RecordTag


def _encode_cursor(value: str, account_id: uuid.UUID) -> str:
    raw = f"{value}|{account_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    # rsplit: the value part (e.g. an account name) may itself contain "|"
    value, id_str = raw.rsplit("|", 1)
    return value, uuid.UUID(id_str)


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

    @staticmethod
    def _apply_filters(
        stmt: Select,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        industry: str | None = None,
        segment: str | None = None,
        region: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
    ) -> Select:
        stmt = stmt.where(
            Account.workspace_id == workspace_id,
            Account.deleted_at.is_(None),
        )
        if status:
            stmt = stmt.where(Account.status == status)
        if industry:
            stmt = stmt.where(Account.industry == industry)
        if segment:
            stmt = stmt.where(Account.segment == segment)
        if region:
            stmt = stmt.where(Account.region == region)
        if owner_user_id:
            stmt = stmt.where(Account.owner_user_id == owner_user_id)
        if tag_id:
            stmt = stmt.where(
                Account.id.in_(
                    select(RecordTag.record_id).where(
                        RecordTag.tag_id == tag_id,
                        RecordTag.record_kind == "account",
                        RecordTag.workspace_id == workspace_id,
                    )
                )
            )
        if q:
            pattern = f"%{q.lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Account.name).like(pattern),
                    func.lower(Account.email).like(pattern),
                    func.lower(Account.industry).like(pattern),
                )
            )
        return stmt

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        industry: str | None = None,
        segment: str | None = None,
        region: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
        sort: str = "updated_at",
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> tuple[list[Account], Optional[str]]:
        # Numbered pages need arbitrary jumps, which keyset cursors can't do, so
        # `offset` selects an OFFSET/LIMIT path. `cursor` (keyset) and `offset`
        # are mutually exclusive; offset wins and the cursor is ignored.
        stmt: Select = self._apply_filters(
            select(Account),
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            region=region,
            owner_user_id=owner_user_id,
            tag_id=tag_id,
            q=q,
        )

        if sort == "name":
            if cursor and offset is None:
                pivot_val, pivot_id = _decode_cursor(cursor)
                stmt = stmt.where(
                    or_(
                        Account.name > pivot_val,
                        (Account.name == pivot_val) & (Account.id > pivot_id),
                    )
                )
            stmt = stmt.order_by(Account.name.asc(), Account.id.asc())
        elif sort == "last_activity":
            # Accounts with no activity yet fall back to updated_at so they
            # still sort deterministically instead of clumping as NULLs.
            expr = func.coalesce(Account.last_activity_at, Account.updated_at)
            if cursor and offset is None:
                pivot_val, pivot_id = _decode_cursor(cursor)
                pivot_ts = datetime.datetime.fromisoformat(pivot_val)
                stmt = stmt.where(
                    or_(expr < pivot_ts, (expr == pivot_ts) & (Account.id < pivot_id))
                )
            stmt = stmt.order_by(expr.desc(), Account.id.desc())
        else:  # updated_at (default)
            if cursor and offset is None:
                pivot_val, pivot_id = _decode_cursor(cursor)
                pivot_ts = datetime.datetime.fromisoformat(pivot_val)
                stmt = stmt.where(
                    or_(
                        Account.updated_at < pivot_ts,
                        (Account.updated_at == pivot_ts) & (Account.id < pivot_id),
                    )
                )
            stmt = stmt.order_by(Account.updated_at.desc(), Account.id.desc())

        # Offset (numbered pages): jump straight to the window; no cursor to
        # return since the client drives paging by page number + total count.
        if offset is not None:
            stmt = stmt.offset(offset).limit(limit)
            result = await self._session.execute(stmt)
            return list(result.scalars().all()), None

        stmt = stmt.limit(limit + 1)
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: Optional[str] = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            if sort == "name":
                cursor_val = last.name
            elif sort == "last_activity":
                cursor_val = (last.last_activity_at or last.updated_at).isoformat()
            else:
                cursor_val = last.updated_at.isoformat()
            next_cursor = _encode_cursor(cursor_val, last.id)
        return rows, next_cursor

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        industry: str | None = None,
        segment: str | None = None,
        region: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
    ) -> int:
        stmt = self._apply_filters(
            select(func.count()).select_from(Account),
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            region=region,
            owner_user_id=owner_user_id,
            tag_id=tag_id,
            q=q,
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

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_soft_deleted(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Account], int]:
        """Return (rows, total) for soft-deleted accounts in this workspace."""
        count_stmt = (
            select(func.count())
            .select_from(Account)
            .where(
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_not(None),
                Account.purged_at.is_(None),
            )
        )
        total_result = await self._session.execute(count_stmt)
        total = total_result.scalar_one()

        stmt = (
            select(Account)
            .where(
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_not(None),
                Account.purged_at.is_(None),
            )
            .order_by(Account.deleted_at.desc(), Account.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        return rows, total

    async def get_soft_deleted(
        self, account_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Account | None:
        """Fetch a soft-deleted, not-yet-purged account by id."""
        result = await self._session.execute(
            select(Account).where(
                Account.id == account_id,
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_not(None),
                Account.purged_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def restore_row(self, account: Account) -> Account:
        """Clear deleted_at to un-delete this account."""
        account.deleted_at = None
        await self._session.flush()
        return account

    async def purge_row(self, account: Account) -> None:
        """Set purged_at to mark this account as purged (not visible in trash). Never hard-deletes."""
        account.purged_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def hard_delete_row(self, account: Account) -> None:
        """Permanently DELETE the account row from the database."""
        await self._session.delete(account)
        await self._session.flush()

    # ------------------------------------------------------------------
    # CSV import/export (EPIC-18)
    # ------------------------------------------------------------------

    async def find_by_name(self, name: str, *, workspace_id: uuid.UUID) -> Account | None:
        """Case-insensitive name lookup for CSV import dedupe (EPIC-18)."""
        result = await self._session.execute(
            select(Account)
            .where(
                func.lower(Account.name) == name.strip().lower(),
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_(None),
            )
            .order_by(Account.created_at.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def filter_existing_names(
        self, names: list[str], *, workspace_id: uuid.UUID
    ) -> set[str]:
        """Lowercased subset of *names* already on a live account.

        Bulk mirror of find_by_name for the import duplicate pre-check —
        *names* must already be lowercased.
        """
        if not names:
            return set()
        result = await self._session.execute(
            select(func.lower(Account.name))
            .where(
                func.lower(Account.name).in_(names),
                Account.workspace_id == workspace_id,
                Account.deleted_at.is_(None),
            )
            .distinct()
        )
        return set(result.scalars().all())

    async def list_for_export(
        self, *, workspace_id: uuid.UUID, after_id: uuid.UUID | None = None, batch: int = 500
    ) -> list[Account]:
        """Keyset page of non-deleted accounts ordered by id for streaming export."""
        stmt = select(Account).where(
            Account.workspace_id == workspace_id,
            Account.deleted_at.is_(None),
        )
        if after_id is not None:
            stmt = stmt.where(Account.id > after_id)
        stmt = stmt.order_by(Account.id.asc()).limit(batch)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def bulk_soft_delete(self, accounts: list[Account]) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        for account in accounts:
            account.deleted_at = now
        await self._session.flush()

    async def bulk_update_owner(
        self,
        accounts: list[Account],
        owner_user_id: uuid.UUID,
    ) -> None:
        for account in accounts:
            account.owner_user_id = owner_user_id
        await self._session.flush()
