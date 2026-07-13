"""Analytics orchestration service — EPIC-14, STORY-054, T8/T10.

Pure orchestration: no SQL, no ORM models imported, no direct DB access.
All data is gathered by calling the injected module services with the
same AsyncSession so that session-level RLS policies apply uniformly.

CSV rendering (T10)
-------------------
``render_overview_csv(overview)`` is a module-level helper that serialises
an already-computed ``AnalyticsOverviewOut`` to CSV bytes.  It lives here
because it is pure computation on a known schema, not a new I/O concern.
No SQL or ORM access is performed inside this function.

Period-bound semantics
----------------------
All periods are half-open UTC intervals [start, end).

The workspace timezone is used to anchor the *local* calendar day
boundaries, which are then converted to UTC using zoneinfo.ZoneInfo so
that DST transitions are handled correctly.  Naive ``timedelta`` arithmetic
on UTC datetimes is intentionally avoided.

Range definitions (in workspace-local time):

* ``7d``    — the trailing 7 calendar days: from the start of the day
               that is 6 days before *today* (local) through the *end* of
               today (local), i.e., [today-6d 00:00, tomorrow 00:00).
* ``30d``   — trailing 30 calendar days (same pattern, 29 days back).
* ``90d``   — trailing 90 calendar days (same pattern, 89 days back).
* ``ytd``   — from Jan 1 of the current year (local) through the end
               of today (local).
* ``year``  — the full current calendar year (local):
               [Jan 1 00:00, Jan 1 of next year 00:00).
* ``custom``— ``from_`` is the first local date (inclusive);
               ``to`` is the *last* local date (inclusive, so the UTC end
               is set to the start of the day after ``to``).

The prior period for each range is the immediately preceding interval of
the same length as the current period, anchored at the UTC level:

    prior_end   = current_start
    prior_start = current_start - (current_end - current_start)
"""

from __future__ import annotations

import csv
import datetime
import io
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.activity.service import ActivityService
from app.modules.analytics.schemas import (
    AnalyticsActivityItem,
    AnalyticsOverviewOut,
    AnalyticsRange,
    DealsByStageItem,
    KpisOut,
    KpiValue,
    LeadsBySourceItem,
    RevenueKpi,
    RevenueSeriesOut,
    RevenueSeriesPoint,
)
from app.modules.deal.service import DealService
from app.modules.lead.service import LeadService
from app.modules.pipeline.service import PipelineService
from app.modules.workspace.service import WorkspaceService

# ---------------------------------------------------------------------------
# Helpers: period-bound computation
# ---------------------------------------------------------------------------


def _local_midnight(date: datetime.date, tz: ZoneInfo) -> datetime.datetime:
    """Return the aware UTC datetime for midnight on *date* in *tz*."""
    naive = datetime.datetime(date.year, date.month, date.day, 0, 0, 0)
    local_aware = naive.replace(tzinfo=tz)
    return local_aware.astimezone(datetime.UTC)


def _resolve_bounds(
    range_: AnalyticsRange,
    from_: datetime.date | None,
    to: datetime.date | None,
    today_local: datetime.date,
    tz: ZoneInfo,
) -> tuple[datetime.datetime, datetime.datetime]:
    """Compute (period_start, period_end) as UTC datetimes for *range_*.

    Both bounds are computed from local-date midnight values so that DST
    transitions are respected.  The returned interval is half-open:
    [period_start, period_end).
    """
    match range_:
        case AnalyticsRange.seven_d:
            start_date = today_local - datetime.timedelta(days=6)
            end_date = today_local + datetime.timedelta(days=1)
        case AnalyticsRange.thirty_d:
            start_date = today_local - datetime.timedelta(days=29)
            end_date = today_local + datetime.timedelta(days=1)
        case AnalyticsRange.ninety_d:
            start_date = today_local - datetime.timedelta(days=89)
            end_date = today_local + datetime.timedelta(days=1)
        case AnalyticsRange.ytd:
            start_date = today_local.replace(month=1, day=1)
            end_date = today_local + datetime.timedelta(days=1)
        case AnalyticsRange.year:
            start_date = today_local.replace(month=1, day=1)
            end_date = today_local.replace(year=today_local.year + 1, month=1, day=1)
        case AnalyticsRange.custom:
            if from_ is None or to is None:
                raise ValueError("from_ and to are required for range=custom")
            start_date = from_
            end_date = to + datetime.timedelta(days=1)
        case _:  # pragma: no cover
            raise ValueError(f"Unknown range: {range_!r}")

    return _local_midnight(start_date, tz), _local_midnight(end_date, tz)


def _prior_bounds(
    current_start: datetime.datetime,
    current_end: datetime.datetime,
) -> tuple[datetime.datetime, datetime.datetime]:
    """Return the prior period immediately preceding the current period.

    The prior period has the same duration as the current period and ends
    exactly where the current period starts, so there is no gap or overlap.
    Arithmetic is in UTC timedelta (duration in seconds), which is correct
    once the local-to-UTC conversion is already done for the current bounds.
    """
    duration = current_end - current_start
    prior_start = current_start - duration
    prior_end = current_start
    return prior_start, prior_end


# ---------------------------------------------------------------------------
# Conversion-rate helper
# ---------------------------------------------------------------------------


# Number of days at or below which daily bucketing is used; above → monthly.
_DAILY_GRANULARITY_THRESHOLD_DAYS = 90


def _granularity(current_start: datetime.datetime, current_end: datetime.datetime) -> str:
    """Choose ``"daily"`` or ``"monthly"`` based on the period length.

    Ranges of 90 days or fewer use daily buckets (7d / 30d / 90d and short
    custom ranges).  Ranges longer than 90 days (ytd / year / long custom)
    use monthly buckets.
    """
    delta_days = (current_end - current_start).days
    if delta_days <= _DAILY_GRANULARITY_THRESHOLD_DAYS:
        return "daily"
    return "monthly"


def _conversion_rate(converted: int, new_leads: int) -> float:
    """Compute (converted / new_leads) * 100, returning 0 when new_leads == 0."""
    if new_leads == 0:
        return 0.0
    return (converted / new_leads) * 100.0


# ---------------------------------------------------------------------------
# ActivityOut → AnalyticsActivityItem adapter
# ---------------------------------------------------------------------------


def _adapt_activity(act_out) -> AnalyticsActivityItem:  # type: ignore[no-untyped-def]
    """Convert an ActivityOut from the activity module to AnalyticsActivityItem.

    Accepts an ActivityOut instance (duck-typed so we avoid importing the
    activity module's schemas into this file beyond what is needed).
    The field set mirrors ActivityOut exactly; ``updated_at`` is present on
    ActivityOut but not on AnalyticsActivityItem (omitted by design).
    """
    from app.modules.analytics.schemas import AnalyticsActivityActor

    actor = None
    if act_out.actor is not None:
        actor = AnalyticsActivityActor(
            id=act_out.actor.id,
            full_name=act_out.actor.full_name,
            email=act_out.actor.email,
        )

    return AnalyticsActivityItem(
        id=act_out.id,
        workspace_id=act_out.workspace_id,
        actor_user_id=act_out.actor_user_id,
        actor=actor,
        parent_kind=act_out.parent_kind,
        parent_id=act_out.parent_id,
        kind=act_out.kind,
        direction=act_out.direction,
        subject=act_out.subject,
        body=act_out.body,
        payload=act_out.payload,
        occurred_at=act_out.occurred_at,
        created_at=act_out.created_at,
    )


# ---------------------------------------------------------------------------
# Analytics orchestration service
# ---------------------------------------------------------------------------


class AnalyticsService:
    """Orchestrate per-module services to produce the analytics overview payload.

    Rules (enforced by convention, guarded by tests):
    - No SQL or ORM access within this class.
    - No imports of any other module's ``models.py``.
    - Each module service is constructed with the same session so that
      row-level security policies apply consistently.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def overview(
        self,
        workspace_id: uuid.UUID,
        range_: AnalyticsRange,
        from_: datetime.date | None = None,
        to: datetime.date | None = None,
    ) -> AnalyticsOverviewOut:
        """Return a fully assembled AnalyticsOverviewOut for the given range.

        Parameters
        ----------
        workspace_id:
            The workspace to scope all queries to (passed through to each
            sub-service; RLS is further enforced at the session level).
        range_:
            One of the AnalyticsRange presets or ``custom``.
        from_:
            Required when ``range_=custom``; the first day of the period
            (inclusive) in the workspace's local timezone.
        to:
            Required when ``range_=custom``; the last day of the period
            (inclusive) in the workspace's local timezone.
        """
        # ------------------------------------------------------------------
        # Step 1: resolve workspace timezone + currency
        # ------------------------------------------------------------------
        ws_svc = WorkspaceService(self._session)
        timezone_str, currency = await ws_svc.get_workspace_timezone_currency(workspace_id)
        tz = ZoneInfo(timezone_str)

        # ------------------------------------------------------------------
        # Step 2: compute current and prior UTC bounds
        # ------------------------------------------------------------------
        now_utc = datetime.datetime.now(datetime.UTC)
        today_local = now_utc.astimezone(tz).date()

        current_start, current_end = _resolve_bounds(range_, from_, to, today_local, tz)
        prior_start, prior_end = _prior_bounds(current_start, current_end)

        # ------------------------------------------------------------------
        # Step 3: win stage ids (used by deal metrics to filter WON-only)
        # ------------------------------------------------------------------
        pipeline_svc = PipelineService(self._session)
        win_ids: frozenset[uuid.UUID] = frozenset(await pipeline_svc.win_stage_ids(workspace_id))

        # ------------------------------------------------------------------
        # Step 4: gather all metrics concurrently (sequential for clarity;
        # could use asyncio.gather but services share the same session so
        # concurrent execution is not safe with most async DB drivers)
        # ------------------------------------------------------------------
        deal_svc = DealService(self._session)
        lead_svc = LeadService(self._session)
        activity_svc = ActivityService(self._session)

        # Current period
        cur_revenue = await deal_svc.revenue_summary(current_start, current_end, win_ids, workspace_id=workspace_id)
        cur_won = await deal_svc.won_count(current_start, current_end, win_ids, workspace_id=workspace_id)
        # deals_by_stage is a current pipeline snapshot (no period filter — see STORY-054).
        cur_stage_counts = await deal_svc.deals_by_stage(workspace_id=workspace_id)

        cur_lead_ids: frozenset[uuid.UUID] = frozenset(
            await lead_svc.lead_ids_in_period(current_start, current_end, workspace_id=workspace_id)
        )
        cur_new_leads = await lead_svc.new_lead_count(current_start, current_end, workspace_id=workspace_id)
        cur_converted = await deal_svc.converted_lead_count(cur_lead_ids, workspace_id=workspace_id)
        cur_leads_by_source = await lead_svc.leads_by_source(current_start, current_end, workspace_id=workspace_id)

        # Prior period
        prior_revenue = await deal_svc.revenue_summary(prior_start, prior_end, win_ids, workspace_id=workspace_id)
        prior_won = await deal_svc.won_count(prior_start, prior_end, win_ids, workspace_id=workspace_id)
        prior_lead_ids: frozenset[uuid.UUID] = frozenset(
            await lead_svc.lead_ids_in_period(prior_start, prior_end, workspace_id=workspace_id)
        )
        prior_new_leads = await lead_svc.new_lead_count(prior_start, prior_end, workspace_id=workspace_id)
        prior_converted = await deal_svc.converted_lead_count(prior_lead_ids, workspace_id=workspace_id)

        # Recent activity (last 10 workspace-wide)
        recent_activities = await activity_svc.recent(workspace_id=workspace_id, limit=10)

        # ------------------------------------------------------------------
        # Step 5: conversion rates (guard against division by zero)
        # ------------------------------------------------------------------
        cur_conv_rate = _conversion_rate(cur_converted, cur_new_leads)
        prior_conv_rate = _conversion_rate(prior_converted, prior_new_leads)

        # ------------------------------------------------------------------
        # Step 6: stage name lookup for DealsByStageItem labels
        # We call PipelineService.list() which returns Pipeline objects
        # (with stages eager-loaded).  No model imports required here.
        # ------------------------------------------------------------------
        stage_name_map: dict[uuid.UUID, str] = {}
        pipelines = await pipeline_svc.list(workspace_id=workspace_id)
        for pipeline in pipelines:
            for stage in pipeline.stages:
                if stage.deleted_at is None:
                    stage_name_map[stage.id] = stage.name

        # ------------------------------------------------------------------
        # Step 7: assemble output schemas
        # ------------------------------------------------------------------
        kpis = KpisOut(
            revenue=RevenueKpi(
                current=float(cur_revenue),
                previous=float(prior_revenue),
                delta=float(cur_revenue - prior_revenue),
                currency=currency,
            ),
            deals_closed=KpiValue(
                current=float(cur_won),
                previous=float(prior_won),
                delta=float(cur_won - prior_won),
            ),
            new_leads=KpiValue(
                current=float(cur_new_leads),
                previous=float(prior_new_leads),
                delta=float(cur_new_leads - prior_new_leads),
            ),
            conversion_rate=KpiValue(
                current=cur_conv_rate,
                previous=prior_conv_rate,
                delta=cur_conv_rate - prior_conv_rate,
            ),
        )

        deals_by_stage = [
            DealsByStageItem(
                stage_id=sc.stage_id,
                label=stage_name_map.get(sc.stage_id, "Unknown Stage"),
                count=sc.count,
            )
            for sc in cur_stage_counts
        ]

        leads_by_source = [
            LeadsBySourceItem(source=source, count=count) for source, count in cur_leads_by_source
        ]

        recent_activity = [_adapt_activity(a) for a in recent_activities]

        # ------------------------------------------------------------------
        # Step 8: revenue time series (T9)
        # ------------------------------------------------------------------
        gran = _granularity(current_start, current_end)
        raw_points = await deal_svc.revenue_series(
            current_start,
            current_end,
            win_ids,
            granularity=gran,
            tz_name=timezone_str,
            workspace_id=workspace_id,
        )
        revenue_series_out = RevenueSeriesOut(
            points=[
                RevenueSeriesPoint(date=p.bucket_start, amount_cents=p.amount_cents)
                for p in raw_points
            ],
            currency=currency,
        )

        return AnalyticsOverviewOut(
            currency=currency,
            kpis=kpis,
            periodStart=current_start,
            periodEnd=current_end,
            revenueSeries=revenue_series_out,
            leadsBySource=leads_by_source,
            dealsByStage=deals_by_stage,
            recentActivity=recent_activity,
        )


# ---------------------------------------------------------------------------
# CSV rendering (T10) — pure computation on an already-fetched payload
# ---------------------------------------------------------------------------


def render_overview_csv(overview: AnalyticsOverviewOut) -> bytes:
    """Serialise an ``AnalyticsOverviewOut`` to UTF-8 CSV bytes.

    The CSV has three sections separated by blank rows:
    1. KPIs (revenue, deals_closed, new_leads, conversion_rate).
    2. Leads by source.
    3. Deals by stage.

    Recent activity is intentionally omitted — it contains free-form text
    that does not map cleanly to a tabular export and is unlikely to be
    useful in a spreadsheet.

    No SQL or ORM access is performed here.  The function is intentionally
    module-level (not a method) so it can be imported and tested independently
    of the class and its async session.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)

    currency = overview.currency

    # ------------------------------------------------------------------
    # Section 1: KPIs
    # ------------------------------------------------------------------
    writer.writerow(["section", "metric", "current", "previous", "delta", "currency"])
    kpis = overview.kpis

    writer.writerow(
        [
            "kpis",
            "revenue",
            kpis.revenue.current,
            kpis.revenue.previous,
            kpis.revenue.delta,
            kpis.revenue.currency,
        ]
    )
    writer.writerow(
        [
            "kpis",
            "deals_closed",
            kpis.deals_closed.current,
            kpis.deals_closed.previous,
            kpis.deals_closed.delta,
            "",
        ]
    )
    writer.writerow(
        [
            "kpis",
            "new_leads",
            kpis.new_leads.current,
            kpis.new_leads.previous,
            kpis.new_leads.delta,
            "",
        ]
    )
    writer.writerow(
        [
            "kpis",
            "conversion_rate_pct",
            kpis.conversion_rate.current,
            kpis.conversion_rate.previous,
            kpis.conversion_rate.delta,
            "",
        ]
    )

    # Blank separator row.
    writer.writerow([])

    # ------------------------------------------------------------------
    # Section 2: Leads by source
    # ------------------------------------------------------------------
    writer.writerow(["section", "source", "count", "", "", ""])
    for item in overview.leadsBySource:
        writer.writerow(["leads_by_source", item.source, item.count, "", "", ""])

    # Blank separator row.
    writer.writerow([])

    # ------------------------------------------------------------------
    # Section 3: Deals by stage
    # ------------------------------------------------------------------
    writer.writerow(["section", "stage_id", "label", "count", "", "currency"])
    for item in overview.dealsByStage:
        writer.writerow(
            [
                "deals_by_stage",
                str(item.stage_id),
                item.label,
                item.count,
                "",
                currency,
            ]
        )

    return buf.getvalue().encode("utf-8")
