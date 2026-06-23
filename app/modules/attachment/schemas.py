from __future__ import annotations

import datetime
import uuid
from typing import Optional

from pydantic import BaseModel, Field

VALID_PARENT_KINDS: set[str] = {"lead", "account", "deal", "task", "activity"}
VALID_SOURCES: set[str] = {"user_upload", "email_ingest", "system"}
VALID_BACKENDS: set[str] = {"local", "s3"}


class AttachmentOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    uploaded_by: Optional[uuid.UUID] = None
    name: str
    mime_type: str
    size_bytes: int
    storage_backend: str
    source: str
    is_temporary: bool
    attached_at: Optional[datetime.datetime] = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    # Populated by the API layer — not a DB column
    url: Optional[str] = None


class AttachmentLinkOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    attachment_id: uuid.UUID
    parent_kind: str
    parent_id: uuid.UUID
    usage: str
    workspace_id: uuid.UUID
    created_at: datetime.datetime
    # Embedded attachment detail
    attachment: Optional[AttachmentOut] = None


class AttachListOut(BaseModel):
    items: list[AttachmentOut]
    next_cursor: Optional[str] = None
    total: int


class AttachIn(BaseModel):
    """Request body for POST /attachments/attach."""

    attachment_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=50)
    parent_kind: str
    parent_id: uuid.UUID
    usage: str = ""


class AttachOut(BaseModel):
    links: list[AttachmentLinkOut]


class StorageUsageOut(BaseModel):
    """Per-workspace storage usage against the quota."""

    used_bytes: int
    limit_bytes: int
