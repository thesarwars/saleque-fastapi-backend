"""Report API endpoints — EPIC-21, STORY-074.

Stub: endpoint implementations will be added in subsequent tasks.

Planned routes
--------------
GET    /api/internal/reports                  list saved reports (read:report:workspace)
POST   /api/internal/reports                  create a report  (create:report:own)
GET    /api/internal/reports/{report_id}      get a single report (read:report:workspace)
PATCH  /api/internal/reports/{report_id}      update a report (manage:report:workspace / own)
DELETE /api/internal/reports/{report_id}      soft-delete a report (manage:report:workspace / own)
POST   /api/internal/reports/{report_id}/run  execute a report (read:report:workspace)
"""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/reports", tags=["reports"])
