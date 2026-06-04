"""UUID v7 helpers (time-ordered, RFC 9562)."""

from __future__ import annotations

import uuid


def generate_uuid7() -> uuid.UUID:
    """Return a new UUID7 suitable for primary keys."""
    return uuid.uuid7()
