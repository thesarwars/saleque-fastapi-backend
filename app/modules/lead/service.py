from __future__ import annotations

import csv
import datetime
import io
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csv_coerce import parse_amount_to_cents
from app.core.csv_enums import LEAD_STATUS_SYNONYMS, coerce_enum
from app.core.csv_normalize import normalize_linkedin_url, normalize_phone
from app.core.exceptions import AppError
from app.core.name_utils import compose_full_name, split_full_name
from app.core.schemas import AggregationSpec, AggRow, AggTotals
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
        created_from: datetime.datetime | None = None,
        created_to: datetime.datetime | None = None,
        q: str | None = None,
        sort: str = "updated_at",
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> LeadListOut:
        rows, next_cursor = await self._repo.list(
            workspace_id=workspace_id,
            status=status,
            source=source,
            owner_user_id=owner_user_id,
            account_id=account_id,
            tag_id=tag_id,
            created_from=created_from,
            created_to=created_to,
            q=q,
            offset=offset,
            sort=sort,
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
            created_from=created_from,
            created_to=created_to,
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
        if {"first_name", "last_name"} & updates.keys():
            first_name = updates.get("first_name", lead.first_name)
            last_name = updates.get("last_name", lead.last_name)
            updates["full_name"] = compose_full_name(first_name, last_name)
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

    async def purge(
        self,
        lead_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_user_id: uuid.UUID | None = None,
    ) -> None:
        """Mark a trashed lead as purged (sets purged_at). Does NOT delete from DB."""
        lead = await self._repo.get_soft_deleted(lead_id, workspace_id=workspace_id)
        if lead is None:
            raise AppError("E_NOT_FOUND", "Soft-deleted lead not found", status_code=404)
        await self._repo.purge_row(lead)
        from app.modules.audit_log.service import AuditLogService
        await AuditLogService(self._session).record(
            action="lead.purged",
            organization_id=organization_id,
            user_id=actor_user_id,
            resource_type="lead",
            resource_id=str(lead_id),
        )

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
        *,
        workspace_id: uuid.UUID,
    ) -> int:
        """Return COUNT of non-deleted leads created in [period_start, period_end).

        Both bounds are UTC datetimes; period_start is inclusive, period_end is
        exclusive.  ``workspace_id`` scopes the query explicitly — analytics must
        not rely on RLS alone, which a superuser DB connection would bypass.
        """
        return await self._repo.count_new(period_start, period_end, workspace_id=workspace_id)

    async def leads_by_source(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        *,
        workspace_id: uuid.UUID,
    ) -> list[LeadSourceBucket]:
        """Return per-source lead counts for [period_start, period_end).

        NULL source is normalised to the string "Unknown".
        Returns list of (source_label, count) ordered by count DESC.
        Explicitly workspace-scoped (see new_lead_count).
        """
        return await self._repo.count_by_source(period_start, period_end, workspace_id=workspace_id)

    async def lead_ids_in_period(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        *,
        workspace_id: uuid.UUID,
    ) -> set[uuid.UUID]:
        """Return the set of non-deleted lead ids created in [period_start, period_end).

        Explicitly workspace-scoped (see new_lead_count).  The returned set is the
        analytics cohort for conversion-rate computation:

            conversion_rate = converted_lead_count(cohort) / len(cohort)

        where converted_lead_count counts how many cohort leads have at least one
        associated deal (via deals.linked_lead_id).
        """
        return await self._repo.ids_in_period(period_start, period_end, workspace_id=workspace_id)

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

    # ------------------------------------------------------------------
    # EPIC-18 CSV import/export — generalized (csvio orchestration)
    # ------------------------------------------------------------------

    # Builtin export columns (record-id first, timestamps last). Money is
    # emitted in dollar units so re-import round-trips via parse_amount_to_cents.
    EXPORT_COLUMNS: list[str] = [
        "id", "full_name", "company_name", "title", "email", "phone",
        "linkedin_url", "status", "source", "deal_potential_cents",
        "currency", "next_action", "notes", "created_at", "updated_at",
    ]

    def export_columns(self) -> list[str]:
        return list(self.EXPORT_COLUMNS)

    async def iter_export(
        self,
        *,
        workspace_id: uuid.UUID,
        ids: list[uuid.UUID] | None = None,
    ):
        """Yield (record_id, builtin_cells) for export, streaming in id batches."""
        if ids is not None:
            rows = await self._repo.get_by_ids(ids, workspace_id=workspace_id)
            for lead in rows:
                yield lead.id, self._export_row(lead)
            return
        after: uuid.UUID | None = None
        while True:
            batch = await self._repo.list_for_export(workspace_id=workspace_id, after_id=after)
            if not batch:
                break
            for lead in batch:
                yield lead.id, self._export_row(lead)
            after = batch[-1].id

    @staticmethod
    def _export_row(lead: Lead) -> list[str]:
        dp = lead.deal_potential_cents
        return [
            str(lead.id),
            lead.full_name,
            lead.company_name or "",
            lead.title or "",
            lead.email or "",
            lead.phone or "",
            lead.linkedin_url or "",
            lead.status,
            lead.source or "",
            f"{dp / 100:.2f}" if dp is not None else "",
            lead.currency,
            lead.next_action or "",
            lead.notes or "",
            lead.created_at.isoformat(),
            lead.updated_at.isoformat(),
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
        """Import one mapped lead row. Returns (status, record_id, error).

        ``default_region`` is the workspace's country, used to give a bare,
        local-format phone number a country code.

        Dedupe: by email (case-insensitive) else (full_name, account_id).
        on_match='skip' leaves the existing record untouched; 'update' refreshes
        the mapped fields.

        custom_fields: {cf_id_str: raw_value} — best-effort; a CF error appends
        to the error message but the row stays created/updated.
        tags: list of tag names to apply — best-effort (auto-create if absent).
        """
        # Leads store first_name/last_name; full_name is derived. The importer
        # maps the two parts separately (see csvio/mapping.py BUILTIN_FIELDS["lead"]).
        first_name = (values.get("first_name") or "").strip()
        last_name = (values.get("last_name") or "").strip()
        if not (first_name and last_name):
            return ("error", None, "first_name and last_name are required")
        full_name = compose_full_name(first_name, last_name)

        email = (values.get("email") or "").strip().lower() or None
        phone = normalize_phone(values.get("phone"), region=default_region) or None
        if not (email or phone):
            return ("error", None, "a lead needs an email or a phone")

        status, _known = coerce_enum(
            values.get("status"),
            valid=VALID_STATUSES,
            default="Natural",
            synonyms=LEAD_STATUS_SYNONYMS,
        )
        deal_potential_cents = parse_amount_to_cents(values.get("deal_potential_cents"))

        fields = dict(
            first_name=first_name,
            last_name=last_name,
            full_name=full_name,
            company_name=values.get("company_name") or None,
            title=values.get("title") or None,
            email=email,
            phone=phone,
            linkedin_url=normalize_linkedin_url(values.get("linkedin_url")) or None,
            status=status,
            source=values.get("source") or None,
            deal_potential_cents=deal_potential_cents,
            next_action=values.get("next_action") or None,
            notes=values.get("notes") or None,
        )

        # Dedupe lookup
        existing = None
        if email:
            existing = await self._repo.find_by_email(email, workspace_id=workspace_id)
        if existing is None and not email:
            existing = await self._repo.find_by_name_account(
                full_name, None, workspace_id=workspace_id
            )

        extra_errors: list[str] = []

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
                create_fields = {
                    k: v for k, v in fields.items() if k != "full_name" and v is not None
                }
                payload = LeadCreateIn(**create_fields)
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
                            record_kind="lead",
                            record_id=record_id,
                            value=raw_val,
                        )
                    except Exception as cf_exc:  # noqa: BLE001
                        extra_errors.append(f"cf:{cf_id_str}: {cf_exc}")

            # Best-effort: apply tags.
            if tags:
                from app.modules.tag.service import TagService

                tag_svc = TagService(self._session)
                for name in tags:
                    try:
                        await tag_svc.tag_record(
                            workspace_id=workspace_id,
                            record_kind="lead",
                            record_id=record_id,
                            name=name,
                            allow_create=True,
                        )
                    except Exception as tag_exc:  # noqa: BLE001
                        extra_errors.append(f"tag:{name}: {tag_exc}")

            err_msg = "; ".join(extra_errors) if extra_errors else None
            if extra_errors:
                row_status = "error"
            return (row_status, record_id, err_msg)
        except Exception as exc:  # noqa: BLE001 — per-row capture, never fatal
            return ("error", None, str(exc))

    async def import_duplicate_keys(
        self, *, workspace_id: uuid.UUID, emails: list[str], names: list[str]
    ) -> tuple[set[str], set[str]]:
        """Bulk pre-check for the import wizard's Validate step.

        Returns (existing emails, existing account-less full names) — the
        lowercased subsets of *emails* / *names* that would match a live lead
        under the same dedupe rules import_row applies (email CI primary;
        full name only for rows without an email).
        """
        return (
            await self._repo.filter_existing_emails(emails, workspace_id=workspace_id),
            await self._repo.filter_existing_names(names, workspace_id=workspace_id),
        )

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

            first_name, last_name = split_full_name(full_name)

            try:
                payload = LeadCreateIn(
                    first_name=first_name,
                    last_name=last_name,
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

    # ------------------------------------------------------------------
    # EPIC-21 / STORY-074 T4 — Report builder aggregation
    # ------------------------------------------------------------------

    async def aggregate(
        self,
        spec: AggregationSpec,
        *,
        ws_tz: str = "UTC",
    ) -> tuple[list[AggRow], AggTotals]:
        """Delegate to LeadRepository.aggregate().

        ``ws_tz`` is an IANA timezone string the caller resolves from
        WorkspaceService.get_workspace_timezone_currency() before calling here.
        """
        return await self._repo.aggregate(spec, ws_tz=ws_tz)
