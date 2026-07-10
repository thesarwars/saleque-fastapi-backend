"""Service layer for the csvio module — EPIC-18.

Pure service over CsvJobRepository — no cross-module imports.
All SQL access goes through the repository; this layer owns business
logic and translates domain calls into repo operations.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.csvio.models import CsvJob
from app.modules.csvio.repository import CsvJobRepository


class CsvJobService:
    """Business logic for csv_jobs lifecycle management.

    Method signatures (consumed by T2/T4/T5/T6/T7):

    create_job(organization_id, workspace_id, created_by, kind, record_type) -> CsvJob
    get_job(job_id, workspace_id) -> CsvJob          raises AppError(404) if not found
    mark_running(job_id, workspace_id) -> CsvJob
    mark_completed(job_id, workspace_id, *, total, processed, created, updated,
                   skipped, error) -> CsvJob
    mark_failed(job_id, workspace_id, error_message) -> CsvJob
    set_result_key(job_id, workspace_id, storage_key) -> CsvJob
    set_counts(job_id, workspace_id, **counts) -> CsvJob
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = CsvJobRepository(session)

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    async def create_job(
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
        """Create a new csv_jobs row in 'pending' state.

        Parameters
        ----------
        organization_id:
            The org that owns this job.
        workspace_id:
            The workspace that owns this job (RLS scope).
        created_by:
            The requesting user's id.
        kind:
            'import' or 'export'.
        record_type:
            'lead', 'account', or 'deal'.
        name:
            Optional display name for the job (e.g. the uploaded file's
            name); stored as-is, NULL when omitted.
        upload_token / import_config:
            Imports only — everything needed to run this job again. Without
            them a failed import cannot be retried, because the task's
            arguments live only in the Celery message.

        Returns
        -------
        CsvJob
            The newly created, flushed ORM row.
        """
        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            created_by=created_by,
            kind=kind,
            record_type=record_type,
            name=name,
            upload_token=upload_token,
            import_config=import_config,
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get_job(
        self, job_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> CsvJob:
        """Fetch a job by id, scoped to workspace_id.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)
            When no job with this id exists in the given workspace.
        """
        job = await self._repo.get(job_id, workspace_id)
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job

    async def list_jobs(
        self,
        workspace_id: uuid.UUID,
        *,
        kind: str | None = None,
        record_type: str | None = None,
        limit: int = 20,
    ) -> list[CsvJob]:
        """List the workspace's jobs, newest first, optionally filtered by
        kind ('import' | 'export') and record_type ('lead' | 'account' |
        'deal')."""
        return await self._repo.list_jobs(
            workspace_id,
            kind=kind,
            record_type=record_type,
            limit=limit,
        )

    # ------------------------------------------------------------------
    # Status transitions
    # ------------------------------------------------------------------

    async def mark_running(
        self, job_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> CsvJob:
        """Transition a job to 'running' status.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)
            When the job does not exist in the given workspace.
        """
        job = await self._repo.update_status(job_id, workspace_id, status="running")
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job

    async def mark_completed(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        total: int = 0,
        processed: int = 0,
        created: int = 0,
        updated: int = 0,
        skipped: int = 0,
        error: int = 0,
    ) -> CsvJob:
        """Transition a job to 'completed' and set all count columns.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)
            When the job does not exist in the given workspace.
        """
        job = await self._repo.set_counts(
            job_id,
            workspace_id,
            total=total,
            processed=processed,
            created=created,
            updated=updated,
            skipped=skipped,
            error=error,
        )
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)

        job = await self._repo.update_status(job_id, workspace_id, status="completed")
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job

    async def load_retryable_import(
        self, job_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> CsvJob:
        """Fetch a job that may be run again, or explain why it may not.

        Reads only. Refuses anything it could not faithfully replay, rather
        than importing something the user did not ask for:

        * only an import, and only one that failed — a completed job would
          duplicate rows, a running one is already working;
        * only a job that recorded its upload token and mapping. Imports from
          before migration 036 have neither.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)     the job is not in this workspace
        AppError(E_CONFLICT, 409)      the job is not a failed import
        AppError(E_VALIDATION, 422)    the job predates retry support
        """
        job = await self.get_job(job_id, workspace_id)

        if job.kind != "import":
            raise AppError("E_CONFLICT", "Only an import can be retried", status_code=409)
        if job.status != "failed":
            raise AppError(
                "E_CONFLICT",
                f"Only a failed import can be retried; this one is {job.status}",
                status_code=409,
            )
        if not job.upload_token or not job.import_config:
            raise AppError(
                "E_VALIDATION",
                "This import predates retry support — please upload the file again",
                status_code=422,
            )
        return job

    async def requeue_import(self, job_id: uuid.UUID, workspace_id: uuid.UUID) -> CsvJob:
        """Put a validated job back to 'pending'; the caller enqueues after commit."""
        job = await self._repo.requeue(job_id, workspace_id)
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job

    async def mark_failed(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        error_message: str,
    ) -> CsvJob:
        """Transition a job to 'failed' and set the error_message.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)
            When the job does not exist in the given workspace.
        """
        job = await self._repo.set_error(job_id, workspace_id, error_message)
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)

        job = await self._repo.update_status(job_id, workspace_id, status="failed")
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job

    # ------------------------------------------------------------------
    # Result key
    # ------------------------------------------------------------------

    async def set_result_key(
        self,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        storage_key: str,
    ) -> CsvJob:
        """Persist the result_storage_key for a completed export/import job.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)
            When the job does not exist in the given workspace.
        """
        job = await self._repo.set_result_key(job_id, workspace_id, storage_key)
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job

    # ------------------------------------------------------------------
    # Progress counts (called by workers to report progress)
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
    ) -> CsvJob:
        """Update one or more count columns on the job row.

        Only provided kwargs are updated; omitted kwargs are left unchanged.

        Raises
        ------
        AppError(E_NOT_FOUND, 404)
            When the job does not exist in the given workspace.
        """
        job = await self._repo.set_counts(
            job_id,
            workspace_id,
            total=total,
            processed=processed,
            created=created,
            updated=updated,
            skipped=skipped,
            error=error,
        )
        if job is None:
            raise AppError("E_NOT_FOUND", "CSV job not found", status_code=404)
        return job
