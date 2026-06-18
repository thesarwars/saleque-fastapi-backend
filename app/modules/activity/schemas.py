from __future__ import annotations

import datetime
import uuid
from typing import Any, Optional

from pydantic import BaseModel, Field

VALID_KINDS = {"note", "email", "call", "meeting", "task_completed", "status_change"}


class ActivityCreateIn(BaseModel):
    parent_kind: str = Field(..., pattern="^(lead|account|deal|task|unmatched)$")
    parent_id: Optional[uuid.UUID] = None
    kind: str
    direction: Optional[str] = Field(default=None, pattern="^(inbound|outbound)$")
    subject: Optional[str] = None
    body: Optional[str] = None
    payload: Optional[dict[str, Any]] = None
    occurred_at: Optional[datetime.datetime] = None


class ActivityUpdateIn(BaseModel):
    body: str = Field(..., min_length=1)


class ActivityActorOut(BaseModel):
    """Lightweight actor (user) info embedded in an activity for display."""

    model_config = {"from_attributes": True}

    id: uuid.UUID
    full_name: Optional[str] = None
    email: Optional[str] = None


class ActivityOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    actor_user_id: Optional[uuid.UUID] = None
    # Resolved actor record (None for inbound/system activities with no user).
    actor: Optional[ActivityActorOut] = None
    parent_kind: str
    parent_id: Optional[uuid.UUID] = None
    kind: str
    direction: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    payload: Optional[Any] = None
    occurred_at: datetime.datetime
    created_at: datetime.datetime
    updated_at: datetime.datetime


class ActivityListOut(BaseModel):
    items: list[ActivityOut]
    next_cursor: Optional[str] = None
    total: int


# ---------------------------------------------------------------------------
# Inbound email webhook contract (T14)
# CloudMailin/Postmark-style JSON body.
# ---------------------------------------------------------------------------


class InboundHeaders(BaseModel):
    """Envelope headers from the MTA provider.

    Fields are aliased so both camelCase/capitalized forms (provider-native)
    and snake_case forms work. populate_by_name=True means callers can use
    either the alias OR the Python field name.
    """

    model_config = {"populate_by_name": True}

    message_id: Optional[str] = Field(default=None, alias="Message-Id")
    in_reply_to: Optional[str] = Field(default=None, alias="In-Reply-To")
    references: Optional[str] = Field(default=None, alias="References")


class InboundAttachmentIn(BaseModel):
    """A single attachment from the inbound email provider."""

    filename: str
    content_type: str
    # Base64-encoded content string (for inline payloads) or a download URL.
    # Exactly one of these must be present; if both are given, content wins.
    content: Optional[str] = None  # base64-encoded bytes
    url: Optional[str] = None  # provider-hosted download URL (not yet consumed)
    size: Optional[int] = None  # bytes; used for size-check before decoding


class InboundEmailIn(BaseModel):
    """Typed contract for the inbound email webhook (T14).

    Designed for CloudMailin-style JSON payloads but flexible enough to
    accommodate Postmark and similar providers. The `from` JSON key is mapped
    to `from_` to avoid shadowing the Python built-in.
    """

    model_config = {"populate_by_name": True}

    # SPF / DKIM verdicts from the provider. Acceptable values:
    #   "pass", "neutral", None  → accepted.
    #   "fail", "softfail"       → rejected (T17).
    spf_result: Optional[str] = None
    dkim_result: Optional[str] = None

    from_: Optional[str] = Field(default=None, alias="from")
    to: Optional[str] = None
    subject: Optional[str] = None

    # Prefer text/plain; html is sanitized when text is absent (T16).
    text: Optional[str] = None
    html: Optional[str] = None

    # Structured headers sub-model (T14).
    headers: Optional[InboundHeaders] = None

    # Per-attachment metadata list (T18).
    attachments: list[InboundAttachmentIn] = Field(default_factory=list)
