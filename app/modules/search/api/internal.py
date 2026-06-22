"""Internal API for the Global Search module (EPIC-13 STORY-053 T5).

Endpoint:
  GET /search?q=<query>&kind=<record_kind>&limit=<n>

- Permission gated: ``read:search:workspace``
- workspace_id resolved from the authenticated user's JWT claims.
- Results are grouped into 5 plural buckets: leads / accounts / deals /
  tasks / activities.
- Empty ``q`` returns all empty buckets (resilient — no 422).
- ``kind`` narrows to one bucket; others are empty arrays.
- ``limit`` defaults to 50, clamped to max 50 per kind.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_db
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.search import repository
from app.modules.search.schemas import (
    VALID_KINDS,
    SearchResultItem,
    SearchResultsOut,
)

router = APIRouter(prefix="/search", tags=["search"])

_MAX_LIMIT = 50


def _to_item(row: dict) -> SearchResultItem:
    return SearchResultItem(
        id=row["id"],
        record_id=row["record_id"],
        record_kind=row["record_kind"],
        title=row["title"],
        subtitle=row["subtitle"],
        body=row["body"],
        owner_id=row["owner_id"],
        updated_at=row["updated_at"],
        score=row["score"],
    )


@router.get(
    "",
    response_model=SearchResultsOut,
    dependencies=[require("read:search:workspace")],
)
async def search(
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    q: str = Query(default=""),
    kind: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=50),
) -> SearchResultsOut:
    """Search across all record kinds in the caller's workspace.

    Design choices documented here:
    - Empty ``q``: returns empty buckets rather than 422. The frontend
      should treat an empty search bar as a no-op, but the API stays
      resilient to accidental empty-string requests.
    - ``kind`` validation: if an unrecognised kind string is passed, the
      query will simply match nothing (the DB returns 0 rows). We could
      422; we tolerate it for forward compatibility.
    - ``limit`` is clamped to [1, 50] by FastAPI via the Query constraint.
    """
    # Resolve workspace from JWT claims.
    workspace_id: uuid.UUID = uuid.UUID(claims.workspace_id)

    # Short-circuit on empty query.
    if not q or not q.strip():
        return SearchResultsOut()

    # Validate kind — reject unknown values early with 422 is NOT required by
    # the spec; we simply ignore unrecognised kinds (0 results returned).
    resolved_kind: str | None = kind if kind in VALID_KINDS else None

    effective_limit = min(limit, _MAX_LIMIT)

    # When no kind filter is active, query each kind independently so every
    # bucket can return up to `effective_limit` rows (EPIC-13 spec: ≤ 50 per
    # kind).  A single LIMIT over all kinds would starve minority buckets when
    # one kind dominates (e.g. 60 matching leads consume all 50 slots).
    buckets: dict[str, list[SearchResultItem]] = {
        "lead": [],
        "account": [],
        "deal": [],
        "task": [],
        "activity": [],
    }

    if resolved_kind is None:
        for k in VALID_KINDS:
            kind_rows = await repository.search(
                session,
                workspace_id=workspace_id,
                query=q,
                kind=k,
                limit=effective_limit,
            )
            for row in kind_rows:
                buckets[k].append(_to_item(row))
    else:
        rows = await repository.search(
            session,
            workspace_id=workspace_id,
            query=q,
            kind=resolved_kind,
            limit=effective_limit,
        )
        for row in rows:
            rk = row["record_kind"]
            if rk in buckets:
                buckets[rk].append(_to_item(row))

    return SearchResultsOut(
        leads=buckets["lead"],
        accounts=buckets["account"],
        deals=buckets["deal"],
        tasks=buckets["task"],
        activities=buckets["activity"],
    )
