import datetime
import uuid

from sqlalchemy import DateTime, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.uuid import generate_uuid7


class UUIDPrimaryKey:
    """Primary key defaulting to UUID v7 (app-side; DB default via migration)."""

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=generate_uuid7,
    )


class Timestamped:
    """Adds created_at and updated_at columns."""

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SoftDelete:
    """Adds deleted_at and purged_at for soft-delete support.

    Lifecycle:
      active  : deleted_at IS NULL
      in-trash: deleted_at IS NOT NULL, purged_at IS NULL
      purged  : deleted_at IS NOT NULL, purged_at IS NOT NULL  (invisible, but in DB)
    """

    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    purged_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )


class Tenanted:
    """Adds organization_id and workspace_id for multi-tenant scoping."""

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
