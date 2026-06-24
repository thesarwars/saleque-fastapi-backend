"""Pydantic schemas for the Audit Log API (EPIC-16, STORY-062).

Real column → spec field name mapping
--------------------------------------
  user_id        → actor_user_id
  action         → event_kind
  resource_type  → target_kind
  resource_id    → target_id
  metadata_json  → payload
  ip_address     → actor_ip

Pagination convention: cursor-based, ordered by created_at DESC, matching the
pattern used throughout this codebase (ActivityListOut, NotificationPageOut, etc.).
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict


# ---------------------------------------------------------------------------
# Single audit log entry
# ---------------------------------------------------------------------------


class AuditLogEntry(BaseModel):
    """Public representation of a single audit log row.

    Field names use the spec names which differ from the real DB column names:
      - actor_user_id  ← user_id
      - event_kind     ← action
      - target_kind    ← resource_type
      - target_id      ← resource_id
      - payload        ← metadata_json
      - actor_ip       ← ip_address

    NOTE: Always construct instances via ``from_orm_row``; do NOT call
    ``model_validate(row)`` directly — the column-name remapping lives
    exclusively in that classmethod and ``from_attributes`` is intentionally
    not set.
    """

    model_config = ConfigDict()

    id: uuid.UUID
    organization_id: Optional[uuid.UUID]
    actor_user_id: Optional[uuid.UUID]
    event_kind: str
    target_kind: Optional[str]
    target_id: Optional[str]
    payload: Optional[dict[str, Any]]
    actor_ip: Optional[str]
    created_at: datetime.datetime

    @classmethod
    def from_orm_row(cls, row: Any) -> "AuditLogEntry":
        """Construct from an AuditLog ORM row, mapping real column names to spec names."""
        return cls(
            id=row.id,
            organization_id=row.organization_id,
            actor_user_id=row.user_id,
            event_kind=row.action,
            target_kind=row.resource_type,
            target_id=row.resource_id,
            payload=row.metadata_json,
            actor_ip=row.ip_address,
            created_at=row.created_at,
        )


# ---------------------------------------------------------------------------
# Paged list response
# ---------------------------------------------------------------------------


class AuditLogListOut(BaseModel):
    """Cursor-paginated list of audit log entries.

    ``next_cursor`` is None when there are no more pages.
    ``total`` is the total count of matching rows (before pagination).
    """

    items: list[AuditLogEntry]
    next_cursor: Optional[str] = None
    total: int
