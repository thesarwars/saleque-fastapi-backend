from __future__ import annotations

import base64
import datetime
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.schemas import AggregationSpec, AggRow, AggTotals, Dimension, Measure
from app.modules.activity.models import Activity


def _encode_cursor(occurred_at: datetime.datetime, activity_id: uuid.UUID) -> str:
    raw = f"{occurred_at.isoformat()}|{activity_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime.datetime, uuid.UUID]:
    raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    ts_str, id_str = raw.split("|", 1)
    return datetime.datetime.fromisoformat(ts_str), uuid.UUID(id_str)


class ActivityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        kind: str | None = None,
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 50,
    ) -> tuple[list[Activity], str | None]:
        # Numbered pages need arbitrary jumps, which keyset cursors can't do, so
        # `offset` selects an OFFSET/LIMIT path. `cursor` (keyset) and `offset`
        # are mutually exclusive; offset wins and the cursor is ignored.
        stmt = select(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.parent_kind == parent_kind,
            Activity.parent_id == parent_id,
            Activity.deleted_at.is_(None),
        )
        # Single-kind views (Notes, Email) filter here rather than client-side, so
        # that count() below reports the same population the rows are drawn from.
        if kind:
            stmt = stmt.where(Activity.kind == kind)
        if cursor and offset is None:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    Activity.occurred_at < pivot_ts,
                    (Activity.occurred_at == pivot_ts) & (Activity.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Activity.occurred_at.desc(), Activity.id.desc())

        if offset is not None:
            stmt = stmt.offset(offset).limit(limit)
            result = await self._session.execute(stmt)
            return list(result.scalars().all()), None

        stmt = stmt.limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.occurred_at, last.id)

        return rows, next_cursor

    async def list_unmatched(
        self,
        *,
        workspace_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Activity], str | None]:
        """List unmatched inbound activities (parent_kind='unmatched', no parent).

        Powers the workspace-wide "/inbox" triage queue (STORY-038). Same
        keyset pagination contract as list(), ordered by occurred_at DESC.
        """
        stmt = select(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.parent_kind == "unmatched",
            Activity.parent_id.is_(None),
            Activity.deleted_at.is_(None),
        )
        if cursor:
            pivot_ts, pivot_id = _decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    Activity.occurred_at < pivot_ts,
                    (Activity.occurred_at == pivot_ts) & (Activity.id < pivot_id),
                )
            )
        stmt = stmt.order_by(Activity.occurred_at.desc(), Activity.id.desc()).limit(limit + 1)

        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())

        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor(last.occurred_at, last.id)

        return rows, next_cursor

    async def count_unmatched(self, *, workspace_id: uuid.UUID) -> int:
        result = await self._session.execute(
            select(func.count()).select_from(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.parent_kind == "unmatched",
                Activity.parent_id.is_(None),
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one()

    async def count(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
        kind: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.parent_kind == parent_kind,
            Activity.parent_id == parent_id,
            Activity.deleted_at.is_(None),
        )
        if kind:
            stmt = stmt.where(Activity.kind == kind)
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def count_inbound_emails(self, *, workspace_id: uuid.UUID) -> int:
        """Count non-deleted inbound email activities for the workspace.

        Used by GetStartedService (EPIC-16, STORY-060) to determine whether the
        connect-inbox milestone is complete: a workspace that has received at
        least one inbound email has demonstrably connected its forwarding inbox.
        Inbound emails are created with kind='email', direction='inbound'
        (matched to a record or filed under the 'unmatched' inbox queue).
        """
        result = await self._session.execute(
            select(func.count()).select_from(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.kind == "email",
                Activity.direction == "inbound",
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one()

    async def get(
        self, activity_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Activity | None:
        result = await self._session.execute(
            select(Activity).where(
                Activity.id == activity_id,
                Activity.workspace_id == workspace_id,
                Activity.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def recent(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 10,
    ) -> list[Activity]:
        """Return the most-recent non-deleted activities for the workspace.

        Ordered newest-first (occurred_at DESC, id DESC). RLS is enforced by
        the session's app.workspace_id setting applied upstream.
        """
        result = await self._session.execute(
            select(Activity)
            .where(
                Activity.workspace_id == workspace_id,
                Activity.deleted_at.is_(None),
            )
            .order_by(Activity.occurred_at.desc(), Activity.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def create(self, **fields) -> Activity:
        activity = Activity(**fields)
        self._session.add(activity)
        await self._session.flush()
        return activity

    async def update_body(self, activity: Activity, body: str) -> Activity:
        activity.body = body
        await self._session.flush()
        return activity

    async def soft_delete(self, activity: Activity) -> None:
        activity.deleted_at = datetime.datetime.now(datetime.UTC)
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
    ) -> tuple[list[Activity], int]:
        """Return (rows, total) for soft-deleted activities in this workspace."""
        base = select(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.deleted_at.is_not(None),
            Activity.purged_at.is_(None),
        )
        count_stmt = select(func.count()).select_from(Activity).where(
            Activity.workspace_id == workspace_id,
            Activity.deleted_at.is_not(None),
            Activity.purged_at.is_(None),
        )
        total_result = await self._session.execute(count_stmt)
        total = total_result.scalar_one()

        stmt = (
            base
            .order_by(Activity.deleted_at.desc(), Activity.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        rows = list(result.scalars().all())
        return rows, total

    async def list_soft_deleted_for_parent(
        self,
        *,
        workspace_id: uuid.UUID,
        parent_kind: str,
        parent_id: uuid.UUID,
    ) -> list[Activity]:
        """Return all soft-deleted activities for a given parent (used by cascade restore/purge)."""
        result = await self._session.execute(
            select(Activity).where(
                Activity.workspace_id == workspace_id,
                Activity.parent_kind == parent_kind,
                Activity.parent_id == parent_id,
                Activity.deleted_at.is_not(None),
            )
        )
        return list(result.scalars().all())

    async def restore_row(self, activity: Activity) -> Activity:
        """Clear deleted_at to un-delete this activity."""
        activity.deleted_at = None
        await self._session.flush()
        return activity

    async def hard_delete_row(self, activity: Activity) -> None:
        """Permanently DELETE the activity row from the database."""
        await self._session.delete(activity)
        await self._session.flush()

    async def get_soft_deleted(
        self, activity_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Activity | None:
        """Fetch a soft-deleted, not-yet-purged activity by id."""
        result = await self._session.execute(
            select(Activity).where(
                Activity.id == activity_id,
                Activity.workspace_id == workspace_id,
                Activity.deleted_at.is_not(None),
                Activity.purged_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def purge_row(self, activity: Activity) -> None:
        """Set purged_at to mark this activity as purged (not visible in trash). Never hard-deletes."""
        activity.purged_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    # ------------------------------------------------------------------
    # EPIC-21 / STORY-074 T4 — Generic aggregation for report builder
    # ------------------------------------------------------------------

    async def aggregate(
        self,
        spec: AggregationSpec,
        *,
        ws_tz: str = "UTC",
    ) -> tuple[list[AggRow], AggTotals]:
        """Generic GROUP-BY aggregation on the activities table only (no joins).

        Workspace-scoped (spec.workspace_id) and RLS-enforced via session.
        deleted_at IS NULL always applied.

        Column mapping (NOTE: Activity has actor_user_id, not owner_user_id):
          Dimension.owner       → actor_user_id
          Dimension.kind        → kind
          Dimension.date_period → date_trunc(bucket, created_at AT TIME ZONE ws_tz)

        Activity supports only Measure.count (validator enforces this upstream).
        """
        _dim_col_map = {
            # Activity uses actor_user_id; Dimension.owner maps to it.
            Dimension.owner: Activity.actor_user_id,
            Dimension.kind: Activity.kind,
        }

        # --- Build dimension SELECT + GROUP BY expressions ---
        dim_labels: list[str] = []
        select_dim: list = []
        group_by: list = []

        for dim in spec.dimensions:
            if dim == Dimension.date_period:
                raw = func.date_trunc(
                    spec.period_bucket.value,
                    func.timezone(ws_tz, Activity.created_at),
                )
                select_dim.append(raw.label("date_period"))
                group_by.append(raw)
                dim_labels.append("date_period")
            else:
                col = _dim_col_map[dim]
                select_dim.append(col.label(dim.value))
                group_by.append(col)
                dim_labels.append(dim.value)

        # --- Build measure SELECT expressions (activity supports count only) ---
        measure_labels: list[str] = []
        select_meas: list = []

        for measure in spec.measures:
            if measure == Measure.count:
                select_meas.append(func.count().label("count"))
                measure_labels.append("count")

        # --- Build shared WHERE conditions ---
        where: list = [Activity.deleted_at.is_(None)]
        if spec.workspace_id:
            where.append(Activity.workspace_id == uuid.UUID(str(spec.workspace_id)))
        if spec.date_from:
            where.append(
                Activity.created_at
                >= datetime.datetime.combine(
                    spec.date_from, datetime.time.min, tzinfo=datetime.UTC
                )
            )
        if spec.date_to:
            where.append(
                Activity.created_at
                < datetime.datetime.combine(
                    spec.date_to + datetime.timedelta(days=1),
                    datetime.time.min,
                    tzinfo=datetime.UTC,
                )
            )

        _filter_cols = {
            "actor_user_id": Activity.actor_user_id,
            "kind": Activity.kind,
            "parent_kind": Activity.parent_kind,
        }
        for f in spec.filters:
            col = _filter_cols.get(f.field)
            if col is None:
                raise ValueError(
                    f"Filter field {f.field!r} is not allowed for activity aggregation. "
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
            .select_from(Activity)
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
        totals_stmt = select(*select_meas).select_from(Activity).where(*where)
        totals_result = await self._session.execute(totals_stmt)
        totals_row = totals_result.one()

        totals_vals: dict[str, object] = {}
        for lbl in measure_labels:
            val = getattr(totals_row, lbl)
            if val is not None and not isinstance(val, (int, float)):
                val = float(val)
            totals_vals[lbl] = val

        return agg_rows, AggTotals(totals=totals_vals)
