"""Report orchestration service — EPIC-21, STORY-074.

Pure orchestration: no SQL, no ORM models imported, no direct DB access.
All data is gathered by delegating to ReportRepository (for the reports
table only) and, where needed, injected module services.  SQL against
foreign-module tables is strictly forbidden inside this module.

Binding constraint
------------------
AggregationSpec and its enums/result DTOs are defined in app/core/schemas.py
(added in a later task).  This module must not import from any foreign
module's .models or .repository.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.report.repository import ReportRepository


class ReportService:
    """Orchestrate report CRUD and, later, execution/preview.

    Rules (enforced by convention, guarded by tests):
    - No SQL or ORM access within this class.
    - No imports of any other module's ``models.py`` or ``repository.py``.
    - Business logic that requires data from foreign modules must call
      the relevant module's service, not its repository.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = ReportRepository(session)
