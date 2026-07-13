from __future__ import annotations

import csv
import io
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csv_coerce import parse_amount_to_cents, parse_int
from app.core.csv_enums import ACCOUNT_STATUS_SYNONYMS, coerce_enum
from app.core.csv_normalize import normalize_phone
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
        region: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
        sort: str = "updated_at",
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> AccountListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            status=status,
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
        total = await self._repo.count(
            workspace_id=workspace_id,
            status=status,
            industry=industry,
            segment=segment,
            region=region,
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

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_trash(
        self,
        workspace_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Account], int]:
        """Return (items, total) of soft-deleted accounts for this workspace.

        Each row has enough fields to build a TrashItem:
        kind="account", id, label=name, deleted_at, workspace_id.
        """
        return await self._repo.list_soft_deleted(
            workspace_id=workspace_id, limit=limit, offset=offset
        )

    async def restore(
        self,
        account_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> Account:
        """Restore (un-delete) a soft-deleted account.

        Restores ONLY the account row (deleted_at cleared). Children that were
        independently soft-deleted before the account was deleted are intentionally
        left in the trash — they were deleted by user action and must not be
        silently resurrected by a parent restore.
        Records an audit row in the same transaction.
        """
        account = await self._repo.get_soft_deleted(account_id, workspace_id=workspace_id)
        if account is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted account not found", status_code=404)

        account = await self._repo.restore_row(account)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="account.restored",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="account",
            resource_id=str(account_id),
        )
        return account

    async def purge(
        self,
        account_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Mark a trashed account as purged (sets purged_at). Does NOT delete from DB."""
        account = await self._repo.get_soft_deleted(account_id, workspace_id=workspace_id)
        if account is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted account not found", status_code=404)
        await self._repo.purge_row(account)
        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="account.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="account",
            resource_id=str(account_id),
        )

    async def hard_delete(
        self,
        account_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Permanently delete a soft-deleted account, cascading to its tasks and activities.

        FK-safe deletion order:
        1. Hard-delete tasks (and their child activities) with parent_kind="account".
        2. Hard-delete activities directly on the account (parent_kind="account").
        3. Delete the account row itself.

        Deals referencing this account have account_id FK with ondelete=SET NULL,
        so they do NOT need to be deleted here — the FK is auto-nulled by Postgres.
        attachment_links rows for deleted activities become orphans handled by
        the existing orphan-purge worker — no cross-module SQL is issued here.
        Records an audit row in the same transaction.
        """
        account = await self._repo.get_soft_deleted(account_id, workspace_id=workspace_id)
        if account is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted account not found", status_code=404)

        # Cascade step 1: hard-delete tasks with parent_kind="account" (and their activities)
        from app.modules.task.service import TaskService
        task_svc = TaskService(self._session)
        await task_svc.hard_delete_cascade_for_parent(
            workspace_id=workspace_id,
            parent_kind="account",
            parent_id=account_id,
        )

        # Cascade step 2: hard-delete activities directly on the account
        from app.modules.activity.service import ActivityService
        activity_svc = ActivityService(self._session)
        await activity_svc.hard_delete_cascade_for_parent(
            workspace_id=workspace_id,
            parent_kind="account",
            parent_id=account_id,
        )

        await self._repo.hard_delete_row(account)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="account.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="account",
            resource_id=str(account_id),
        )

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

    # ------------------------------------------------------------------
    # EPIC-18 CSV import/export — generalized (csvio orchestration)
    # ------------------------------------------------------------------

    EXPORT_COLUMNS: list[str] = [
        "id", "name", "region", "industry", "segment", "status",
        "size_employees", "revenue_cents", "email", "phone", "website",
        "address", "created_at", "updated_at",
    ]

    def export_columns(self) -> list[str]:
        return list(self.EXPORT_COLUMNS)

    async def iter_export(
        self,
        *,
        workspace_id: uuid.UUID,
        ids: list[uuid.UUID] | None = None,
    ):
        if ids is not None:
            for acc in await self._repo.get_by_ids(ids, workspace_id=workspace_id):
                yield acc.id, self._export_row(acc)
            return
        after: uuid.UUID | None = None
        while True:
            batch = await self._repo.list_for_export(workspace_id=workspace_id, after_id=after)
            if not batch:
                break
            for acc in batch:
                yield acc.id, self._export_row(acc)
            after = batch[-1].id

    @staticmethod
    def _export_row(account: Account) -> list[str]:
        rev = account.revenue_cents
        return [
            str(account.id),
            account.name,
            account.region or "",
            account.industry or "",
            account.segment or "",
            account.status,
            str(account.size_employees) if account.size_employees is not None else "",
            f"{rev / 100:.2f}" if rev is not None else "",
            account.email or "",
            account.phone or "",
            account.website or "",
            account.address or "",
            account.created_at.isoformat(),
            account.updated_at.isoformat(),
        ]

    async def import_row(
        self,
        values: dict[str, str],
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        dedupe_on_match: str = "skip",
        defaults: dict[str, str] | None = None,
        custom_fields: dict[str, str] | None = None,
        tags: list[str] | None = None,
        default_region: str | None = None,
    ) -> tuple[str, uuid.UUID | None, str | None]:
        """Import one mapped account row. Dedupe by name (case-insensitive).

        custom_fields: {cf_id_str: raw_value} — best-effort; a CF error appends
        to the error message but the row stays created/updated.
        tags: list of tag names to apply — best-effort (auto-create if absent).
        """
        name = (values.get("name") or "").strip()
        if not name:
            return ("error", None, "name is required")

        status, _known = coerce_enum(
            values.get("status"),
            valid=VALID_STATUSES,
            default="Seed",
            synonyms=ACCOUNT_STATUS_SYNONYMS,
        )

        fields = dict(
            name=name,
            region=values.get("region") or None,
            industry=values.get("industry") or None,
            segment=values.get("segment") or None,
            status=status,
            size_employees=parse_int(values.get("size_employees")),
            revenue_cents=parse_amount_to_cents(values.get("revenue_cents")),
            email=values.get("email") or None,
            phone=normalize_phone(values.get("phone"), region=default_region) or None,
            website=values.get("website") or None,
            address=values.get("address") or None,
        )

        extra_errors: list[str] = []

        existing = await self._repo.find_by_name(name, workspace_id=workspace_id)
        try:
            if existing is not None:
                if dedupe_on_match == "update":
                    update_vals = {k: v for k, v in fields.items() if v is not None}
                    await self._repo.update(existing, **update_vals)
                    record_id = existing.id
                    row_status = "updated"
                else:
                    return ("skipped", existing.id, None)
            else:
                payload = AccountCreateIn(**{k: v for k, v in fields.items() if v is not None})
                created = await self.create(
                    payload,
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    owner_user_id=owner_user_id,
                )
                record_id = created.id
                row_status = "created"

            # Best-effort: apply custom field values.
            if custom_fields:
                from app.modules.custom_field.service import CustomFieldService

                cf_svc = CustomFieldService(self._session)
                for cf_id_str, raw_val in custom_fields.items():
                    try:
                        await cf_svc.set_value(
                            workspace_id=workspace_id,
                            field_id=uuid.UUID(cf_id_str),
                            record_kind="account",
                            record_id=record_id,
                            value=raw_val,
                        )
                    except Exception as cf_exc:  # noqa: BLE001
                        extra_errors.append(f"cf:{cf_id_str}: {cf_exc}")

            # Best-effort: apply tags.
            if tags:
                from app.modules.tag.service import TagService

                tag_svc = TagService(self._session)
                for name_tag in tags:
                    try:
                        await tag_svc.tag_record(
                            workspace_id=workspace_id,
                            record_kind="account",
                            record_id=record_id,
                            name=name_tag,
                            allow_create=True,
                        )
                    except Exception as tag_exc:  # noqa: BLE001
                        extra_errors.append(f"tag:{name_tag}: {tag_exc}")

            err_msg = "; ".join(extra_errors) if extra_errors else None
            if extra_errors:
                row_status = "error"
            return (row_status, record_id, err_msg)
        except Exception as exc:  # noqa: BLE001
            return ("error", None, str(exc))

    async def import_duplicate_keys(
        self, *, workspace_id: uuid.UUID, names: list[str]
    ) -> set[str]:
        """Bulk pre-check for the import wizard's Validate step: the
        lowercased subset of *names* that would match a live account under
        the same name-CI dedupe import_row applies."""
        return await self._repo.filter_existing_names(names, workspace_id=workspace_id)
