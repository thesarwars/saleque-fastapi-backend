from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.lead.models import Lead
from app.modules.tag.models import RecordTag

# Returned by count_by_source; source is normalised (NULL → "Unknown").
LeadSourceBucket = tuple[str, int]


def _encode_cursor(updated_at: datetime.datetime, lead_id: uuid.UUID) -> str:
    raw = f"{updated_at.isoformat()}|{lead_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime.datetime, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    ts_str, id_str = raw.split("|", 1)
    return datetime.datetime.fromisoformat(ts_str), uuid.UUID(id_str)


class LeadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        full_name: str,
        company_name: str | None = None,
        title: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        linkedin_url: str | None = None,
        status: str = "Natural",
        source: str | None = None,
        deal_potential_cents: int | None = None,
        currency: str = "USD",
        next_action: str | None = None,
        notes: str | None = None,
        image_url: str | None = None,
    ) -> Lead:
        lead = Lead(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            full_name=full_name,
            company_name=company_name,
            title=title,
            email=email.lower() if email else None,
            phone=phone,
            linkedin_url=linkedin_url,
            status=status,
            source=source,
            deal_potential_cents=deal_potential_cents,
            currency=currency,
            next_action=next_action,
            notes=notes,
            image_url=image_url,
        )
        self._session.add(lead)
        await self._session.flush()
        return lead

    async def get(self, lead_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Lead | None:
        result = await self._session.execute(
            select(Lead).where(
                Lead.id == lead_id,
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def find_by_email(self, email: str, *, workspace_id: uuid.UUID) -> Lead | None:
        """Case-insensitive email lookup for CSV import dedupe (EPIC-18)."""
        result = await self._session.execute(
            select(Lead)
            .where(
                func.lower(Lead.email) == email.strip().lower(),
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
            .order_by(Lead.created_at.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def find_by_name_account(
        self, full_name: str, account_id: uuid.UUID | None, *, workspace_id: uuid.UUID
    ) -> Lead | None:
        """Fallback dedupe by (full_name CI, account_id) when no email (EPIC-18)."""
        result = await self._session.execute(
            select(Lead)
            .where(
                func.lower(Lead.full_name) == full_name.strip().lower(),
                Lead.account_id == account_id,
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
            .order_by(Lead.created_at.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_for_export(
        self, *, workspace_id: uuid.UUID, after_id: uuid.UUID | None = None, batch: int = 500
    ) -> list[Lead]:
        """Keyset page of non-deleted leads ordered by id for streaming export."""
        stmt = select(Lead).where(
            Lead.workspace_id == workspace_id,
            Lead.deleted_at.is_(None),
        )
        if after_id is not None:
            stmt = stmt.where(Lead.id > after_id)
        stmt = stmt.order_by(Lead.id.asc()).limit(batch)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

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
    ) -> tuple[list[Lead], str | None]:
        stmt: Select = select(Lead).where(
            Lead.workspace_id == workspace_id,
            Lead.deleted_at.is_(None),
        )

        if status:
            stmt = stmt.where(Lead.status == status)
        if source:
            stmt = stmt.where(Lead.source == source)
        if owner_user_id:
            stmt = stmt.where(Lead.owner_user_id == owner_user_id)
        if account_id:
            stmt = stmt.where(Lead.account_id == account_id)
        if tag_id:
            stmt = stmt.where(
                Lead.id.in_(
                    select(RecordTag.record_id).where(
                        RecordTag.tag_id == tag_id,
                        RecordTag.record_kind == "lead",
                        RecordTag.workspace_id == workspace_id,
                    )
                )
            )
        if q:
            pattern = f"%{q.lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Lead.full_name).like(pattern),
                    func.lower(Lead.email).like(pattern),
                    func.lower(Lead.company_name).like(pattern),
                )
            )

        if cursor:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    Lead.updated_at < pivot_ts,
                    (Lead.updated_at == pivot_ts) & (Lead.id < pivot_id),
                )
            )

        stmt = stmt.order_by(Lead.updated_at.desc(), Lead.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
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
        source: str | None = None,
        owner_user_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        tag_id: uuid.UUID | None = None,
        q: str | None = None,
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(Lead)
            .where(
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
        )
        if status:
            stmt = stmt.where(Lead.status == status)
        if source:
            stmt = stmt.where(Lead.source == source)
        if owner_user_id:
            stmt = stmt.where(Lead.owner_user_id == owner_user_id)
        if account_id:
            stmt = stmt.where(Lead.account_id == account_id)
        if tag_id:
            stmt = stmt.where(
                Lead.id.in_(
                    select(RecordTag.record_id).where(
                        RecordTag.tag_id == tag_id,
                        RecordTag.record_kind == "lead",
                        RecordTag.workspace_id == workspace_id,
                    )
                )
            )
        if q:
            pattern = f"%{q.lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Lead.full_name).like(pattern),
                    func.lower(Lead.email).like(pattern),
                    func.lower(Lead.company_name).like(pattern),
                )
            )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def update(self, lead: Lead, **fields) -> Lead:
        for key, value in fields.items():
            if value is not None or key in {"next_action", "image_url", "company_name", "title"}:
                setattr(lead, key, value)
        await self._session.flush()
        return lead

    async def soft_delete(self, lead: Lead) -> None:
        lead.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    async def get_by_ids(
        self,
        ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> list[Lead]:
        result = await self._session.execute(
            select(Lead).where(
                Lead.id.in_(ids),
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    async def count_by_account_ids(
        self,
        account_ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> dict[uuid.UUID, int]:
        if not account_ids:
            return {}
        result = await self._session.execute(
            select(Lead.account_id, func.count())
            .where(
                Lead.account_id.in_(account_ids),
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
            .group_by(Lead.account_id)
        )
        return {row[0]: row[1] for row in result.all()}

    async def bulk_soft_delete(self, leads: list[Lead]) -> None:
        now = datetime.datetime.now(datetime.UTC)
        for lead in leads:
            lead.deleted_at = now
        await self._session.flush()

    # ------------------------------------------------------------------
    # Trash lifecycle (EPIC-16 / STORY-061)
    # ------------------------------------------------------------------

    async def list_soft_deleted(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Lead], int]:
        """Return (rows, total) for soft-deleted leads in this workspace."""
        count_stmt = (
            select(func.count())
            .select_from(Lead)
            .where(
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_not(None),
                Lead.purged_at.is_(None),
            )
        )
        total_result = await self._session.execute(count_stmt)
        total = total_result.scalar_one()

        stmt = (
            select(Lead)
            .where(
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_not(None),
                Lead.purged_at.is_(None),
            )
            .order_by(Lead.deleted_at.desc(), Lead.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        return rows, total

    async def get_soft_deleted(
        self, lead_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Lead | None:
        """Fetch a soft-deleted, not-yet-purged lead by id."""
        result = await self._session.execute(
            select(Lead).where(
                Lead.id == lead_id,
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_not(None),
                Lead.purged_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def restore_row(self, lead: Lead) -> Lead:
        """Clear deleted_at to un-delete this lead."""
        lead.deleted_at = None
        await self._session.flush()
        return lead

    async def purge_row(self, lead: Lead) -> None:
        """Set purged_at to mark this lead as purged (not visible in trash). Never hard-deletes."""
        lead.purged_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    async def hard_delete_row(self, lead: Lead) -> None:
        """Permanently DELETE the lead row from the database."""
        await self._session.delete(lead)
        await self._session.flush()

    async def bulk_update_owner(
        self,
        leads: list[Lead],
        owner_user_id: uuid.UUID,
    ) -> None:
        for lead in leads:
            lead.owner_user_id = owner_user_id
        await self._session.flush()

    # ------------------------------------------------------------------
    # Analytics aggregations (EPIC-14 / STORY-054)
    # ------------------------------------------------------------------

    async def count_new(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> int:
        """COUNT of leads with created_at in [period_start, period_end).

        Workspace isolation is enforced by the session-level RLS policy
        (app.workspace_id setting applied by get_db before each request).
        Callers must NOT add workspace_id filters here; RLS handles it.
        """
        stmt = (
            select(func.count())
            .select_from(Lead)
            .where(
                Lead.deleted_at.is_(None),
                Lead.created_at >= period_start,
                Lead.created_at < period_end,
            )
        )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def count_by_source(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> list[LeadSourceBucket]:
        """GROUP BY source, count per source for [period_start, period_end).

        NULL source values are bucketed as the string "Unknown".
        Returns a list of (source_label, count) tuples ordered by count DESC.
        """
        source_label = func.coalesce(Lead.source, "Unknown").label("source_label")
        stmt = (
            select(source_label, func.count().label("n"))
            .select_from(Lead)
            .where(
                Lead.deleted_at.is_(None),
                Lead.created_at >= period_start,
                Lead.created_at < period_end,
            )
            .group_by(source_label)
            .order_by(func.count().desc())
        )
        result = await self._session.execute(stmt)
        return [(row.source_label, row.n) for row in result.all()]

    async def count_all(self, *, workspace_id: uuid.UUID) -> int:
        """COUNT of all non-deleted leads in the workspace.

        Used by GetStartedService (EPIC-16, STORY-060) to check whether
        the first-lead milestone is complete.  Workspace isolation is
        enforced both by the explicit workspace_id filter and by the
        session-level RLS policy applied upstream.
        """
        stmt = (
            select(func.count())
            .select_from(Lead)
            .where(
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
        )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def ids_in_period(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
    ) -> set[uuid.UUID]:
        """Return the set of lead ids whose created_at falls in [period_start, period_end).

        Workspace isolation is enforced by the session-level RLS policy.
        Deleted leads are excluded (deleted_at IS NULL).
        Used by the analytics orchestrator to build the cohort set for
        conversion-rate computation (passed to DealService.converted_lead_count).
        """
        stmt = select(Lead.id).where(
            Lead.deleted_at.is_(None),
            Lead.created_at >= period_start,
            Lead.created_at < period_end,
        )
        result = await self._session.execute(stmt)
        return {row[0] for row in result.all()}
