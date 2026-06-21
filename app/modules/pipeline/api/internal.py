from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.permissions import require
from app.core.security import AccessClaims
from app.modules.audit_log.service import AuditLogService
from app.modules.auth.models import User
from app.modules.pipeline.schemas import (
    PipelineCreateIn,
    PipelineOut,
    PipelineStageOut,
    PipelineUpdateIn,
    StageCreateIn,
    StageReorderIn,
    StageUpdateIn,
)
from app.modules.pipeline.service import PipelineService

router = APIRouter(prefix="/pipelines", tags=["pipelines"])


async def _audit(
    session: AsyncSession,
    claims: AccessClaims,
    user: User,
    action: str,
    resource_type: str,
    resource_id: uuid.UUID | str,
    metadata: dict | None = None,
) -> None:
    await AuditLogService(session).record(
        action=action,
        organization_id=uuid.UUID(claims.org_id),
        user_id=user.id,
        resource_type=resource_type,
        resource_id=str(resource_id),
        metadata=metadata,
    )


@router.get(
    "",
    response_model=list[PipelineOut],
    dependencies=[require("read:workspace:org")],
)
async def list_pipelines(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    kind: Optional[str] = Query(default=None),
) -> list[PipelineOut]:
    svc = PipelineService(session)
    pipelines = await svc.list(workspace_id=uuid.UUID(claims.workspace_id), kind=kind)
    return [PipelineOut.model_validate(p) for p in pipelines]


@router.post(
    "",
    response_model=PipelineOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("manage:pipeline:workspace")],
)
async def create_pipeline(
    payload: PipelineCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PipelineOut:
    svc = PipelineService(session)
    p = await svc.create(
        payload,
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
    )
    await _audit(
        session, claims, user, "pipeline.created", "pipeline", p.id,
        {"name": p.name, "kind": p.kind},
    )
    await session.commit()
    p = await svc.get(p.id, workspace_id=uuid.UUID(claims.workspace_id))
    return PipelineOut.model_validate(p)


@router.patch(
    "/{pipeline_id}",
    response_model=PipelineOut,
    dependencies=[require("manage:pipeline:workspace")],
)
async def update_pipeline(
    pipeline_id: uuid.UUID,
    payload: PipelineUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PipelineOut:
    svc = PipelineService(session)
    p = await svc.update(pipeline_id, payload, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(
        session, claims, user, "pipeline.updated", "pipeline", pipeline_id,
        payload.model_dump(exclude_unset=True),
    )
    await session.commit()
    return PipelineOut.model_validate(p)


@router.delete(
    "/{pipeline_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:pipeline:workspace")],
)
async def delete_pipeline(
    pipeline_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = PipelineService(session)
    await svc.delete(pipeline_id, workspace_id=uuid.UUID(claims.workspace_id))
    await _audit(session, claims, user, "pipeline.deleted", "pipeline", pipeline_id)
    await session.commit()


@router.post(
    "/{pipeline_id}/stages",
    response_model=PipelineStageOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("manage:pipeline:workspace")],
)
async def create_stage(
    pipeline_id: uuid.UUID,
    payload: StageCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PipelineStageOut:
    svc = PipelineService(session)
    stage = await svc.create_stage(
        pipeline_id, payload, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await _audit(
        session, claims, user, "pipeline_stage.created", "pipeline_stage", stage.id,
        {"pipeline_id": str(pipeline_id), "name": stage.name},
    )
    await session.commit()
    return PipelineStageOut.model_validate(stage)


@router.patch(
    "/{pipeline_id}/stages/{stage_id}",
    response_model=PipelineStageOut,
    dependencies=[require("manage:pipeline:workspace")],
)
async def update_stage(
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    payload: StageUpdateIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PipelineStageOut:
    svc = PipelineService(session)
    stage = await svc.update_stage(
        pipeline_id, stage_id, payload, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await _audit(
        session, claims, user, "pipeline_stage.updated", "pipeline_stage", stage_id,
        payload.model_dump(exclude_unset=True),
    )
    await session.commit()
    return PipelineStageOut.model_validate(stage)


@router.delete(
    "/{pipeline_id}/stages/{stage_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:pipeline:workspace")],
)
async def delete_stage(
    pipeline_id: uuid.UUID,
    stage_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = PipelineService(session)
    await svc.delete_stage(
        pipeline_id, stage_id, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await _audit(
        session, claims, user, "pipeline_stage.deleted", "pipeline_stage", stage_id,
        {"pipeline_id": str(pipeline_id)},
    )
    await session.commit()


@router.post(
    "/{pipeline_id}/stages/reorder",
    response_model=PipelineOut,
    dependencies=[require("manage:pipeline:workspace")],
)
async def reorder_stages(
    pipeline_id: uuid.UUID,
    payload: StageReorderIn,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PipelineOut:
    svc = PipelineService(session)
    p = await svc.reorder_stages(
        pipeline_id, payload, workspace_id=uuid.UUID(claims.workspace_id)
    )
    await _audit(
        session, claims, user, "pipeline_stage.reordered", "pipeline", pipeline_id,
        {"order": [{"id": str(s.id), "position": s.position} for s in payload.stages]},
    )
    await session.commit()
    return PipelineOut.model_validate(p)
