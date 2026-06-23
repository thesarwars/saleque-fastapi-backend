from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy import Select, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.deal.models import Deal
from app.modules.tag.models import RecordTag

# ---------------------------------------------------------------------------
# Named result type for deals_by_stage aggregate
# ---------------------------------------------------------------------------


class StageCount:
    """Simple value object returned by DealRepository.deals_by_stage_counts."""

    __slots__ = ("stage_id", "count")

    def __init__(self, stage_id: uuid.UUID, count: int) -> None:
        self.stage_id = stage_id
        self.count = count


def _encode_cursor(value: str, deal_id: uuid.UUID) -> str:
    raw = f"{value}|{deal_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    value, id_str = raw.rsplit("|", 1)
    return value, uuid.UUID(id_str)


class DealRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        name: str,
        **fields,
    ) -> Deal:
        deal = Deal(
            organization_id=organization_id,
            workspace_id=workspace_id,
            owner_user_id=owner_user_id,
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            name=name,
            **fields,
        )
        self._session.add(deal)
        await self._session.flush()
        return deal

    async def get(self, deal_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Deal | None:
        result = await self._session.execute(
            select(Deal).where(
                Deal.id == deal_id,
                Deal.workspace_id == workspace_id,
                Deal.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _apply_filters(
        stmt: Select,
        *,
        workspace_id: uuid.UUID,
        stage_id: uuid.UUID | None = None,
        pipeline_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        owner_user_id: uuid.UUID | None = None,
        priority: str | None = None,
        source: str | None = None,
        tag_id: uuid.UUID | None = None,
        close_date_from: datetime.date | None = None,
        close_date_to: datetime.date | None = None,
        q: str | None = None,
    ) -> Select:
        stmt = stmt.where(
            Deal.workspace_id == workspace_id,
            Deal.deleted_at.is_(None),
        )
        if stage_id:
            stmt = stmt.where(Deal.stage_id == stage_id)
        if pipeline_id:
            stmt = stmt.where(Deal.pipeline_id == pipeline_id)
        if account_id:
            stmt = stmt.where(Deal.account_id == account_id)
        if owner_user_id:
            stmt = stmt.where(Deal.owner_user_id == owner_user_id)
        if priority:
            stmt = stmt.where(Deal.priority == priority)
        if source:
            stmt = stmt.where(Deal.source == source)
        if tag_id:
            stmt = stmt.where(
                Deal.id.in_(
                    select(RecordTag.record_id).where(
                        RecordTag.tag_id == tag_id,
                        RecordTag.record_kind == "deal",
                        RecordTag.workspace_id == workspace_id,
                    )
                )
            )
        # close_date filter — inclusive on both ends
        if close_date_from is not None:
            stmt = stmt.where(Deal.close_date >= close_date_from)
        if close_date_to is not None:
            stmt = stmt.where(Deal.close_date <= close_date_to)
        if q:
            # FTS via to_tsvector / to_tsquery using the stored vector column
            stmt = stmt.where(
                text(
                    "to_tsvector('english', deals.name || ' ' || coalesce(deals.contact_name, '')) "
                    "@@ plainto_tsquery('english', :q)"
                ).bindparams(q=q)
            )
        return stmt

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        stage_id: uuid.UUID | None = None,
        pipeline_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        owner_user_id: uuid.UUID | None = None,
        priority: str | None = None,
        source: str | None = None,
        tag_id: uuid.UUID | None = None,
        close_date_from: datetime.date | None = None,
        close_date_to: datetime.date | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[Deal], str | None]:
        stmt: Select = self._apply_filters(
            select(Deal),
            workspace_id=workspace_id,
            stage_id=stage_id,
            pipeline_id=pipeline_id,
            account_id=account_id,
            owner_user_id=owner_user_id,
            priority=priority,
            source=source,
            tag_id=tag_id,
            close_date_from=close_date_from,
            close_date_to=close_date_to,
            q=q,
        )

        # cursor pagination on updated_at desc
        if cursor:
            pivot_val, pivot_id = _decode_cursor(cursor)
            pivot_ts = datetime.datetime.fromisoformat(pivot_val)
            stmt = stmt.where(
                or_(
                    Deal.updated_at < pivot_ts,
                    (Deal.updated_at == pivot_ts) & (Deal.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Deal.updated_at.desc(), Deal.id.desc())
        stmt = stmt.limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.updated_at.isoformat(), last.id)
        return rows, next_cursor

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        stage_id: uuid.UUID | None = None,
        pipeline_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        owner_user_id: uuid.UUID | None = None,
        priority: str | None = None,
        source: str | None = None,
        tag_id: uuid.UUID | None = None,
        close_date_from: datetime.date | None = None,
        close_date_to: datetime.date | None = None,
        q: str | None = None,
    ) -> int:
        stmt = self._apply_filters(
            select(func.count()).select_from(Deal),
            workspace_id=workspace_id,
            stage_id=stage_id,
            pipeline_id=pipeline_id,
            account_id=account_id,
            owner_user_id=owner_user_id,
            priority=priority,
            source=source,
            tag_id=tag_id,
            close_date_from=close_date_from,
            close_date_to=close_date_to,
            q=q,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def update(self, deal: Deal, **fields) -> Deal:
        for key, value in fields.items():
            setattr(deal, key, value)
        # Touch updated_at
        deal.updated_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()
        return deal

    async def update_with_if_match(
        self,
        deal: Deal,
        if_match: datetime.datetime,
        **fields,
    ) -> Deal | None:
        """Atomic optimistic concurrency guard.

        Issues a single UPDATE ... WHERE id=:id AND workspace_id=:ws AND updated_at=:if_match
        so the guard and the write happen atomically with no TOCTOU race.

        Returns the updated deal (with refreshed state) if the guard matched,
        or None when another writer already changed updated_at (caller raises 409).
        The current updated_at value from the DB can be fetched by the caller after
        a conflict for inclusion in the error response.
        """
        now = datetime.datetime.now(datetime.UTC)
        set_values = {key: value for key, value in fields.items()}
        set_values["updated_at"] = now

        stmt = (
            update(Deal)
            .where(
                Deal.id == deal.id,
                Deal.workspace_id == deal.workspace_id,
                Deal.updated_at == if_match,
            )
            .values(**set_values)
            .returning(Deal)
        )
        result = await self._session.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            return None
        # Keep the in-memory object in sync with what the DB now holds.
        await self._session.refresh(deal)
        return deal

    async def soft_delete(self, deal: Deal) -> None:
        deal.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    # ------------------------------------------------------------------
    # Board query: deals for a pipeline, per-stage, limited to 50 + cursor
    # ------------------------------------------------------------------

    async def board_deals_for_pipeline(
        self,
        *,
        workspace_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Deal], str | None]:
        stmt = select(Deal).where(
            Deal.workspace_id == workspace_id,
            Deal.pipeline_id == pipeline_id,
            Deal.stage_id == stage_id,
            Deal.deleted_at.is_(None),
        )
        if cursor:
            pivot_val, pivot_id = _decode_cursor(cursor)
            pivot_ts = datetime.datetime.fromisoformat(pivot_val)
            stmt = stmt.where(
                or_(
                    Deal.updated_at < pivot_ts,
                    (Deal.updated_at == pivot_ts) & (Deal.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Deal.updated_at.desc(), Deal.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.updated_at.isoformat(), last.id)
        return rows, next_cursor

    # ------------------------------------------------------------------
    # Account rollup: open deals count + sum of amount_cents
    # open = NON-terminal stage (via subquery on pipeline_stages) AND deleted_at IS NULL
    # ------------------------------------------------------------------

    async def rollup_by_account_ids(
        self,
        account_ids: list[uuid.UUID],
        *,
        workspace_id: uuid.UUID,
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """Return {account_id: (open_deals_count, sum_amount_cents)}.

        Open = deleted_at IS NULL AND stage is NOT terminal.
        We join pipeline_stages to filter non-terminal stages.
        """
        from app.modules.pipeline.models import PipelineStage

        if not account_ids:
            return {}

        stmt = (
            select(
                Deal.account_id,
                func.count(Deal.id).label("cnt"),
                func.coalesce(func.sum(Deal.amount_cents), 0).label("total_cents"),
            )
            .join(PipelineStage, PipelineStage.id == Deal.stage_id)
            .where(
                Deal.workspace_id == workspace_id,
                Deal.account_id.in_(account_ids),
                Deal.deleted_at.is_(None),
                PipelineStage.is_terminal.is_(False),
                PipelineStage.deleted_at.is_(None),
            )
            .group_by(Deal.account_id)
        )
        result = await self._session.execute(stmt)
        rows = result.all()
        out: dict[uuid.UUID, tuple[int, int]] = {}
        for row in rows:
            if row.account_id is not None:
                out[row.account_id] = (int(row.cnt), int(row.total_cents))
        return out

    # ------------------------------------------------------------------
    # Analytics aggregates (EPIC-14 / STORY-054)
    #
    # All methods operate on a SINGLE table (deals) only — no cross-module
    # joins.  The caller (analytics orchestrator) resolves cross-module
    # dependencies (win_stage_ids from PipelineService, lead cohort ids
    # from LeadService) and passes them as plain id sets.
    # ------------------------------------------------------------------

    async def revenue_summary(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
    ) -> int:
        """SUM(amount_cents) of WON deals whose closed_at is in [start, end).

        Returns 0 when win_stage_ids is empty or no matching deals exist.
        No FX normalization — amounts are summed as-is (MVP rule).
        """
        if not win_stage_ids:
            return 0

        stmt = select(func.coalesce(func.sum(Deal.amount_cents), 0)).where(
            Deal.stage_id.in_(win_stage_ids),
            Deal.closed_at >= period_start,
            Deal.closed_at < period_end,
            Deal.deleted_at.is_(None),
        )
        result = await self._session.execute(stmt)
        return int(result.scalar_one())

    async def won_count(
        self,
        period_start: datetime.datetime,
        period_end: datetime.datetime,
        win_stage_ids: frozenset[uuid.UUID],
    ) -> int:
        """COUNT of WON deals whose closed_at is in [start, end).

        Returns 0 when win_stage_ids is empty.
        """
        if not win_stage_ids:
            return 0

        stmt = (
            select(func.count())
            .select_from(Deal)
            .where(
                Deal.stage_id.in_(win_stage_ids),
                Deal.closed_at >= period_start,
                Deal.closed_at < period_end,
                Deal.deleted_at.is_(None),
            )
        )
        result = await self._session.execute(stmt)
        return int(result.scalar_one())

    async def deals_by_stage_counts(
        self,
    ) -> list[StageCount]:
        """GROUP BY stage_id: count of ALL non-deleted deals (current pipeline snapshot).

        This is a point-in-time snapshot of the open pipeline distribution across
        stages — it includes OPEN deals (closed_at IS NULL) as well as terminal
        deals that have not been soft-deleted.  It intentionally has NO closed_at
        period filter; period-bound filtering is only used for the Revenue and
        Deals-Closed KPIs (which anchor on won deals' closed_at).

        See STORY-054 note: dealsByStage = current pipeline snapshot (all non-deleted
        deals grouped by stage_id), distinct from the closed_at-anchored KPIs.

        deleted_at IS NULL enforced.
        """
        stmt = (
            select(
                Deal.stage_id,
                func.count(Deal.id).label("cnt"),
            )
            .where(
                Deal.deleted_at.is_(None),
            )
            .group_by(Deal.stage_id)
        )
        result = await self._session.execute(stmt)
        return [StageCount(stage_id=row.stage_id, count=int(row.cnt)) for row in result.all()]

    async def converted_lead_count(
        self,
        lead_ids: frozenset[uuid.UUID],
    ) -> int:
        """COUNT(DISTINCT linked_lead_id) where linked_lead_id IN lead_ids.

        Option (b): the cohort of leads created in the target period is
        computed externally (by LeadService / the analytics orchestrator in T8)
        and passed in as ``lead_ids``.  This keeps the query single-table and
        avoids any cross-module join.

        Returns 0 when lead_ids is empty.
        """
        if not lead_ids:
            return 0

        stmt = select(func.count(Deal.linked_lead_id.distinct())).where(
            Deal.linked_lead_id.in_(lead_ids),
            Deal.deleted_at.is_(None),
        )
        result = await self._session.execute(stmt)
        return int(result.scalar_one())
