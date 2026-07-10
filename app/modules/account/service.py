from __future__ import annotations

import csv
import io
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.account.models import Account
from app.modules.account.repository import AccountRepository
from app.modules.account.schemas import (
    VALID_STATUSES,
    AccountCreateIn,
    AccountListOut,
    AccountOut,
    AccountUpdateIn,
    BulkActionOut,
    BulkResultItem,
)
from app.modules.tag.repository import TagRepository
from app.modules.tag.schemas import TagOut


class AccountService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = AccountRepository(session)
        self._tag_repo = TagRepository(session)
        self._session = session

    async def _contacts_counts(
        self, account_ids: list[uuid.UUID], *, workspace_id: uuid.UUID
    ) -> dict[uuid.UUID, int]:
        from app.modules.lead.service import LeadService

        return await LeadService(self._session).count_by_account_ids(
            account_ids, workspace_id=workspace_id
        )

    async def _deal_rollups(
        self, account_ids: list[uuid.UUID], *, workspace_id: uuid.UUID
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """Return {account_id: (open_deals_count, sum_amount_cents)} via DealService."""
        from app.modules.deal.service import DealService

        return await DealService(self._session).rollup_by_account_ids(
            account_ids, workspace_id=workspace_id
        )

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
            **payload.model_dump(exclude_none=True, exclude={"custom_fields"}),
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
        counts = await self._contacts_counts([account_id], workspace_id=workspace_id)
        account.__dict__["contacts_count"] = counts.get(account_id, 0)
        rollups = await self._deal_rollups([account_id], workspace_id=workspace_id)
        open_deals, pipeline_value = rollups.get(account_id, (0, 0))
        account.__dict__["open_deals"] = open_deals
        account.__dict__["pipeline_value_cents"] = pipeline_value
        return account

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        industry: str | None = None,
        segment: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
        sort: str = "updated_at",
        cursor: str | None = None,
        limit: int = 20,
    ) -> AccountListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            owner_user_id=owner_user_id,
            tag_id=tag_id,
            q=q,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count(
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            owner_user_id=owner_user_id,
            tag_id=tag_id,
            q=q,
        )
        account_ids = [r.id for r in rows]
        counts = await self._contacts_counts(account_ids, workspace_id=workspace_id)
        rollups = await self._deal_rollups(account_ids, workspace_id=workspace_id)
        items = []
        for r in rows:
            tags = await self._tag_repo.get_for_record(
                workspace_id=workspace_id, record_kind="account", record_id=r.id
            )
            r.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]
            r.__dict__["contacts_count"] = counts.get(r.id, 0)
            open_deals, pipeline_value = rollups.get(r.id, (0, 0))
            r.__dict__["open_deals"] = open_deals
            r.__dict__["pipeline_value_cents"] = pipeline_value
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

    async def bulk_delete(
        self,
        ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> BulkActionOut:
        found = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
        found_map = {account.id: account for account in found}
        results: list[BulkResultItem] = []
        to_delete: list[Account] = []
        for account_id in ids:
            if account_id in found_map:
                to_delete.append(found_map[account_id])
                results.append(BulkResultItem(id=account_id, ok=True))
            else:
                results.append(BulkResultItem(id=account_id, ok=False, error="not_found"))
        if to_delete:
            await self._repo.bulk_soft_delete(to_delete)
        succeeded = sum(1 for r in results if r.ok)
        return BulkActionOut(results=results, succeeded=succeeded, failed=len(results) - succeeded)

    async def bulk_assign_owner(
        self,
        ids: list[uuid.UUID],
        owner_user_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
    ) -> BulkActionOut:
        found = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
        found_map = {account.id: account for account in found}
        results: list[BulkResultItem] = []
        to_update: list[Account] = []
        for account_id in ids:
            if account_id in found_map:
                to_update.append(found_map[account_id])
                results.append(BulkResultItem(id=account_id, ok=True))
            else:
                results.append(BulkResultItem(id=account_id, ok=False, error="not_found"))
        if to_update:
            await self._repo.bulk_update_owner(to_update, owner_user_id)
        succeeded = sum(1 for r in results if r.ok)
        return BulkActionOut(results=results, succeeded=succeeded, failed=len(results) - succeeded)

    async def bulk_tag(
        self,
        ids: list[uuid.UUID],
        tag_name: str,
        *,
        workspace_id: uuid.UUID,
    ) -> BulkActionOut:
        from app.modules.tag.service import TagService

        tag_svc = TagService(self._session)
        found = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
        found_map = {account.id: account for account in found}
        results: list[BulkResultItem] = []
        for account_id in ids:
            if account_id in found_map:
                await tag_svc.tag_record(
                    workspace_id=workspace_id,
                    record_kind="account",
                    record_id=account_id,
                    name=tag_name,
                )
                results.append(BulkResultItem(id=account_id, ok=True))
            else:
                results.append(BulkResultItem(id=account_id, ok=False, error="not_found"))
        succeeded = sum(1 for r in results if r.ok)
        return BulkActionOut(results=results, succeeded=succeeded, failed=len(results) - succeeded)

    async def export_csv(
        self,
        ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> str:
        accounts = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id", "name", "region", "industry", "segment", "status",
            "size_employees", "revenue_cents", "email", "phone", "website",
            "address", "created_at", "updated_at",
        ])
        for account in accounts:
            writer.writerow([
                str(account.id),
                account.name,
                account.region or "",
                account.industry or "",
                account.segment or "",
                account.status,
                account.size_employees if account.size_employees is not None else "",
                account.revenue_cents if account.revenue_cents is not None else "",
                account.email or "",
                account.phone or "",
                account.website or "",
                account.address or "",
                account.created_at.isoformat(),
                account.updated_at.isoformat(),
            ])
        return buf.getvalue()
