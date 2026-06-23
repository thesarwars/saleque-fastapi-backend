from __future__ import annotations

import datetime
import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.modules.pipeline.models import Pipeline, PipelineStage


class PipelineRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(
        self, *, workspace_id: uuid.UUID, kind: str | None = None
    ) -> list[Pipeline]:
        stmt = (
            select(Pipeline)
            .options(selectinload(Pipeline.stages))
            .where(Pipeline.workspace_id == workspace_id, Pipeline.deleted_at.is_(None))
        )
        if kind:
            stmt = stmt.where(Pipeline.kind == kind)
        result = await self._session.execute(stmt)
        return list(result.scalars().unique().all())

    async def get(
        self, pipeline_id: uuid.UUID, *, workspace_id: uuid.UUID
    ) -> Pipeline | None:
        result = await self._session.execute(
            select(Pipeline)
            .options(selectinload(Pipeline.stages))
            .where(
                Pipeline.id == pipeline_id,
                Pipeline.workspace_id == workspace_id,
                Pipeline.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        kind: str,
        name: str,
        is_default: bool = False,
    ) -> Pipeline:
        pipeline = Pipeline(
            organization_id=organization_id,
            workspace_id=workspace_id,
            kind=kind,
            name=name,
            is_default=is_default,
        )
        self._session.add(pipeline)
        await self._session.flush()
        return pipeline

    async def update(self, pipeline: Pipeline, **fields) -> Pipeline:
        for k, v in fields.items():
            setattr(pipeline, k, v)
        await self._session.flush()
        return pipeline

    async def soft_delete(self, pipeline: Pipeline) -> None:
        pipeline.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    async def get_stage(
        self, stage_id: uuid.UUID, *, pipeline_id: uuid.UUID
    ) -> PipelineStage | None:
        result = await self._session.execute(
            select(PipelineStage).where(
                PipelineStage.id == stage_id,
                PipelineStage.pipeline_id == pipeline_id,
                PipelineStage.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def create_stage(
        self,
        *,
        pipeline_id: uuid.UUID,
        workspace_id: uuid.UUID,
        name: str,
        color: str | None = None,
        position: int = 0,
        is_default: bool = False,
        is_terminal: bool = False,
        win: bool = False,
    ) -> PipelineStage:
        stage = PipelineStage(
            pipeline_id=pipeline_id,
            workspace_id=workspace_id,
            name=name,
            color=color,
            position=position,
            is_default=is_default,
            is_terminal=is_terminal,
            win=win,
        )
        self._session.add(stage)
        await self._session.flush()
        return stage

    async def update_stage(self, stage: PipelineStage, **fields) -> PipelineStage:
        for k, v in fields.items():
            setattr(stage, k, v)
        await self._session.flush()
        return stage

    async def soft_delete_stage(self, stage: PipelineStage) -> None:
        stage.deleted_at = datetime.datetime.now(datetime.UTC)
        await self._session.flush()

    async def win_stage_ids(self, workspace_id: uuid.UUID) -> set[uuid.UUID]:
        """Return the set of pipeline_stage ids where win=true for a workspace.

        Queries across all pipelines in the workspace (regardless of kind) and
        excludes soft-deleted stages.
        """
        result = await self._session.execute(
            select(PipelineStage.id).where(
                PipelineStage.workspace_id == workspace_id,
                PipelineStage.win.is_(True),
                PipelineStage.deleted_at.is_(None),
            )
        )
        return set(result.scalars().all())

    async def reorder_stages(
        self,
        pipeline_id: uuid.UUID,
        workspace_id: uuid.UUID,
        items: list[tuple[uuid.UUID, int]],
    ) -> None:
        """Reorder a pipeline's stages in one transaction.

        Serializes concurrent reorders by taking a row lock on the pipeline's
        stages (`SELECT ... FOR UPDATE`) before applying the new positions via a
        single bulk `UPDATE ... FROM (VALUES ...)`. Both statements are
        workspace-scoped (RLS defense-in-depth) so a caller cannot touch another
        tenant's rows even if a stage id is spoofed.
        """
        if not items:
            return
        # Lock this pipeline's live stages to serialize concurrent reorders.
        await self._session.execute(
            text(
                "SELECT id FROM pipeline_stages"
                " WHERE pipeline_id = :p AND workspace_id = :ws"
                " AND deleted_at IS NULL"
                " ORDER BY id"
                " FOR UPDATE"
            ),
            {"p": str(pipeline_id), "ws": str(workspace_id)},
        )
        values_sql = ", ".join(
            f"(:id{i}::uuid, :pos{i}::int)" for i in range(len(items))
        )
        params: dict[str, object] = {
            "p": str(pipeline_id),
            "ws": str(workspace_id),
        }
        for i, (stage_id, position) in enumerate(items):
            params[f"id{i}"] = str(stage_id)
            params[f"pos{i}"] = position
        await self._session.execute(
            text(
                "UPDATE pipeline_stages AS s SET position = v.position"
                f" FROM (VALUES {values_sql}) AS v(id, position)"
                " WHERE s.id = v.id AND s.pipeline_id = :p"
                " AND s.workspace_id = :ws"
            ),
            params,
        )
        await self._session.flush()
