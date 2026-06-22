"""ORM model for the search_index table (EPIC-13 Global Search)."""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import DateTime, FetchedValue, Index, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import ARRAY, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import UUIDPrimaryKey


class SearchIndex(Base, UUIDPrimaryKey):
    """Denormalised FTS projection of every searchable record in a workspace.

    ``id`` equals the source ``record_id`` (see migration 017 design notes).
    The ``tsv`` column is a PostgreSQL GENERATED ALWAYS AS STORED column:
    the application layer NEVER writes to it.  It is mapped as a read-only
    column via ``FetchedValue()`` so SQLAlchemy fetches it after INSERT/UPDATE
    but never includes it in INSERT or UPDATE statements.
    """

    __tablename__ = "search_index"
    __table_args__ = (
        Index("ix_search_index_ws_kind", "workspace_id", "record_kind"),
        UniqueConstraint(
            "workspace_id",
            "record_kind",
            "record_id",
            name="uq_search_index_ws_kind_record",
        ),
    )

    # id (pk) is inherited from UUIDPrimaryKey and equals record_id.

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    record_kind: Mapped[str] = mapped_column(Text, nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    subtitle: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default="{}",
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # DB-managed generated column — NEVER written by the application.
    # FetchedValue() tells SQLAlchemy to treat this as server-generated:
    # it is excluded from INSERT/UPDATE but can be read after a flush/refresh.
    tsv: Mapped[object] = mapped_column(
        TSVECTOR,
        nullable=False,
        server_default=FetchedValue(),
        server_onupdate=FetchedValue(),
    )
