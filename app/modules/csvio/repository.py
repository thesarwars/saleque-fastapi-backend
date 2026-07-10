"""Repository for the csvio module — EPIC-18.

All workspace isolation comes from the session-level RLS GUC
(app.workspace_id) set by get_db / apply_session_rls.  The get()
method adds an explicit workspace_id filter as a defence-in-depth
safety check, matching the pattern used in notification/attachment
repositories.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.csvio.models import CsvJob


class CsvJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    async def create(
        self,
        *,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        created_by: uuid.UUID,
        kind: str,
        record_type: str,
        name: str | None = None,
        upload_token: str | None = None,
        import_config: dict | None = None,
    ) -> CsvJob:
        """Insert a new csv_jobs row in 'pending' state and return it."""
        job = CsvJob(
            organization_id=organization_id,
            workspace_id=workspace_id,
            created_by=created_by,
            kind=kind,
            record_type=record_type,
            name=name,
            upload_token=upload_token,
            import_config=import_config,
        )
        self._session.add(job)
        await self._session.flush()
        return job

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get(
        self, job_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> CsvJob | None:
        """Fetch a job by (id, workspace_id); return None if not found.

        The explicit workspace_id filter is defence-in-depth — RLS already
        scopes the session, but matching the natural-key lookup pattern used
        across other repositories guards against future session misconfigurations.
        """
        result = await self._session.execute(
            select(CsvJob).where(
                CsvJob.id == job_id,
                CsvJob.workspace_id == workspace_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_jobs(
        self,
        workspace_id: uuid.UUID,
        *,
        kind: str | None = None,
        record_type: str | None = None,
        limit: int = 20,
    ) -> list[CsvJob]:
        """Most-recent-first jobs for the workspace, optionally filtered.

        The explicit workspace_id filter is the same defence-in-depth as
        get(); ix_csv_jobs_workspace_kind covers the common (workspace,
        kind) filter.
        """
        stmt = select(CsvJob).where(CsvJob.workspace_id == workspace_id)
        if kind is not None:
            stmt = stmt.where(CsvJob.kind == kind)
        if record_type is not None:
            stmt = stmt.where(CsvJob.record_type == record_type)
        stmt = stmt.order_by(CsvJob.created_at.desc()).limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Status transitions
    # ------------------------------------------------------------------

    async def requeue(self, job_id: uuid.UUID, workspace_id: uuid.UUID) -> CsvJob | None:
        """Put a failed job back to 'pending' and clear its error.

        Counters are left alone on purpose: ``processed`` is what the worker
        resumes from, so a retry skips the rows an earlier attempt committed
        instead of importing them twice.
        """
        stmt = (
            update(CsvJob)
            .where(CsvJob.id == job_id, CsvJob.workspace_id == workspace_id)
            .values(status="pending", error_message=None)
            .returning(CsvJob)
        )
        result = await self._session.execute(stmt)
        return result.scalars().first()

    async def update_status(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        status: str,
    ) -> CsvJob | None:
        """Update the status column for the given job; return the row or None."""
        stmt = (
            update(CsvJob)
            .where(CsvJob.id == job_id, CsvJob.workspace_id == workspace_id)
            .values(status=status)
            .returning(CsvJob)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Count / progress updates
    # ------------------------------------------------------------------

    async def set_counts(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        total: int | None = None,
        processed: int | None = None,
        created: int | None = None,
        updated: int | None = None,
        skipped: int | None = None,
        error: int | None = None,
    ) -> CsvJob | None:
        """Set one or more count columns on the job row; return the row or None."""
        values: dict = {}
        if total is not None:
            values["total"] = total
        if processed is not None:
            values["processed"] = processed
        if created is not None:
            values["created"] = created
        if updated is not None:
            values["updated"] = updated
        if skipped is not None:
            values["skipped"] = skipped
        if error is not None:
            values["error"] = error
        if not values:
            return await self.get(job_id, workspace_id)

        stmt = (
            update(CsvJob)
            .where(CsvJob.id == job_id, CsvJob.workspace_id == workspace_id)
            .values(**values)
            .returning(CsvJob)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Result / error fields
    # ------------------------------------------------------------------

    async def set_result_key(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        storage_key: str,
    ) -> CsvJob | None:
        """Persist the result_storage_key for a completed job."""
        stmt = (
            update(CsvJob)
            .where(CsvJob.id == job_id, CsvJob.workspace_id == workspace_id)
            .values(result_storage_key=storage_key)
            .returning(CsvJob)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def set_error(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        error_message: str,
    ) -> CsvJob | None:
        """Set the error_message column on a failed job."""
        stmt = (
            update(CsvJob)
            .where(CsvJob.id == job_id, CsvJob.workspace_id == workspace_id)
            .values(error_message=error_message)
            .returning(CsvJob)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()
