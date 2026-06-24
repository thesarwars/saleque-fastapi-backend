"""Get Started checklist orchestration service — EPIC-16, STORY-060.

Pure orchestration: no SQL, no ORM models imported, no direct DB access.
Each milestone is computed on demand by calling the owning module's service
with the same AsyncSession so that session-level RLS applies uniformly.

Decision (STORY-060): compute-on-demand — NO denormalized
``workspace_onboarding_state`` table and NO event subscriber. The five
milestones are derived from existing record state at read time:

1. ``create_lead``      — at least one lead exists in the workspace.
2. ``advance_deal``     — at least one deal has moved past the first stage of
                          its pipeline.
3. ``invite_teammate``  — at least one invite has been sent for the org.
4. ``connect_inbox``    — at least one inbound email has been received.
5. ``connect_calendar`` — Post-MVP; soft-completed at MVP (always complete).

Boundary rules (enforced by importlinter contracts in pyproject.toml):
- No SQL or ORM access within this class.
- No imports of any other module's ``models.py`` or ``repository.py``.
- Each module service is constructed with the same session so that RLS
  policies apply consistently.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.activity.service import ActivityService
from app.modules.deal.service import DealService
from app.modules.get_started.schemas import GetStartedMilestone, GetStartedStateOut
from app.modules.invite.service import InviteService
from app.modules.lead.service import LeadService
from app.modules.pipeline.service import PipelineService


class GetStartedService:
    """Compute the Get Started checklist state for a workspace on demand."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _first_stage_ids(self, workspace_id: uuid.UUID) -> frozenset[uuid.UUID]:
        """Return the set of first-stage ids across the workspace's pipelines.

        The "first stage" of a pipeline is the non-deleted stage with the
        lowest ``position``. A deal still sitting in any of these stages has
        not yet advanced; the deal service excludes them to detect advancement.
        """
        pipeline_svc = PipelineService(self._session)
        pipelines = await pipeline_svc.list(workspace_id=workspace_id)

        first_ids: set[uuid.UUID] = set()
        for pipeline in pipelines:
            live_stages = [s for s in pipeline.stages if s.deleted_at is None]
            if not live_stages:
                continue
            first = min(live_stages, key=lambda s: s.position)
            first_ids.add(first.id)
        return frozenset(first_ids)

    async def state(
        self,
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> GetStartedStateOut:
        """Assemble the five-milestone checklist for the workspace."""
        lead_svc = LeadService(self._session)
        deal_svc = DealService(self._session)
        invite_svc = InviteService(self._session)
        activity_svc = ActivityService(self._session)

        # 1. First lead created.
        lead_count = await lead_svc.count_all(workspace_id=workspace_id)
        created_lead = lead_count > 0

        # 2. First deal advanced past the first stage of its pipeline.
        first_stage_ids = await self._first_stage_ids(workspace_id)
        advanced_count = await deal_svc.count_deals_not_in_stage_ids(first_stage_ids)
        advanced_deal = advanced_count > 0

        # 3. Teammate invited.
        invite_count = await invite_svc.count_sent(organization_id=organization_id)
        invited_teammate = invite_count > 0

        # 4. Inbox connected (at least one inbound email received).
        inbound_count = await activity_svc.count_inbound_emails(workspace_id=workspace_id)
        connected_inbox = inbound_count > 0

        milestones = [
            GetStartedMilestone(
                key="create_lead",
                title="Create your first lead",
                description="Add a lead to start tracking potential customers.",
                completed=created_lead,
            ),
            GetStartedMilestone(
                key="advance_deal",
                title="Advance your first deal",
                description="Move a deal forward in your pipeline.",
                completed=advanced_deal,
            ),
            GetStartedMilestone(
                key="invite_teammate",
                title="Invite a teammate",
                description="Bring a colleague into your workspace.",
                completed=invited_teammate,
            ),
            GetStartedMilestone(
                key="connect_inbox",
                title="Connect your inbox",
                description="Forward an email to start logging conversations automatically.",
                completed=connected_inbox,
            ),
            GetStartedMilestone(
                key="connect_calendar",
                title="Connect your calendar",
                description="Calendar sync is coming soon.",
                completed=True,
                soft=True,
            ),
        ]

        completed_count = sum(1 for m in milestones if m.completed)
        total = len(milestones)
        percent = round(completed_count / total * 100) if total else 0

        return GetStartedStateOut(
            milestones=milestones,
            completed_count=completed_count,
            total=total,
            percent=percent,
        )
