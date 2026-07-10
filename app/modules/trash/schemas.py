"""Pydantic schemas for the Trash API (EPIC-16, STORY-061).

No database access — pure Pydantic models.

The trash module owns NO database table.  It orchestrates other modules'
services (lead, account, deal, task, activity) to produce a unified view
of soft-deleted records across all entity kinds.

Pagination convention: offset-based, matching the actual T6 service
signatures which return (rows, total) with limit/offset parameters.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Literal union of all supported trash entity kinds
# ---------------------------------------------------------------------------

TrashKind = Literal["lead", "account", "deal", "task", "activity"]


# ---------------------------------------------------------------------------
# Core item schema
# ---------------------------------------------------------------------------


class TrashItem(BaseModel):
    """A single soft-deleted record surfaced by the trash listing.

    ``kind`` identifies the owning module (lead / account / deal / task /
    activity).  ``label`` is a human-readable display name for the record
    (e.g. the lead's full_name or the deal's name).
    """

    kind: TrashKind
    id: uuid.UUID
    label: str
    deleted_at: datetime.datetime
    workspace_id: uuid.UUID


# ---------------------------------------------------------------------------
# Paged list response  (offset-based — matches T6 service return signature)
# ---------------------------------------------------------------------------


class TrashListOut(BaseModel):
    """Paged list of soft-deleted records.

    Offset-based pagination matches the T6 service layer which returns
    ``(rows, total)`` with ``limit`` / ``offset`` parameters.  Clients
    advance through pages by incrementing ``offset`` by ``limit``.
    """

    items: list[TrashItem]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------------
# Restore / hard-delete response models
# ---------------------------------------------------------------------------


class RestoreOut(BaseModel):
    """Response for POST /trash/{kind}/{id}/restore.

    ``restored`` is True when the record was successfully undeleted.
    """

    restored: bool


class HardDeleteOut(BaseModel):
    """Response for DELETE /trash/{kind}/{id} (admin-only, audit-logged).

    ``deleted`` is True when the record was permanently removed from the
    database.
    """

    deleted: bool


class EmptyTrashOut(BaseModel):
    """Response for DELETE /trash (bulk empty, admin-only).

    ``deleted`` is the number of records permanently removed.
    """

    deleted: int
