"""ReportRepository — EPIC-21, STORY-074.

Handles CRUD for the ``reports`` table only.  No SQL against foreign-module
tables is permitted here; cross-module data access must go through the
corresponding module's service layer.

All primary keys use UUIDv7 (uuid.uuid7()) for monotonic ordering.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession


class ReportRepository:
    """Data-access layer for the reports table.

    Stub: query methods will be added in subsequent tasks once the Report
    SQLAlchemy model and Alembic migration are in place.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
