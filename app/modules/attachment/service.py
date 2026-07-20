from __future__ import annotations

import datetime
import uuid
from typing import BinaryIO

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.modules.attachment.models import Attachment, AttachmentLink
from app.modules.attachment.repository import AttachmentLinkRepository, AttachmentRepository
from app.modules.attachment.schemas import (
    VALID_PARENT_KINDS,
    AttachIn,
    AttachListOut,
    AttachmentLinkOut,
    AttachmentOut,
    AttachOut,
    StorageUsageOut,
)
from app.modules.attachment.storage import StorageService, get_storage, get_storage_for


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _download_url(attachment_id: uuid.UUID) -> str:
    return f"/api/internal/attachments/{attachment_id}/download"


def _to_out(att: Attachment, storage: StorageService) -> AttachmentOut:
    out = AttachmentOut.model_validate(att)
    # Prefer a direct (presigned) object URL from the storage backend; fall back
    # to the API download route when the backend has no public URL (local FS).
    out.url = storage.public_url(att.storage_key) or _download_url(att.id)
    return out


class AttachmentService:
    def __init__(
        self,
        session: AsyncSession,
        storage: StorageService | None = None,
    ) -> None:
        self._session = session
        self._repo = AttachmentRepository(session)
        self._link_repo = AttachmentLinkRepository(session)
        self._storage = storage or get_storage()
        self._settings = get_settings()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _validate_mime(self, mime_type: str) -> None:
        allowed = self._settings.attachment_allowed_mime
        if mime_type not in allowed:
            raise AppError(
                "E_INVALID_MIME",
                f"MIME type {mime_type!r} is not in the allowed list",
                status_code=415,
            )

    async def _resolve_quota_bytes(self, organization_id: uuid.UUID) -> int:
        """Resolve the org's billing-plan storage limit (EPIC-15).

        Lazy import — the ONLY path this module uses to touch organizations.
        """
        from app.modules.organization.service import OrganizationService

        org = await OrganizationService(self._session).get_organization(organization_id)
        plan_id = org.plan_id if org is not None else None
        return self._settings.storage_quota_bytes_for_plan(plan_id)

    async def _check_quota(
        self, workspace_id: uuid.UUID, size_bytes: int, organization_id: uuid.UUID
    ) -> None:
        """Reject the upload if it would push the workspace over its quota."""
        limit = await self._resolve_quota_bytes(organization_id)
        used = await self._repo.sum_size_bytes(workspace_id=workspace_id)
        if used + size_bytes > limit:
            raise AppError(
                "E_STORAGE_QUOTA_EXCEEDED",
                "This upload would exceed the workspace storage limit of "
                f"{limit} bytes ({used} bytes already used).",
                status_code=413,
            )

    def _validate_size(self, size_bytes: int) -> None:
        max_bytes = self._settings.attachment_max_bytes
        if size_bytes > max_bytes:
            raise AppError(
                "E_FILE_TOO_LARGE",
                f"File exceeds the maximum allowed size of {max_bytes} bytes",
                status_code=413,
            )

    async def _get_or_404(
        self,
        attachment_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        caller_user_id: uuid.UUID | None = None,
    ) -> Attachment:
        # caller_user_id is set only by get_bytes() (the download route) —
        # EPIC-28 privacy fix, keeps attach/delete/detach behavior unchanged.
        if caller_user_id is not None:
            att = await self._repo.get_for_download(
                attachment_id, workspace_id=workspace_id, caller_user_id=caller_user_id
            )
        else:
            att = await self._repo.get(attachment_id, workspace_id=workspace_id)
        if att is None:
            raise AppError("E_NOT_FOUND", "Attachment not found", status_code=404)
        return att

    async def _assert_mail_message_visible(
        self, message_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> None:
        """Confirm *message_id* is a ``mail_messages`` row the caller may attach to.

        No cross-module ORM import here (ADR-0001 modular monolith — mailbox
        already imports this module, so the reverse would be a cycle). This
        is a plain single-table lookup by table name; it never joins or
        imports ``app.modules.mailbox.models``. Visibility comes entirely
        from that table's own owner-scoped RLS policy (migration
        039_mailbox: ``owner_user_id = current_setting('app.user_id')``),
        which the request's session already carries — a foreign owner's
        message is simply invisible here, same as an unknown id.
        """
        result = await self._session.execute(
            text("SELECT 1 FROM mail_messages WHERE id = :id AND workspace_id = :ws"),
            {"id": message_id, "ws": workspace_id},
        )
        if result.first() is None:
            raise AppError("E_NOT_FOUND", "Mail message not found", status_code=404)

    def _storage_for(self, att: Attachment) -> StorageService:
        """Resolve the storage driver that actually holds *att*'s bytes.

        Files are served from the backend they were stored under (``att.
        storage_backend``), which may differ from the process-configured default
        after the deployment switches backends. The injected ``self._storage`` is
        reused when the backends match so test fakes still apply.
        """
        backend = (att.storage_backend or "").lower()
        if backend and backend != self._settings.storage_backend.lower():
            return get_storage_for(backend)
        return self._storage

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------

    async def upload(
        self,
        *,
        fileobj: BinaryIO | bytes,
        filename: str,
        mime_type: str,
        size_bytes: int,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        uploaded_by: uuid.UUID | None,
    ) -> AttachmentOut:
        self._validate_mime(mime_type)
        self._validate_size(size_bytes)
        await self._check_quota(workspace_id, size_bytes, organization_id)

        storage_key = self._storage.save(
            workspace_id=str(workspace_id),
            key_hint=filename,
            fileobj=fileobj,
            content_type=mime_type,
        )

        att = await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            uploaded_by=uploaded_by,
            name=filename,
            mime_type=mime_type,
            size_bytes=size_bytes,
            storage_key=storage_key,
            storage_backend=self._settings.storage_backend,
            source="user_upload",
        )
        return _to_out(att, self._storage_for(att))

    # ------------------------------------------------------------------
    # Import uploads (csvio service delegation)
    # ------------------------------------------------------------------

    async def store_import_upload(
        self,
        *,
        content: bytes,
        filename: str,
        key_hint: str,
        mime_type: str,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        uploaded_by: uuid.UUID | None,
    ) -> Attachment:
        """Persist a CSV-import upload and register it as a workspace file.

        Called by the csvio module (service delegation — csvio never touches
        this module's repo/models).  The row starts temporary so abandoned
        previews are reclaimed by the orphan purge; finalize_import_upload()
        flips it permanent when the import actually runs.  ``key_hint`` (not
        ``filename``) drives the storage key so csvio can embed its
        upload-token marker.  All checks run BEFORE the bytes are stored so a
        rejected upload leaves nothing behind.
        """
        self._validate_mime(mime_type)
        self._validate_size(len(content))
        await self._check_quota(workspace_id, len(content), organization_id)

        storage_key = self._storage.save(
            workspace_id=str(workspace_id),
            key_hint=key_hint,
            fileobj=content,
            content_type=mime_type,
        )
        return await self._repo.create(
            organization_id=organization_id,
            workspace_id=workspace_id,
            uploaded_by=uploaded_by,
            name=filename,
            mime_type=mime_type,
            size_bytes=len(content),
            storage_key=storage_key,
            storage_backend=self._settings.storage_backend,
            source="csv_import",
        )

    async def finalize_import_upload(
        self,
        *,
        workspace_id: uuid.UUID,
        storage_key: str,
        name: str | None = None,
    ) -> None:
        """Make a stored import upload permanent (visible in the workspace
        file library) and optionally rename it to the user's display name.

        A missing row is tolerated: uploads that predate the file-library
        registration have no attachment row, and the import job must not
        fail because of that.
        """
        att = await self._repo.get_by_storage_key(
            storage_key, workspace_id=workspace_id
        )
        if att is None:
            return
        if name:
            att.name = name
        await self._repo.mark_permanent(att, attached_at=_utcnow())

    async def discard_import_upload(
        self,
        *,
        workspace_id: uuid.UUID,
        storage_key: str,
        caller_user_id: uuid.UUID | None = None,
    ) -> bool:
        """Remove an abandoned import upload (wizard closed before running).

        Only temporary rows are discarded — once finalize_import_upload()
        made the file a permanent library entry it can only be removed via
        the normal attachment delete flow.  Storage bytes are deleted
        eagerly: soft-deleted temporaries are invisible to the orphan purge,
        so leaving them behind would leak storage.  Missing rows are
        tolerated (pre-registration uploads / double discard).
        """
        att = await self._repo.get_by_storage_key(
            storage_key, workspace_id=workspace_id
        )
        if att is None or not att.is_temporary:
            return False
        if caller_user_id is not None and att.uploaded_by != caller_user_id:
            raise AppError(
                "E_PERM_DENIED",
                "You can only discard uploads you created.",
                status_code=403,
            )
        try:
            self._storage_for(att).delete(att.storage_key)
        except Exception:  # noqa: BLE001 — object may already be gone
            pass
        await self._repo.soft_delete(att)
        return True

    # ------------------------------------------------------------------
    # Storage usage
    # ------------------------------------------------------------------

    async def storage_usage(
        self, *, workspace_id: uuid.UUID, organization_id: uuid.UUID
    ) -> StorageUsageOut:
        """Return current bytes used vs the org's billing-plan quota."""
        used = await self._repo.sum_size_bytes(workspace_id=workspace_id)
        return StorageUsageOut(
            used_bytes=used,
            limit_bytes=await self._resolve_quota_bytes(organization_id),
        )

    # ------------------------------------------------------------------
    # Attach
    # ------------------------------------------------------------------

    async def attach(
        self,
        payload: AttachIn,
        *,
        workspace_id: uuid.UUID,
    ) -> AttachOut:
        if payload.parent_kind not in VALID_PARENT_KINDS:
            raise AppError(
                "E_INVALID_PARENT_KIND",
                f"parent_kind must be one of: {sorted(VALID_PARENT_KINDS)}",
                status_code=422,
            )

        # SEAM: full existence-check of parent_id is deferred for the record
        # kinds (lead/account/deal/task/activity) — we enforce parent_kind
        # validity and workspace isolation only. mail_message is the one
        # exception (STORY-080 acceptance criteria): its RLS is owner-keyed,
        # not workspace-keyed, so a foreign owner's message must be rejected
        # explicitly rather than silently linked.
        if payload.parent_kind == "mail_message":
            await self._assert_mail_message_visible(payload.parent_id, workspace_id)

        links: list[AttachmentLinkOut] = []
        now = _utcnow()
        for att_id in payload.attachment_ids:
            att = await self._get_or_404(att_id, workspace_id)

            link = await self._link_repo.upsert(
                attachment_id=att.id,
                parent_kind=payload.parent_kind,
                parent_id=payload.parent_id,
                usage=payload.usage,
                workspace_id=workspace_id,
            )

            if att.is_temporary:
                att = await self._repo.mark_permanent(att, attached_at=now)

            att_out = _to_out(att, self._storage_for(att))
            link_out = AttachmentLinkOut.model_validate(link)
            link_out.attachment = att_out
            links.append(link_out)

        return AttachOut(links=links)

    # ------------------------------------------------------------------
    # List
    # ------------------------------------------------------------------

    async def list(
        self,
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        parent_kind: str | None = None,
        parent_id: uuid.UUID | None = None,
        usage: str | None = None,
        mime_type: str | None = None,
        uploaded_by: uuid.UUID | None = None,
        is_temporary: bool | None = None,
        cursor: str | None = None,
        offset: int | None = None,
        limit: int = 20,
    ) -> AttachListOut:
        filters = dict(
            workspace_id=workspace_id,
            caller_user_id=caller_user_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            usage=usage,
            mime_type=mime_type,
            uploaded_by=uploaded_by,
            is_temporary=is_temporary,
        )
        rows, next_cursor = await self._repo.list(
            cursor=cursor, offset=offset, limit=limit, **filters
        )
        total = await self._repo.count(**filters)
        items = [_to_out(r, self._storage_for(r)) for r in rows]
        return AttachListOut(items=items, next_cursor=next_cursor, total=total)

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    async def get_bytes(
        self,
        attachment_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID,
    ) -> tuple[Attachment, bytes]:
        att = await self._get_or_404(attachment_id, workspace_id, caller_user_id=caller_user_id)
        data = self._storage_for(att).open(att.storage_key)
        return att, data

    # ------------------------------------------------------------------
    # Delete (soft)
    # ------------------------------------------------------------------

    async def delete(
        self,
        attachment_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        caller_user_id: uuid.UUID | None = None,
        is_manager: bool = False,
    ) -> None:
        att = await self._get_or_404(attachment_id, workspace_id)

        if not is_manager and caller_user_id is not None:
            if att.uploaded_by != caller_user_id:
                raise AppError(
                    "E_PERM_DENIED",
                    "You can only delete attachments you uploaded.",
                    status_code=403,
                )

        await self._repo.soft_delete(att)

    # ------------------------------------------------------------------
    # Detach link
    # ------------------------------------------------------------------

    async def detach(
        self,
        link_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
    ) -> None:
        link = await self._link_repo.get(link_id, workspace_id=workspace_id)
        if link is None:
            raise AppError("E_NOT_FOUND", "Attachment link not found", status_code=404)
        await self._link_repo.delete(link)

    async def detach_from_parent(
        self,
        attachment_id: uuid.UUID,
        *,
        parent_kind: str,
        parent_id: uuid.UUID,
        workspace_id: uuid.UUID,
        usage: str | None = None,
    ) -> None:
        """Remove the link between *attachment_id* and one parent record.

        Unlike :meth:`delete`, this leaves the universal workspace attachment in
        place — it only detaches the file from this single record. Idempotent: a
        no-op (still 204) when no matching link exists.
        """
        if parent_kind not in VALID_PARENT_KINDS:
            raise AppError(
                "E_INVALID_PARENT_KIND",
                f"parent_kind must be one of: {sorted(VALID_PARENT_KINDS)}",
                status_code=422,
            )
        # 404 if the attachment isn't visible in this workspace at all.
        await self._get_or_404(attachment_id, workspace_id)
        await self._link_repo.delete_by_parent(
            attachment_id=attachment_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            workspace_id=workspace_id,
            usage=usage,
        )

    # ------------------------------------------------------------------
    # Orphan purge (called by Celery beat task)
    # ------------------------------------------------------------------

    async def purge_orphans(self, *, ttl_hours: int | None = None) -> int:
        """Hard-delete stale temporary attachments and their stored files.

        Returns the number of records deleted.
        """
        if ttl_hours is None:
            ttl_hours = self._settings.attachment_orphan_ttl_hours

        cutoff = _utcnow() - datetime.timedelta(hours=ttl_hours)
        rows = await self._repo.list_stale_temporaries(older_than=cutoff)

        deleted = 0
        for att in rows:
            try:
                self._storage_for(att).delete(att.storage_key)
            except Exception:
                # Log but don't abort — storage object may already be gone.
                pass
            await self._repo.soft_delete(att)
            deleted += 1

        return deleted
