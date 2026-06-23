from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.pipeline.models import Pipeline, PipelineStage
from app.modules.pipeline.repository import PipelineRepository
from app.modules.pipeline.schemas import (
    PipelineCreateIn,
    PipelineUpdateIn,
    StageCreateIn,
    StageReorderIn,
    StageUpdateIn,
)


class PipelineService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = PipelineRepository(session)
        self._session = session

    async def _count_records(
        self,
        *,
        kind: str,
        workspace_id: uuid.UUID,
        column: str,
        value: uuid.UUID,
    ) -> int:
        """Count live records (deals/tasks) referencing a pipeline or stage.

        `kind` selects the table (deal→deals, task→tasks); `column` is
        `pipeline_id` or `stage_id`. Used to block destructive deletes that
        would orphan records (the FK is RESTRICT, but deletes here are soft so
        the constraint never fires — we must check explicitly).
        """
        table = "deals" if kind == "deal" else "tasks"
        result = await self._session.execute(
            text(
                f"SELECT count(*) FROM {table}"
                f" WHERE {column} = :val AND workspace_id = :ws"
                f" AND deleted_at IS NULL"
            ),
            {"val": str(value), "ws": str(workspace_id)},
        )
        return int(result.scalar() or 0)

    async def list(
        self, *, workspace_id: uuid.UUID, kind: str | None = None
    ) -> list[Pipeline]:
        return await self._repo.list(workspace_id=workspace_id, kind=kind)

    async def get(self, pipeline_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Pipeline:
        p = await self._repo.get(pipeline_id, workspace_id=workspace_id)
        if p is None:
            raise AppError("E_NOT_FOUND", "Pipeline not found", status_code=404)
        return p

    async def create(
        self,
        payload: PipelineCreateIn,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Pipeline:
        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            kind=payload.kind,
            name=payload.name,
            is_default=payload.is_default,
        )

    async def update(
        self,
        pipeline_id: uuid.UUID,
        payload: PipelineUpdateIn,
        *,
        workspace_id: uuid.UUID,
    ) -> Pipeline:
        p = await self.get(pipeline_id, workspace_id=workspace_id)
        updates = payload.model_dump(exclude_unset=True)
        if updates:
            await self._repo.update(p, **updates)
        return p

    async def delete(self, pipeline_id: uuid.UUID, *, workspace_id: uuid.UUID) -> None:
        p = await self.get(pipeline_id, workspace_id=workspace_id)
        if p.is_default:
            raise AppError(
                "E_CONFLICT", "Cannot delete the default pipeline", status_code=409
            )
        refs = await self._count_records(
            kind=p.kind, workspace_id=workspace_id, column="pipeline_id", value=p.id
        )
        if refs:
            raise AppError(
                "E_CONFLICT",
                f"Cannot delete a pipeline that {refs} record(s) still use",
                status_code=409,
            )
        await self._repo.soft_delete(p)

    async def create_stage(
        self,
        pipeline_id: uuid.UUID,
        payload: StageCreateIn,
        *,
        workspace_id: uuid.UUID,
    ) -> PipelineStage:
        p = await self.get(pipeline_id, workspace_id=workspace_id)
        return await self._repo.create_stage(
            pipeline_id=p.id,
            workspace_id=workspace_id,
            name=payload.name,
            color=payload.color,
            position=payload.position,
            is_default=payload.is_default,
            is_terminal=payload.is_terminal,
            win=payload.win,
        )

    async def update_stage(
        self,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        payload: StageUpdateIn,
        *,
        workspace_id: uuid.UUID,
    ) -> PipelineStage:
        await self.get(pipeline_id, workspace_id=workspace_id)
        stage = await self._repo.get_stage(stage_id, pipeline_id=pipeline_id)
        if stage is None:
            raise AppError("E_NOT_FOUND", "Pipeline stage not found", status_code=404)
        updates = payload.model_dump(exclude_unset=True)
        if updates:
            await self._repo.update_stage(stage, **updates)
        return stage

    async def delete_stage(
        self,
        pipeline_id: uuid.UUID,
        stage_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
    ) -> None:
        p = await self.get(pipeline_id, workspace_id=workspace_id)
        stage = await self._repo.get_stage(stage_id, pipeline_id=pipeline_id)
        if stage is None:
            raise AppError("E_NOT_FOUND", "Pipeline stage not found", status_code=404)
        if stage.is_default or stage.is_terminal:
            raise AppError(
                "E_CONFLICT", "Cannot delete the default stage", status_code=409
            )
        refs = await self._count_records(
            kind=p.kind, workspace_id=workspace_id, column="stage_id", value=stage.id
        )
        if refs:
            raise AppError(
                "E_CONFLICT",
                f"Cannot delete a stage that {refs} record(s) still use",
                status_code=409,
            )
        await self._repo.soft_delete_stage(stage)

    async def reorder_stages(
        self,
        pipeline_id: uuid.UUID,
        payload: StageReorderIn,
        *,
        workspace_id: uuid.UUID,
    ) -> Pipeline:
        # Existence/authorization check (raises 404 if not in this workspace).
        await self.get(pipeline_id, workspace_id=workspace_id)
        items = [(item.id, item.position) for item in payload.stages]
        await self._repo.reorder_stages(pipeline_id, workspace_id, items)
        return await self._repo.get(pipeline_id, workspace_id=workspace_id)  # type: ignore[return-value]

    async def win_stage_ids(self, workspace_id: uuid.UUID) -> set[uuid.UUID]:
        """Return the set of pipeline_stage ids with win=true for the workspace.

        Covers all pipelines in the workspace (multiple pipelines may exist).
        Delegates to the repository so RLS is applied via the injected session.
        """
        return await self._repo.win_stage_ids(workspace_id)

    @staticmethod
    async def seed_defaults(
        session: AsyncSession,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> None:
        repo = PipelineRepository(session)

        deal_pipeline = await repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            kind="deal",
            name="Sales Pipeline",
            is_default=True,
        )
        for i, (name, is_terminal, win) in enumerate([
            ("Discovery", False, False),
            ("Qualification", False, False),
            ("Proposal", False, False),
            ("Negotiation", False, False),
            ("Closed Won", True, True),
            ("Closed Lost", True, False),
        ]):
            await repo.create_stage(
                pipeline_id=deal_pipeline.id,
                workspace_id=workspace_id,
                name=name,
                position=i,
                is_default=True,
                is_terminal=is_terminal,
                win=win,
            )

        task_pipeline = await repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            kind="task",
            name="Task Board",
            is_default=True,
        )
        for i, (name, is_terminal) in enumerate([
            ("To Do", False),
            ("In Progress", False),
            ("Testing", False),
            ("Done", True),
        ]):
            await repo.create_stage(
                pipeline_id=task_pipeline.id,
                workspace_id=workspace_id,
                name=name,
                position=i,
                is_default=True,
                is_terminal=is_terminal,
            )
