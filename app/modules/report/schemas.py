"""Pydantic schemas for the Report CRUD API — EPIC-21, STORY-074.

Placeholder: report CRUD DTOs (ReportCreateIn, ReportUpdateIn, ReportOut,
ReportListOut) will be defined here in subsequent tasks.

Binding constraint
------------------
AggregationSpec and its enums/result DTOs do NOT belong here; they live in
app/core/schemas.py so they can be shared across modules without creating
a dependency on app.modules.report.

No database access — pure Pydantic models.
"""

from __future__ import annotations
