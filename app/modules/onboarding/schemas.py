"""Pydantic schemas for onboarding endpoints (EPIC-16 STORY-059)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class OnboardingCompleteIn(BaseModel):
    """Body for POST /api/internal/onboarding/complete."""

    sells_description: str | None = Field(
        default=None,
        max_length=2000,
        description="What the user sells (onboarding 'what do you sell' step).",
    )


class OnboardingCompleteOut(BaseModel):
    onboarding_status: str
    skipped_steps: list[str] = []
    sells_description: str | None = None


class OnboardingStateOut(BaseModel):
    """Response for GET /api/internal/onboarding/state."""

    status: str
    skipped_steps: list[str] = []
    sells_description: str | None = None
