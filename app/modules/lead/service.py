from __future__ import annotations

import csv
import datetime
import io
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.lead.models import Lead
from app.modules.lead.repository import LeadRepository, LeadSourceBucket
from app.modules.lead.schemas import (
    VALID_STATUSES,
    BulkActionOut,
    BulkResultItem,
    LeadCreateIn,
    LeadImportOut,
    LeadImportRowResult,
    LeadListOut,
    LeadOut,
    LeadUpdateIn,
)
from app.modules.tag.repository import TagRepository
from app.modules.tag.schemas import TagOut


class LeadService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = LeadRepository(session)
        self._tag_repo = TagRepository(session)

    async def create(
        self,
        payload: LeadCreateIn,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
    ) -> Lead:
        if payload.status not in {"Qualified", "Hot", "Warm", "Natural", "Cold"}:
            raise AppError("E_INVALID_STATUS", "Invalid lead status", status_code=422)
        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            **payload.model_dump(exclude_none=True, exclude={"custom_fields"}),
        )

    async def get(self, lead_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Lead:
        lead = await self._repo.get(lead_id, workspace_id=workspace_id)
        if lead is None:
            raise AppError("E_NOT_FOUND", "Lead not found", status_code=404)
        tags = await self._tag_repo.get_for_record(
            workspace_id=workspace_id, record_kind="lead", record_id=lead_id
        )
        lead.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]
        return lead

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        status: str | None = None,
        source: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> LeadListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            status=status,
            source=source,
            owner_user_id=owner_user_id,
            account_id=account_id,
            tag_id=tag_id,
            q=q,
            cursor=cursor,
            limit=limit,
        )
        total = await self._repo.count(
            workspace_id=workspace_id,
            status=status,
            source=source,
            owner_user_id=owner_user_id,
            account_id=account_id,
            tag_id=tag_id,
            q=q,
        )
        items = []
        for r in rows:
            tags = await self._tag_repo.get_for_record(
                workspace_id=workspace_id, record_kind="lead", record_id=r.id
            )
            r.__dict__["tags"] = [TagOut.model_validate(t) for t in tags]
            items.append(LeadOut.model_validate(r))
        return LeadListOut(items=items, next_cursor=next_cursor, total=total)

    async def update(
        self,
        lead_id: uuid.UUID,
        payload: LeadUpdateIn,
        *,
        workspace_id: uuid.UUID,
    ) -> Lead:
        lead = await self.get(lead_id, workspace_id=workspace_id)
        if payload.status and payload.status not in {"Qualified", "Hot", "Warm", "Natural", "Cold"}:
            raise AppError("E_INVALID_STATUS", "Invalid lead status", status_code=422)
        updates = payload.model_dump(exclude_unset=True)
        if "email" in updates and updates["email"]:
            updates["email"] = updates["email"].lower()
        if updates:
            await self._repo.update(lead, **updates)
        return lead

    async def delete(self, lead_id: uuid.UUID, *, workspace_id: uuid.UUID) -> None:
        lead = await self.get(lead_id, workspace_id=workspace_id)
        await self._repo.soft_delete(lead)

    async def convert_to_deal(
        self, lead_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> dict[str, Any]:
        lead = await self.get(lead_id, workspace_id=workspace_id)
        return {
            "full_name": lead.full_name,
            "company_name": lead.company_name,
            "email": lead.email,
            "phone": lead.phone,
            "deal_potential_cents": lead.deal_potential_cents,
            "currency": lead.currency,
            "linked_lead_id": str(lead.id),
        }

    async def count_by_account_ids(
        self,
        account_ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> dict[uuid.UUID, int]:
        """Contacts-count rollup for the account module (per-account lead counts)."""
        return await self._repo.count_by_account_ids(account_ids, workspace_id=workspace_id)

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_trash(
        self,
        workspace_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Lead], int]:
        """Return (items, total) of soft-deleted leads for this workspace.

        Each row has enough fields to build a TrashItem:
        kind="lead", id, label=full_name, deleted_at, workspace_id.
        """
        return await self._repo.list_soft_deleted(
            workspace_id=workspace_id, limit=limit, offset=offset
        )

    async def restore(
        self,
        lead_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> Lead:
        """Restore (un-delete) a soft-deleted lead.

        Restores ONLY the lead row (deleted_at cleared). Children that were
        independently soft-deleted before the lead was deleted are intentionally
        left in the trash — they were deleted by user action and must not be
        silently resurrected by a parent restore.
        Records an audit row in the same transaction.
        """
        lead = await self._repo.get_soft_deleted(lead_id, workspace_id=workspace_id)
        if lead is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted lead not found", status_code=404)

        lead = await self._repo.restore_row(lead)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="lead.restored",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="lead",
            resource_id=str(lead_id),
        )
        return lead

    async def hard_delete(
        self,
        lead_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Permanently delete a soft-deleted lead and cascade-delete its activities.

        Order: delete child activities first (FK-safe), then delete the lead.
        attachment_links rows for these activities become orphans handled by
        the existing orphan-purge worker — no cross-module SQL is issued here.
        Records an audit row in the same transaction.
        """
        lead = await self._repo.get_soft_deleted(lead_id, workspace_id=workspace_id)
        if lead is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted lead not found", status_code=404)

        # Cascade: hard-delete child activities first
        from app.modules.activity.service import ActivityService
        activity_svc = ActivityService(self._session)
        await activity_svc.hard_delete_cascade_for_parent(
            workspace_id=workspace_id,
            parent_kind="lead",
            parent_id=lead_id,
        )

        await self._repo.hard_delete_row(lead)

        from app.modules.audit_log.service import AuditLogService
        audit = AuditLogService(self._session)
        await audit.record(
            action="lead.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="lead",
            resource_id=str(lead_id),
        )

    async def bulk_delete(
        self,
        ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> BulkActionOut:
        found = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
        found_map = {lead.id: lead for lead in found}
        results: list[BulkResultItem] = []
        to_delete: list[Lead] = []
        for lead_id in ids:
            if lead_id in found_map:
                to_delete.append(found_map[lead_id])
                results.append(BulkResultItem(id=lead_id, ok=True))
            else:
                results.append(BulkResultItem(id=lead_id, ok=False, error="not_found"))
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
        found_map = {lead.id: lead for lead in found}
        results: list[BulkResultItem] = []
        to_update: list[Lead] = []
        for lead_id in ids:
            if lead_id in found_map:
                to_update.append(found_map[lead_id])
                results.append(BulkResultItem(id=lead_id, ok=True))
            else:
                results.append(BulkResultItem(id=lead_id, ok=False, error="not_found"))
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
        found_map = {lead.id: lead for lead in found}
        results: list[BulkResultItem] = []
        for lead_id in ids:
            if lead_id in found_map:
                await tag_svc.tag_record(
                    workspace_id=workspace_id,
                    record_kind="lead",
                    record_id=lead_id,
                    name=tag_name,
                )
                results.append(BulkResultItem(id=lead_id, ok=True))
            else:
                results.append(BulkResultItem(id=lead_id, ok=False, error="not_found"))
        succeeded = sum(1 for r in results if r.ok)
        return BulkActionOut(results=results, succeeded=succeeded, failed=len(results) - succeeded)

    # ------------------------------------------------------------------
    # Analytics aggregations (EPIC-14 / STORY-054)
    # ------------------------------------------------------------------

    async def count_all(self, *, workspace_id: uuid.UUID) -> int:
        """Return the total count of non-deleted leads in the workspace.

        Used by GetStartedService (EPIC-16, STORY-060) to determine whether
        the first-lead milestone is complete.  Delegates to the repository so
        that session-level RLS is applied consistently.
        """
        return await self._repo.count_all(workspace_id=workspace_id)

    async def new_lead_count(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> int:
        """Return COUNT of non-deleted leads created in [period_start, period_end).

        Both bounds are UTC datetimes; period_start is inclusive,
        period_end is exclusive.  Pass current-period or prior-period
        bounds as needed — no timezone computation is done here.
        """
        return await self._repo.count_new(period_start, period_end)

    async def leads_by_source(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> list[LeadSourceBucket]:
        """Return per-source lead counts for [period_start, period_end).

        NULL source is normalised to the string "Unknown".
        Returns list of (source_label, count) ordered by count DESC.
        Pass current-period or prior-period bounds as needed.
        """
        return await self._repo.count_by_source(period_start, period_end)

    async def lead_ids_in_period(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> set[uuid.UUID]:
        """Return the set of non-deleted lead ids created in [period_start, period_end).

        Workspace isolation is enforced via session-level RLS; callers must NOT
        add workspace_id filters here.  The returned set is used by the analytics
        orchestrator as the cohort for conversion-rate computation:

            conversion_rate = converted_lead_count(cohort) / len(cohort)

        where converted_lead_count counts how many cohort leads have at least one
        associated deal (via deals.linked_lead_id).
        """
        return await self._repo.ids_in_period(period_start, period_end)

    async def export_csv(
        self,
        ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> str:
        leads = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "full_name",
                "company_name",
                "title",
                "email",
                "phone",
                "linkedin_url",
                "status",
                "source",
                "deal_potential_cents",
                "currency",
                "next_action",
                "notes",
                "created_at",
                "updated_at",
            ]
        )
        for lead in leads:
            writer.writerow(
                [
                    str(lead.id),
                    lead.full_name,
                    lead.company_name or "",
                    lead.title or "",
                    lead.email or "",
                    lead.phone or "",
                    lead.linkedin_url or "",
                    lead.status,
                    lead.source or "",
                    lead.deal_potential_cents if lead.deal_potential_cents is not None else "",
                    lead.currency,
                    lead.next_action or "",
                    lead.notes or "",
                    lead.created_at.isoformat(),
                    lead.updated_at.isoformat(),
                ]
            )
        return buf.getvalue()

    async def import_csv(
        self,
        content: bytes,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
    ) -> LeadImportOut:
        try:
            text = content.decode("utf-8-sig")  # handles BOM from Excel exports
        except UnicodeDecodeError:
            text = content.decode("latin-1")

        reader = csv.DictReader(io.StringIO(text))
        results: list[LeadImportRowResult] = []
        row_num = 0

        for raw in reader:
            row_num += 1
            row = {k.strip().lower(): (v.strip() if v else "") for k, v in raw.items()}

            full_name = row.get("full_name") or row.get("name") or ""
            if not full_name:
                results.append(
                    LeadImportRowResult(
                        row=row_num, full_name="(empty)", ok=False, error="full_name is required"
                    )
                )
                continue

            # deal_potential accepts dollar amount (not cents)
            deal_potential_cents: int | None = None
            dp_raw = row.get("deal_potential") or row.get("deal_potential_cents") or ""
            if dp_raw:
                try:
                    raw_val = float(dp_raw)
                    # if column is deal_potential_cents keep as-is, otherwise multiply
                    deal_potential_cents = (
                        int(raw_val)
                        if "cents" in (row.get("deal_potential_cents") or "")
                        else int(raw_val * 100)
                    )
                except ValueError:
                    pass

            status = row.get("status") or "Natural"
            if status not in VALID_STATUSES:
                status = "Natural"

            try:
                payload = LeadCreateIn(
                    full_name=full_name,
                    email=row.get("email") or None,
                    phone=row.get("phone") or None,
                    company_name=row.get("company_name") or row.get("company") or None,
                    title=row.get("title") or row.get("position") or None,
                    linkedin_url=row.get("linkedin_url") or None,
                    status=status,
                    source=row.get("source") or None,
                    deal_potential_cents=deal_potential_cents,
                    notes=row.get("notes") or None,
                )
                created = await self.create(
                    payload,
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    owner_user_id=owner_user_id,
                )
                results.append(
                    LeadImportRowResult(row=row_num, full_name=full_name, ok=True, id=created.id)
                )
            except Exception as exc:
                results.append(
                    LeadImportRowResult(row=row_num, full_name=full_name, ok=False, error=str(exc))
                )

        succeeded = sum(1 for r in results if r.ok)
        return LeadImportOut(
            imported=succeeded, failed=len(results) - succeeded, total=len(results), results=results
        )
