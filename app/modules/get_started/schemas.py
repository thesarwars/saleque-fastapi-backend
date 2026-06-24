"""Pydantic schemas for the Get Started checklist (EPIC-16 STORY-060)."""

from __future__ import annotations

from pydantic import BaseModel


class GetStartedMilestone(BaseModel):
    """A single activation milestone in the Get Started checklist."""

    key: str
    title: str
    description: str
    completed: bool
    # Post-MVP milestones (e.g. calendar) are auto-marked complete at MVP so the
    # checklist can reach 100%; the frontend renders these with a softer style.
    soft: bool = False


class GetStartedStateOut(BaseModel):
    """Response for GET /api/internal/get-started/state.

    Computed on demand from existing record state — there is no denormalized
    table and no event subscriber (see STORY-060 decision: compute-on-demand).
    """

    milestones: list[GetStartedMilestone]
    completed_count: int
    total: int
    percent: int
