from __future__ import annotations

import datetime
import uuid
from typing import Optional

from sqlalchemy import select, update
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
        pipeline.deleted_at = datetime.datetime.now(datetime.timezone.utc)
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
        stage.deleted_at = datetime.datetime.now(datetime.timezone.utc)
        await self._session.flush()

    async def reorder_stages(
        self, pipeline_id: uuid.UUID, items: list[tuple[uuid.UUID, int]]
    ) -> None:
        for stage_id, position in items:
            await self._session.execute(
                update(PipelineStage)
                .where(PipelineStage.id == stage_id, PipelineStage.pipeline_id == pipeline_id)
                .values(position=position)
            )
        await self._session.flush()
