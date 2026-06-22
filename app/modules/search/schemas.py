"""Pydantic schemas for the Global Search API (EPIC-13 STORY-053 T5)."""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Valid record kinds — used for query-param validation.
# ---------------------------------------------------------------------------

VALID_KINDS: frozenset[str] = frozenset(
    {"lead", "account", "deal", "task", "activity"}
)


# ---------------------------------------------------------------------------
# Per-result item
# ---------------------------------------------------------------------------


class SearchResultItem(BaseModel):
    """A single ranked search result."""

    id: uuid.UUID
    record_id: uuid.UUID
    record_kind: str
    title: str
    subtitle: str | None = None
    body: str | None = None
    owner_id: uuid.UUID | None = None
    updated_at: datetime.datetime
    score: float | None = None


# ---------------------------------------------------------------------------
# Top-level response: 5 plural buckets
# ---------------------------------------------------------------------------


class SearchResultsOut(BaseModel):
    """Search response grouped by record kind."""

    leads: list[SearchResultItem] = []
    accounts: list[SearchResultItem] = []
    deals: list[SearchResultItem] = []
    tasks: list[SearchResultItem] = []
    activities: list[SearchResultItem] = []
