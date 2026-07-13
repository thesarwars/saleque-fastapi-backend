from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.name_utils import compose_full_name
from app.core.schemas import AggregationSpec, AggRow, AggTotals, Dimension, Measure
from app.modules.lead.models import Lead
from app.modules.tag.models import RecordTag

# Returned by count_by_source; source is normalised (NULL → "Unknown").
LeadSourceBucket = tuple[str, int]


def _encode_cursor(value: str, lead_id: uuid.UUID) -> str:
    raw = f"{value}|{lead_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    # rsplit: the value part (e.g. a lead full_name) may itself contain "|"
    value, id_str = raw.rsplit("|", 1)
    return value, uuid.UUID(id_str)


class LeadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        first_name: str,
        last_name: str,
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
            first_name=first_name,
            last_name=last_name,
            full_name=compose_full_name(first_name, last_name),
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

    async def filter_existing_emails(
        self, emails: list[str], *, workspace_id: uuid.UUID
    ) -> set[str]:
        """Lowercased subset of *emails* already on a live lead.

        Bulk mirror of find_by_email for the import duplicate pre-check —
        *emails* must already be lowercased.
        """
        if not emails:
            return set()
        result = await self._session.execute(
            select(func.lower(Lead.email))
            .where(
                func.lower(Lead.email).in_(emails),
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
            .distinct()
        )
        return set(result.scalars().all())

    async def filter_existing_names(
        self, names: list[str], *, workspace_id: uuid.UUID
    ) -> set[str]:
        """Lowercased subset of *names* on a live, account-less lead.

        Bulk mirror of find_by_name_account(account_id=None) — the fallback
        dedupe key the import uses for rows without an email.
        """
        if not names:
            return set()
        result = await self._session.execute(
            select(func.lower(Lead.full_name))
            .where(
                func.lower(Lead.full_name).in_(names),
                Lead.account_id.is_(None),
                Lead.workspace_id == workspace_id,
                Lead.deleted_at.is_(None),
            )
            .distinct()
        )
        return set(result.scalars().all())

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
        created_from: datetime.datetime | None = None,
        created_to: datetime.datetime | None = None,
        q: str | None = None,
        sort: str = "updated_at",
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> tuple[list[Lead], str | None]:
        # Numbered pages need arbitrary jumps, which keyset cursors can't do, so
        # `offset` selects an OFFSET/LIMIT path. `cursor` (keyset) and `offset`
        # are mutually exclusive; offset wins and the cursor is ignored.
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
        # Created-in-range — the analytics "New Leads" KPI drill-down; mirrors
        # count_new's [created_from, created_to) half-open window exactly.
        if created_from is not None:
            stmt = stmt.where(Lead.created_at >= created_from)
        if created_to is not None:
            stmt = stmt.where(Lead.created_at < created_to)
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

        if sort == "name":
            if cursor and offset is None:
                pivot_val, pivot_id = _decode_cursor(cursor)
                stmt = stmt.where(
                    or_(
                        Lead.full_name > pivot_val,
                        (Lead.full_name == pivot_val) & (Lead.id > pivot_id),
                    )
                )
            stmt = stmt.order_by(Lead.full_name.asc(), Lead.id.asc())
        elif sort == "deal_potential":
            # NULL deal_potential_cents fall back to 0 so they still sort
            # deterministically (lowest) instead of clumping as NULLs.
            expr = func.coalesce(Lead.deal_potential_cents, 0)
            if cursor and offset is None:
                pivot_val, pivot_id = _decode_cursor(cursor)
                pivot_amount = int(pivot_val)
                stmt = stmt.where(
                    or_(expr < pivot_amount, (expr == pivot_amount) & (Lead.id < pivot_id))
                )
            stmt = stmt.order_by(expr.desc(), Lead.id.desc())
        else:  # updated_at (default)
            if cursor and offset is None:
                pivot_val, pivot_id = _decode_cursor(cursor)
                pivot_ts = datetime.datetime.fromisoformat(pivot_val)
                stmt = stmt.where(
                    or_(
                        Lead.updated_at < pivot_ts,
                        (Lead.updated_at == pivot_ts) & (Lead.id < pivot_id),
                    )
                )
            stmt = stmt.order_by(Lead.updated_at.desc(), Lead.id.desc())

        # Offset (numbered pages): jump straight to the window; no cursor to
        # return since the client drives paging by page number + total count.
        if offset is not None:
            stmt = stmt.offset(offset).limit(limit)
            result = await self._session.execute(stmt)
            return list(result.scalars().all()), None

        # Keyset (Load-more): fetch one extra row to derive the next cursor.
        stmt = stmt.limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            if sort == "name":
                cursor_val = last.full_name
            elif sort == "deal_potential":
                cursor_val = str(last.deal_potential_cents or 0)
            else:
                cursor_val = last.updated_at.isoformat()
            next_cursor = _encode_cursor(cursor_val, last.id)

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
        created_from: datetime.datetime | None = None,
        created_to: datetime.datetime | None = None,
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
        if created_from is not None:
            stmt = stmt.where(Lead.created_at >= created_from)
        if created_to is not None:
            stmt = stmt.where(Lead.created_at < created_to)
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
            if value is not None or key in {
                "next_action", "image_url", "company_name", "title",
            }:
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
        *,
        workspace_id: uuid.UUID,
    ) -> int:
        """COUNT of leads with created_at in [period_start, period_end).

        Scoped by an explicit ``workspace_id`` filter AND the session-level RLS
        policy. Analytics must not rely on RLS alone: a superuser DB connection
        bypasses even FORCE RLS, which would leak cross-workspace counts.
        """
        stmt = (
            select(func.count())
            .select_from(Lead)
            .where(
                Lead.workspace_id == workspace_id,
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
        *,
        workspace_id: uuid.UUID,
    ) -> list[LeadSourceBucket]:
        """GROUP BY source, count per source for [period_start, period_end).

        NULL source values are bucketed as the string "Unknown".
        Returns a list of (source_label, count) tuples ordered by count DESC.
        Explicitly workspace-scoped (see count_new).
        """
        source_label = func.coalesce(Lead.source, "Unknown").label("source_label")
        stmt = (
            select(source_label, func.count().label("n"))
            .select_from(Lead)
            .where(
                Lead.workspace_id == workspace_id,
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
        *,
        workspace_id: uuid.UUID,
    ) -> set[uuid.UUID]:
        """Return the set of lead ids whose created_at falls in [period_start, period_end).

        Explicitly workspace-scoped (see count_new); deleted leads excluded.
        Used by the analytics orchestrator to build the cohort set for
        conversion-rate computation (passed to DealService.converted_lead_count).
        """
        stmt = select(Lead.id).where(
            Lead.workspace_id == workspace_id,
            Lead.deleted_at.is_(None),
            Lead.created_at >= period_start,
            Lead.created_at < period_end,
        )
        result = await self._session.execute(stmt)
        return {row[0] for row in result.all()}

    # ------------------------------------------------------------------
    # EPIC-21 / STORY-074 T4 — Generic aggregation for report builder
    # ------------------------------------------------------------------

    async def aggregate(
        self,
        spec: AggregationSpec,
        *,
        ws_tz: str = "UTC",
    ) -> tuple[list[AggRow], AggTotals]:
        """Generic GROUP-BY aggregation on the leads table only (no joins).

        Workspace-scoped (spec.workspace_id) and RLS-enforced via session.
        deleted_at IS NULL always applied.

        Column mapping:
          Dimension.owner       → owner_user_id
          Dimension.status      → status
          Dimension.source      → source
          Dimension.date_period → date_trunc(bucket, created_at AT TIME ZONE ws_tz)

        Lead supports only Measure.count (validator enforces this upstream).
        """
        _dim_col_map = {
            Dimension.owner: Lead.owner_user_id,
            Dimension.status: Lead.status,
            Dimension.source: Lead.source,
        }

        # --- Build dimension SELECT + GROUP BY expressions ---
        dim_labels: list[str] = []
        select_dim: list = []
        group_by: list = []

        for dim in spec.dimensions:
            if dim == Dimension.date_period:
                raw = func.date_trunc(
                    spec.period_bucket.value,
                    func.timezone(ws_tz, Lead.created_at),
                )
                select_dim.append(raw.label("date_period"))
                group_by.append(raw)
                dim_labels.append("date_period")
            else:
                col = _dim_col_map[dim]
                select_dim.append(col.label(dim.value))
                group_by.append(col)
                dim_labels.append(dim.value)

        # --- Build measure SELECT expressions (lead supports count only) ---
        measure_labels: list[str] = []
        select_meas: list = []

        for measure in spec.measures:
            if measure == Measure.count:
                select_meas.append(func.count().label("count"))
                measure_labels.append("count")
            # Other measures are rejected by the validator upstream.

        # --- Build shared WHERE conditions ---
        where: list = [Lead.deleted_at.is_(None)]
        if spec.workspace_id:
            where.append(Lead.workspace_id == uuid.UUID(str(spec.workspace_id)))
        if spec.date_from:
            where.append(
                Lead.created_at
                >= datetime.datetime.combine(
                    spec.date_from, datetime.time.min, tzinfo=datetime.UTC
                )
            )
        if spec.date_to:
            where.append(
                Lead.created_at
                < datetime.datetime.combine(
                    spec.date_to + datetime.timedelta(days=1),
                    datetime.time.min,
                    tzinfo=datetime.UTC,
                )
            )

        _filter_cols = {
            "owner_user_id": Lead.owner_user_id,
            "status": Lead.status,
            "source": Lead.source,
        }
        for f in spec.filters:
            col = _filter_cols.get(f.field)
            if col is None:
                raise ValueError(
                    f"Filter field {f.field!r} is not allowed for lead aggregation. "
                    f"Allowed: {sorted(_filter_cols)}"
                )
            if f.op == "eq":
                where.append(col == f.value)
            elif f.op == "neq":
                where.append(col != f.value)
            elif f.op == "in":
                where.append(col.in_(f.value))
            elif f.op == "not_in":
                where.append(col.notin_(f.value))

        # --- Execute main GROUP BY query ---
        main_stmt = (
            select(*select_dim, *select_meas)
            .select_from(Lead)
            .where(*where)
            .group_by(*group_by)
        )
        result = await self._session.execute(main_stmt)
        raw_rows = result.all()

        agg_rows: list[AggRow] = []
        for row in raw_rows:
            dim_vals: dict[str, object] = {}
            for lbl in dim_labels:
                val = getattr(row, lbl)
                if isinstance(val, uuid.UUID):
                    val = str(val)
                elif isinstance(val, datetime.datetime):
                    val = val.strftime("%Y-%m-%d") if lbl == "date_period" else val.isoformat()
                elif isinstance(val, datetime.date):
                    val = val.isoformat()
                dim_vals[lbl] = val

            meas_vals: dict[str, object] = {}
            for lbl in measure_labels:
                val = getattr(row, lbl)
                if val is not None and not isinstance(val, (int, float)):
                    val = float(val)
                meas_vals[lbl] = val

            agg_rows.append(AggRow(dimension_values=dim_vals, measure_values=meas_vals))

        # --- Execute totals query (same WHERE, no GROUP BY) ---
        totals_stmt = select(*select_meas).select_from(Lead).where(*where)
        totals_result = await self._session.execute(totals_stmt)
        totals_row = totals_result.one()

        totals_vals: dict[str, object] = {}
        for lbl in measure_labels:
            val = getattr(totals_row, lbl)
            if val is not None and not isinstance(val, (int, float)):
                val = float(val)
            totals_vals[lbl] = val

        return agg_rows, AggTotals(totals=totals_vals)
