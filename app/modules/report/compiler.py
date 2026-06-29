"""DSL-to-spec compiler for the Report module — EPIC-21, STORY-074.

Stub: the compiler transforms a saved report's DSL definition (stored in the
reports table as JSONB) into an AggregationSpec (app/core/schemas.py) that
can be executed by the query engine.

No database access — pure computation on in-memory structures.
AggregationSpec and related enums will be imported from app/core/schemas.py
once that task is complete.
"""

from __future__ import annotations
