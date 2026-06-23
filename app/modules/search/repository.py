"""Repository layer for the search_index table (EPIC-13 Global Search).

All public functions are async and accept an ``AsyncSession`` as their first
argument, matching the project convention established in the notification and
other modules.

Ranking formula (D3 — balanced FTS + recency):
    score = 0.5 * (ts_rank_cd(tsv, q) / (1 + ts_rank_cd(tsv, q)))
          + 0.5 * exp(-extract(epoch from (now() - updated_at)) / 604800.0)

    - The first term normalises ts_rank_cd into [0, 1) via σ(x) = x/(1+x).
    - The second term decays with a half-life of 7 days (604800 s = 7 days).
    - Equal weighting (50/50) matches the STORY-053 acceptance criteria.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.search.models import SearchIndex

# ---------------------------------------------------------------------------
# Columns that the indexer writes explicitly (tsv is excluded — it is a
# GENERATED ALWAYS AS STORED column; PostgreSQL raises an error if you try
# to SET it).
# ---------------------------------------------------------------------------
_PROJECTED_COLS = [
    "workspace_id",
    "record_kind",
    "record_id",
    "title",
    "subtitle",
    "body",
    "owner_id",
    "tags",
    "updated_at",
]

_SCORE_LABEL = "score"


async def upsert(session: AsyncSession, row: dict) -> None:
    """Insert or update a single search_index row.

    ``row`` must contain at minimum: ``id``, ``workspace_id``, ``record_kind``,
    ``record_id``, ``title``, and ``updated_at``.  The ``tsv`` key must NOT be
    present — it is a generated column and PostgreSQL will reject any attempt to
    write it.

    On conflict on ``id`` (which equals ``record_id`` by design) all projected
    columns except ``id`` are overwritten.
    """
    row_clean = {k: v for k, v in row.items() if k != "tsv"}
    set_ = {k: v for k, v in row_clean.items() if k != "id"}

    stmt = (
        pg_insert(SearchIndex)
        .values(**row_clean)
        .on_conflict_do_update(
            index_elements=["id"],
            set_=set_,
        )
    )
    await session.execute(stmt)


async def delete_record(session: AsyncSession, record_id: uuid.UUID) -> None:
    """Remove the search_index row whose id matches ``record_id``."""
    await session.execute(
        delete(SearchIndex).where(SearchIndex.id == record_id)
    )


async def search(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    query: str,
    kind: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Full-text search over ``search_index`` scoped to a single workspace.

    Filtering order (workspace_id first — matches the index hint in the schema
    doc and yields the best query plan):
        1. workspace_id = :workspace_id
        2. optionally record_kind = :kind
        3. tsv @@ websearch_to_tsquery('english', :q)

    Results are ranked by the D3 formula (FTS score 50% + recency 50%) and
    capped at ``limit`` rows.  Returns a list of plain dicts with all
    SearchIndex columns plus ``score`` (float).

    Implementation note: the ranking expression references the tsquery twice
    (once in the numerator, once in the denominator).  To avoid ambiguous
    parameter binding between asyncpg and SQLAlchemy, the full query is
    expressed as a raw text() statement with named bindparams.  The kind
    filter is appended conditionally; the SQL fragment is safe because kind
    is validated by the caller as one of the allowed enum values.
    """
    kind_clause = "AND record_kind = :kind" if kind is not None else ""

    raw_sql = text(
        f"""
        SELECT
            id,
            workspace_id,
            record_kind,
            record_id,
            title,
            subtitle,
            body,
            owner_id,
            tags,
            updated_at,
            (
                0.5 * (
                    ts_rank_cd(tsv, websearch_to_tsquery('english', :q))
                    / (1.0 + ts_rank_cd(tsv, websearch_to_tsquery('english', :q)))
                )
                + 0.5 * exp(
                    -extract(epoch from (now() - updated_at)) / 604800.0
                )
            ) AS score
        FROM search_index
        WHERE workspace_id = :workspace_id
          {kind_clause}
          AND tsv @@ websearch_to_tsquery('english', :q)
        ORDER BY score DESC
        LIMIT :limit
        """
    )

    params: dict = {
        "workspace_id": str(workspace_id),
        "q": query,
        "limit": limit,
    }
    if kind is not None:
        params["kind"] = kind

    result = await session.execute(raw_sql, params)
    rows = result.fetchall()

    out: list[dict] = []
    for row in rows:
        out.append(
            {
                "id": row.id,
                "workspace_id": row.workspace_id,
                "record_kind": row.record_kind,
                "record_id": row.record_id,
                "title": row.title,
                "subtitle": row.subtitle,
                "body": row.body,
                "owner_id": row.owner_id,
                "tags": row.tags,
                "updated_at": row.updated_at,
                "score": float(row.score),
            }
        )
    return out


async def rebuild_kind(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    kind: str,
    rows: list[dict],
) -> None:
    """Bulk upsert all rows for a given (workspace_id, record_kind).

    Intended for the daily reconcile/rebuild job.  Each row in ``rows`` must
    conform to the same contract as ``upsert()`` — i.e. ``tsv`` must be absent.
    Rows are upserted individually so the generated ``tsv`` column is recomputed
    by PostgreSQL for each.
    """
    for row in rows:
        row_with_ws = dict(row)
        row_with_ws.setdefault("workspace_id", workspace_id)
        row_with_ws.setdefault("record_kind", kind)
        await upsert(session, row_with_ws)
