"""Report API endpoints — EPIC-21, STORY-074 T7.

Routes
------
GET    /api/internal/reports                  list saved reports  (read:report:workspace)
POST   /api/internal/reports                  create a report     (create:report:own)
GET    /api/internal/reports/{report_id}      get a single report (read:report:workspace)
PATCH  /api/internal/reports/{report_id}      update a report     (manage:report:workspace)
DELETE /api/internal/reports/{report_id}      soft-delete report  (manage:report:workspace)
POST   /api/internal/reports/{report_id}/run  execute a report    (read:report:workspace)
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import Response
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_access_claims, get_current_user, get_db, get_redis_dep
from app.core.exceptions import AppError
from app.core.permissions import has_permission, require
from app.core.security import AccessClaims
from app.modules.auth.models import User
from app.modules.report.schemas import (
    ReportCreate,
    ReportDefinition,
    ReportListOut,
    ReportOut,
    ReportRunOut,
    ReportUpdate,
)
from app.modules.report.service import ReportService, render_report_csv

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get(
    "",
    response_model=ReportListOut,
    dependencies=[require("read:report:workspace")],
)
async def list_reports(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ReportListOut:
    svc = ReportService(session)
    reports, total = await svc.list_reports(
        workspace_id=uuid.UUID(claims.workspace_id),
        limit=limit,
        offset=offset,
    )
    return ReportListOut(
        items=[ReportOut.model_validate(r) for r in reports],
        total=total,
    )


@router.post(
    "",
    response_model=ReportOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require("create:report:own")],
)
async def create_report(
    payload: ReportCreate,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ReportOut:
    # Permission Model (dev-docs specs/schemas/reports.md): create:report:own
    # reports always start as visibility="private"; publishing directly to
    # visibility="workspace" is a manage:report:workspace action. Enforce here
    # per the service layer's documented contract (ReportService.create_report).
    if payload.visibility == "workspace" and not has_permission(
        claims.roles, "manage:report:workspace"
    ):
        raise AppError(
            "E_PERM_DENIED",
            "Creating a workspace-visible report requires the "
            "manage:report:workspace permission. Save it as private instead.",
            status_code=403,
        )
    svc = ReportService(session)
    report = await svc.create_report(
        organization_id=uuid.UUID(claims.org_id),
        workspace_id=uuid.UUID(claims.workspace_id),
        owner_user_id=user.id,
        name=payload.name,
        definition=payload.definition,
        visibility=payload.visibility,
        owner_name=user.full_name,
    )
    await session.commit()
    return ReportOut.model_validate(report)


@router.get(
    "/{report_id}",
    response_model=ReportOut,
    dependencies=[require("read:report:workspace")],
)
async def get_report(
    report_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ReportOut:
    svc = ReportService(session)
    report = await svc.get_report(report_id, workspace_id=uuid.UUID(claims.workspace_id))
    return ReportOut.model_validate(report)


@router.patch(
    "/{report_id}",
    response_model=ReportOut,
    dependencies=[require("manage:report:workspace")],
)
async def update_report(
    report_id: uuid.UUID,
    payload: ReportUpdate,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ReportOut:
    svc = ReportService(session)
    # Serialize to JSON-safe types so that ReportDefinition sub-objects
    # become plain dicts suitable for the JSONB column.
    fields = {
        k: v
        for k, v in payload.model_dump(exclude_unset=True, mode="json").items()
        if v is not None
    }
    report = await svc.update_report(
        report_id,
        workspace_id=uuid.UUID(claims.workspace_id),
        **fields,
    )
    await session.commit()
    return ReportOut.model_validate(report)


@router.delete(
    "/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require("manage:report:workspace")],
)
async def delete_report(
    report_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    svc = ReportService(session)
    await svc.delete_report(report_id, workspace_id=uuid.UUID(claims.workspace_id))
    await session.commit()


@router.post(
    "/{report_id}/run",
    response_model=ReportRunOut,
    dependencies=[require("read:report:workspace")],
)
async def run_report(
    report_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[AccessClaims, Depends(get_access_claims)],
    session: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis_dep)],
    format: str = Query(default="json", pattern=r"^(json|csv)$"),
) -> ReportRunOut | Response:
    """Execute a saved report and return resolved, cached results.

    Query parameter ``format`` (default ``json``):
    - ``json`` — returns ``ReportRunOut`` as application/json.
    - ``csv``  — returns UTF-8 CSV bytes as text/csv with Content-Disposition.

    The result is cached in Redis for 300 seconds (per the service layer's
    5-minute TTL).  Repeated identical requests within the TTL window are
    served from cache without re-running the aggregation query.
    """
    svc = ReportService(session)
    # Load the saved report to obtain its stored definition.
    report = await svc.get_report(report_id, workspace_id=uuid.UUID(claims.workspace_id))
    definition = ReportDefinition.model_validate(report.definition)
    result = await svc.run(
        definition,
        uuid.UUID(claims.workspace_id),
        redis=redis,
        report_id=report_id,
    )
    if format == "csv":
        csv_bytes = render_report_csv(result)
        return Response(
            content=csv_bytes,
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="report-{report_id}.csv"',
                "Content-Length": str(len(csv_bytes)),
            },
        )
    return result
