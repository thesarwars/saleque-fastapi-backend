from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDelete, Timestamped, UUIDPrimaryKey


class Task(Base, UUIDPrimaryKey, Timestamped, SoftDelete):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "parent_kind IS NULL OR parent_kind IN ('lead', 'account', 'deal')",
            name="ck_tasks_parent_kind",
        ),
        # EPIC-19 / STORY-073 — mirrors migration 029_epic19_task_recurrence.
        CheckConstraint(
            "recurrence_spawn_on IN ('completed_at', 'due_at')",
            name="ck_tasks_recurrence_spawn_on",
        ),
        Index("ix_tasks_ws_deleted", "workspace_id", "deleted_at"),
        Index("ix_tasks_ws_assignee_due", "workspace_id", "assignee_user_id", "due_at"),
        Index("ix_tasks_ws_stage", "workspace_id", "stage_id"),
        Index("ix_tasks_ws_parent", "workspace_id", "parent_kind", "parent_id"),
        # Partial UNIQUE — idempotency target for the T4 spawn worker (a
        # replayed spawn for the same (parent, occurrence_idx) is a no-op).
        Index(
            "uq_tasks_recurrence_parent_occurrence",
            "workspace_id",
            "recurrence_parent_id",
            "occurrence_idx",
            unique=True,
            postgresql_where=text("recurrence_parent_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
    )
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Polymorphic parent — no FK (record may be a lead/account/deal). Validated in service.
    parent_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[str] = mapped_column(
        Text, nullable=False, default="Medium", server_default="Medium"
    )
    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("pipelines.id", ondelete="RESTRICT"),
        nullable=False,
    )
    stage_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("pipeline_stages.id", ondelete="RESTRICT"),
        nullable=False,
    )
    due_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    estimate_seconds: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    spent_seconds: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    completed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # EPIC-19 / STORY-073: RRULE for recurring tasks. Stores only the RRULE
    # clause (no DTSTART line) — see app/modules/task/recurrence.py for the
    # anchor/dtstart semantics.
    recurring_rule: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Self-referential FK to the series root task. NULL on the root; set to
    # the root's id on every spawned instance. ON DELETE SET NULL mirrors
    # the other optional FKs on this table (assignee_user_id).
    recurrence_parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="SET NULL"),
        nullable=True,
    )
    # 0 on the root, 1..N on spawned instances. System-managed by the T4
    # spawn worker — never settable via the API.
    occurrence_idx: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Off switch: set to False to stop future spawns for this series.
    recurrence_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # 'completed_at' (default) or 'due_at' — which timestamp the spawn
    # worker anchors the next occurrence to. CHECK-constrained in
    # __table_args__ (ck_tasks_recurrence_spawn_on).
    recurrence_spawn_on: Mapped[str] = mapped_column(
        Text, nullable=False, default="completed_at", server_default="completed_at"
    )


class TaskTimeEntry(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "task_time_entries"
    __table_args__ = (
        Index("ix_task_time_entries_task_started", "task_id", "started_at"),
        # Partial UNIQUE: DB-enforces at-most-one running timer per user
        # (a running entry has ended_at IS NULL). Belt-and-suspenders alongside
        # the service-level SELECT ... FOR UPDATE serialization.
        Index(
            "ix_task_time_entries_running",
            "user_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    started_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    ended_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    seconds: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
