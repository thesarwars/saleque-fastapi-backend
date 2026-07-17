"""Unit tests for the Attachment module — service layer.

Session / repos / storage are mocked; no DB or filesystem required.
"""

from __future__ import annotations

import datetime
import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import AppError
from app.modules.attachment.schemas import AttachIn, AttachmentOut
from app.modules.attachment.service import AttachmentService


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.execute = AsyncMock()
    return session


def _ids(n: int = 1) -> list[uuid.UUID]:
    return [uuid.uuid7() for _ in range(n)]


def _make_attachment(*, ws_id, org_id=None, uploaded_by=None, **over) -> SimpleNamespace:
    now = datetime.datetime.now(datetime.timezone.utc)
    base = dict(
        id=uuid.uuid7(),
        organization_id=org_id or uuid.uuid7(),
        workspace_id=ws_id,
        uploaded_by=uploaded_by,
        name="test.pdf",
        mime_type="application/pdf",
        size_bytes=1024,
        storage_key=f"{ws_id}/{uuid.uuid7()}-test.pdf",
        storage_backend="local",
        source="user_upload",
        is_temporary=True,
        attached_at=None,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    base.update(over)
    return SimpleNamespace(**base)


class _MockStorage:
    """In-memory storage stub for unit tests."""

    def __init__(self):
        self._store: dict[str, bytes] = {}

    def save(self, workspace_id, key_hint, fileobj, content_type) -> str:
        key = f"{workspace_id}/{uuid.uuid7()}-{key_hint}"
        data = fileobj if isinstance(fileobj, bytes) else fileobj.read()
        self._store[key] = data
        return key

    def open(self, storage_key) -> bytes:
        if storage_key not in self._store:
            raise FileNotFoundError(storage_key)
        return self._store[storage_key]

    def delete(self, storage_key) -> None:
        self._store.pop(storage_key, None)

    def exists(self, storage_key) -> bool:
        return storage_key in self._store

    def public_url(self, storage_key) -> str | None:
        # Local-like stub — no direct public URL; service falls back to API route.
        return None


_ORG_SVC = "app.modules.organization.service.OrganizationService"


def _wire(svc: AttachmentService, ws_id=None) -> None:
    """Replace service internals with AsyncMock doubles."""
    svc._repo = AsyncMock()
    svc._link_repo = AsyncMock()
    svc._storage = _MockStorage()
    # Default: empty workspace so the quota check passes unless a test overrides it.
    svc._repo.sum_size_bytes = AsyncMock(return_value=0)
    # Default: free-tier limit (mirrors an org with no/unknown plan_id) so tests
    # that aren't focused on billing-plan tiering never need to touch
    # OrganizationService. Plan-tiering tests (TestPlanTieredQuota) restore the
    # real bound method (``del svc._resolve_quota_bytes``) and mock
    # OrganizationService directly instead.
    svc._resolve_quota_bytes = AsyncMock(return_value=svc._settings.workspace_storage_quota_bytes)


# ---------------------------------------------------------------------------
# Upload tests
# ---------------------------------------------------------------------------


class TestUpload:
    @pytest.mark.asyncio
    async def test_upload_creates_temporary_row(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, org_id=org_id, uploaded_by=user_id)
        svc._repo.create = AsyncMock(return_value=att)

        out = await svc.upload(
            fileobj=b"hello world",
            filename="test.pdf",
            mime_type="application/pdf",
            size_bytes=11,
            organization_id=org_id,
            workspace_id=ws_id,
            uploaded_by=user_id,
        )
        svc._repo.create.assert_awaited_once()
        assert out.is_temporary is True
        assert out.url is not None
        assert str(att.id) in out.url

    @pytest.mark.asyncio
    async def test_upload_rejects_disallowed_mime(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        with pytest.raises(AppError) as ei:
            await svc.upload(
                fileobj=b"data",
                filename="script.exe",
                mime_type="application/x-msdownload",
                size_bytes=4,
                organization_id=org_id,
                workspace_id=ws_id,
                uploaded_by=user_id,
            )
        assert ei.value.status_code == 415
        assert ei.value.code == "E_INVALID_MIME"

    @pytest.mark.asyncio
    async def test_upload_rejects_oversized_file(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        with pytest.raises(AppError) as ei:
            await svc.upload(
                fileobj=b"x" * 10,
                filename="big.pdf",
                mime_type="application/pdf",
                size_bytes=100 * 1024 * 1024,  # 100 MB >> 25 MB limit
                organization_id=org_id,
                workspace_id=ws_id,
                uploaded_by=user_id,
            )
        assert ei.value.status_code == 413
        assert ei.value.code == "E_FILE_TOO_LARGE"

    @pytest.mark.asyncio
    async def test_upload_sets_url_to_download_route(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, org_id=org_id, uploaded_by=user_id)
        svc._repo.create = AsyncMock(return_value=att)

        out = await svc.upload(
            fileobj=b"data",
            filename="doc.pdf",
            mime_type="application/pdf",
            size_bytes=4,
            organization_id=org_id,
            workspace_id=ws_id,
            uploaded_by=user_id,
        )
        assert out.url == f"/api/internal/attachments/{att.id}/download"


# ---------------------------------------------------------------------------
# Storage quota tests
# ---------------------------------------------------------------------------


class TestStorageQuota:
    @pytest.mark.asyncio
    async def test_upload_rejected_when_over_quota(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)
        limit = svc._settings.workspace_storage_quota_bytes
        # Workspace already at the limit; even a 1-byte upload should be rejected.
        svc._repo.sum_size_bytes = AsyncMock(return_value=limit)

        with pytest.raises(AppError) as ei:
            await svc.upload(
                fileobj=b"x",
                filename="more.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                organization_id=org_id,
                workspace_id=ws_id,
                uploaded_by=user_id,
            )
        assert ei.value.status_code == 413
        assert ei.value.code == "E_STORAGE_QUOTA_EXCEEDED"
        # Nothing should have been persisted.
        svc._repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_allowed_up_to_exact_quota(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)
        limit = svc._settings.workspace_storage_quota_bytes
        # Used + new == limit exactly → allowed (boundary is inclusive).
        svc._repo.sum_size_bytes = AsyncMock(return_value=limit - 100)
        att = _make_attachment(ws_id=ws_id, org_id=org_id, uploaded_by=user_id)
        svc._repo.create = AsyncMock(return_value=att)

        out = await svc.upload(
            fileobj=b"x" * 100,
            filename="fits.pdf",
            mime_type="application/pdf",
            size_bytes=100,
            organization_id=org_id,
            workspace_id=ws_id,
            uploaded_by=user_id,
        )
        svc._repo.create.assert_awaited_once()
        assert out.is_temporary is True

    @pytest.mark.asyncio
    async def test_storage_usage_returns_used_and_limit(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.sum_size_bytes = AsyncMock(return_value=42)

        out = await svc.storage_usage(workspace_id=ws_id, organization_id=org_id)
        assert out.used_bytes == 42
        assert out.limit_bytes == svc._settings.workspace_storage_quota_bytes
        svc._repo.sum_size_bytes.assert_awaited_once_with(workspace_id=ws_id)
        svc._resolve_quota_bytes.assert_awaited_once_with(org_id)


# ---------------------------------------------------------------------------
# Plan-tiered storage quota (EPIC-15) — _resolve_quota_bytes() maps the org's
# billing plan_id to a byte limit via OrganizationService (lazy cross-module
# import). These exercise the REAL _resolve_quota_bytes (the default mock
# installed by _wire() is removed) against a mocked OrganizationService, per
# the pattern in tests/unit/modules/subscription/test_service.py.
# ---------------------------------------------------------------------------


class TestPlanTieredQuota:
    @pytest.mark.asyncio
    async def test_resolve_quota_bytes_free_plan_uses_default(self, mock_session) -> None:
        (org_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        del svc._resolve_quota_bytes  # exercise the real resolver

        fake_org = SimpleNamespace(id=org_id, plan_id="free")
        with patch(_ORG_SVC) as MockOrgSvc:
            instance = AsyncMock()
            instance.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = instance

            limit = await svc._resolve_quota_bytes(org_id)

        assert limit == svc._settings.workspace_storage_quota_bytes
        instance.get_organization.assert_awaited_once_with(org_id)

    @pytest.mark.asyncio
    async def test_resolve_quota_bytes_unknown_plan_uses_default(self, mock_session) -> None:
        (org_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        del svc._resolve_quota_bytes

        fake_org = SimpleNamespace(id=org_id, plan_id="platinum")
        with patch(_ORG_SVC) as MockOrgSvc:
            instance = AsyncMock()
            instance.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = instance

            limit = await svc._resolve_quota_bytes(org_id)

        assert limit == svc._settings.workspace_storage_quota_bytes

    @pytest.mark.asyncio
    async def test_resolve_quota_bytes_missing_org_uses_default(self, mock_session) -> None:
        (org_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        del svc._resolve_quota_bytes

        with patch(_ORG_SVC) as MockOrgSvc:
            instance = AsyncMock()
            instance.get_organization = AsyncMock(return_value=None)
            MockOrgSvc.return_value = instance

            limit = await svc._resolve_quota_bytes(org_id)

        assert limit == svc._settings.workspace_storage_quota_bytes

    @pytest.mark.asyncio
    async def test_resolve_quota_bytes_silver_plan(self, mock_session) -> None:
        (org_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        del svc._resolve_quota_bytes

        fake_org = SimpleNamespace(id=org_id, plan_id="silver")
        with patch(_ORG_SVC) as MockOrgSvc:
            instance = AsyncMock()
            instance.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = instance

            limit = await svc._resolve_quota_bytes(org_id)

        assert limit == svc._settings.plan_storage_quota_silver_bytes
        assert limit == 5 * 1024**3

    @pytest.mark.asyncio
    async def test_resolve_quota_bytes_gold_plan(self, mock_session) -> None:
        (org_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        del svc._resolve_quota_bytes

        fake_org = SimpleNamespace(id=org_id, plan_id="gold")
        with patch(_ORG_SVC) as MockOrgSvc:
            instance = AsyncMock()
            instance.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = instance

            limit = await svc._resolve_quota_bytes(org_id)

        assert limit == svc._settings.plan_storage_quota_gold_bytes
        assert limit == 50 * 1024**3

    @pytest.mark.asyncio
    async def test_upload_rejected_at_silver_tier_limit(self, mock_session) -> None:
        """End-to-end: upload -> _check_quota -> _resolve_quota_bytes honors a
        silver-plan org's higher (but still finite) limit."""
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)
        silver_limit = svc._settings.plan_storage_quota_silver_bytes
        svc._resolve_quota_bytes = AsyncMock(return_value=silver_limit)
        svc._repo.sum_size_bytes = AsyncMock(return_value=silver_limit)

        with pytest.raises(AppError) as ei:
            await svc.upload(
                fileobj=b"x",
                filename="more.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                organization_id=org_id,
                workspace_id=ws_id,
                uploaded_by=user_id,
            )
        assert ei.value.status_code == 413
        assert ei.value.code == "E_STORAGE_QUOTA_EXCEEDED"
        svc._resolve_quota_bytes.assert_awaited_once_with(org_id)

    @pytest.mark.asyncio
    async def test_storage_usage_returns_gold_tier_limit(self, mock_session) -> None:
        ws_id, org_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)
        gold_limit = svc._settings.plan_storage_quota_gold_bytes
        svc._resolve_quota_bytes = AsyncMock(return_value=gold_limit)
        svc._repo.sum_size_bytes = AsyncMock(return_value=999)

        out = await svc.storage_usage(workspace_id=ws_id, organization_id=org_id)
        assert out.used_bytes == 999
        assert out.limit_bytes == gold_limit


# ---------------------------------------------------------------------------
# Import upload tests (csvio service delegation)
# ---------------------------------------------------------------------------


class TestImportUploads:
    @pytest.mark.asyncio
    async def test_store_import_upload_registers_csv_import_row(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(
            ws_id=ws_id, org_id=org_id, uploaded_by=user_id,
            name="june leads.csv", mime_type="text/csv", source="csv_import",
        )
        svc._repo.create = AsyncMock(return_value=att)

        result = await svc.store_import_upload(
            content=b"full_name\nAlice\n",
            filename="june leads.csv",
            key_hint="csv-import-upload-lead.csv",
            mime_type="text/csv",
            organization_id=org_id,
            workspace_id=ws_id,
            uploaded_by=user_id,
        )
        assert result is att
        kwargs = svc._repo.create.call_args.kwargs
        assert kwargs["source"] == "csv_import"
        assert kwargs["name"] == "june leads.csv"
        assert kwargs["size_bytes"] == len(b"full_name\nAlice\n")
        # The storage key embeds csvio's upload-token marker, not the filename.
        assert "csv-import-upload-lead.csv" in kwargs["storage_key"]
        assert svc._storage.exists(kwargs["storage_key"])

    @pytest.mark.asyncio
    async def test_store_import_upload_rejected_when_over_quota(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)
        quota = svc._settings.workspace_storage_quota_bytes
        svc._repo.sum_size_bytes = AsyncMock(return_value=quota)

        with pytest.raises(AppError) as ei:
            await svc.store_import_upload(
                content=b"full_name\nAlice\n",
                filename="june leads.csv",
                key_hint="csv-import-upload-lead.csv",
                mime_type="text/csv",
                organization_id=org_id,
                workspace_id=ws_id,
                uploaded_by=user_id,
            )
        assert ei.value.status_code == 413
        assert ei.value.code == "E_STORAGE_QUOTA_EXCEEDED"
        # Rejected BEFORE the bytes hit storage — nothing left behind.
        assert svc._storage._store == {}
        svc._repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_finalize_import_upload_marks_permanent_and_renames(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(
            ws_id=ws_id, org_id=org_id, uploaded_by=user_id,
            name="upload.csv", mime_type="text/csv", source="csv_import",
        )
        svc._repo.get_by_storage_key = AsyncMock(return_value=att)

        await svc.finalize_import_upload(
            workspace_id=ws_id,
            storage_key=att.storage_key,
            name="June Leads Batch.csv",
        )
        assert att.name == "June Leads Batch.csv"
        svc._repo.mark_permanent.assert_awaited_once()
        assert svc._repo.mark_permanent.call_args.args[0] is att

    @pytest.mark.asyncio
    async def test_finalize_import_upload_missing_row_tolerated(self, mock_session) -> None:
        (ws_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.get_by_storage_key = AsyncMock(return_value=None)

        # Pre-registration uploads have no attachment row; must not raise.
        await svc.finalize_import_upload(
            workspace_id=ws_id,
            storage_key=f"{ws_id}/legacy-csv-import-upload-lead.csv",
        )
        svc._repo.mark_permanent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_discard_import_upload_deletes_bytes_and_soft_deletes(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        key = svc._storage.save(str(ws_id), "csv-import-upload-lead.csv", b"data", "text/csv")
        att = _make_attachment(
            ws_id=ws_id, org_id=org_id, uploaded_by=user_id,
            storage_key=key, source="csv_import", is_temporary=True,
        )
        svc._repo.get_by_storage_key = AsyncMock(return_value=att)

        discarded = await svc.discard_import_upload(
            workspace_id=ws_id, storage_key=key, caller_user_id=user_id
        )
        assert discarded is True
        assert not svc._storage.exists(key)
        svc._repo.soft_delete.assert_awaited_once()
        assert svc._repo.soft_delete.call_args.args[0] is att

    @pytest.mark.asyncio
    async def test_discard_import_upload_refuses_finalized_file(self, mock_session) -> None:
        ws_id, org_id, user_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        key = svc._storage.save(str(ws_id), "csv-import-upload-lead.csv", b"data", "text/csv")
        att = _make_attachment(
            ws_id=ws_id, org_id=org_id, uploaded_by=user_id,
            storage_key=key, source="csv_import", is_temporary=False,
        )
        svc._repo.get_by_storage_key = AsyncMock(return_value=att)

        discarded = await svc.discard_import_upload(
            workspace_id=ws_id, storage_key=key, caller_user_id=user_id
        )
        # An imported (finalized) library file is never discarded this way.
        assert discarded is False
        assert svc._storage.exists(key)
        svc._repo.soft_delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_discard_import_upload_missing_row_tolerated(self, mock_session) -> None:
        (ws_id,) = _ids(1)
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.get_by_storage_key = AsyncMock(return_value=None)

        discarded = await svc.discard_import_upload(
            workspace_id=ws_id,
            storage_key=f"{ws_id}/gone-csv-import-upload-lead.csv",
        )
        assert discarded is False
        svc._repo.soft_delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_discard_import_upload_other_users_upload_forbidden(self, mock_session) -> None:
        ws_id, org_id, uploader_id, caller_id = _ids(4)
        svc = AttachmentService(mock_session)
        _wire(svc)

        key = svc._storage.save(str(ws_id), "csv-import-upload-lead.csv", b"data", "text/csv")
        att = _make_attachment(
            ws_id=ws_id, org_id=org_id, uploaded_by=uploader_id,
            storage_key=key, source="csv_import", is_temporary=True,
        )
        svc._repo.get_by_storage_key = AsyncMock(return_value=att)

        with pytest.raises(AppError) as ei:
            await svc.discard_import_upload(
                workspace_id=ws_id, storage_key=key, caller_user_id=caller_id
            )
        assert ei.value.status_code == 403
        assert svc._storage.exists(key)
        svc._repo.soft_delete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Attach tests
# ---------------------------------------------------------------------------


class TestAttach:
    @pytest.mark.asyncio
    async def test_attach_creates_link_and_marks_permanent(self, mock_session) -> None:
        ws_id, org_id, user_id, parent_id = _ids(4)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, org_id=org_id, uploaded_by=user_id, is_temporary=True)
        svc._repo.get = AsyncMock(return_value=att)

        link = SimpleNamespace(
            id=uuid.uuid7(),
            attachment_id=att.id,
            parent_kind="deal",
            parent_id=parent_id,
            usage="",
            workspace_id=ws_id,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        svc._link_repo.upsert = AsyncMock(return_value=link)
        svc._repo.mark_permanent = AsyncMock(
            side_effect=lambda a, attached_at: setattr(a, "is_temporary", False) or a
        )

        payload = AttachIn(
            attachment_ids=[att.id],
            parent_kind="deal",
            parent_id=parent_id,
        )
        out = await svc.attach(payload, workspace_id=ws_id)

        svc._link_repo.upsert.assert_awaited_once()
        svc._repo.mark_permanent.assert_awaited_once()
        assert len(out.links) == 1

    @pytest.mark.asyncio
    async def test_attach_is_idempotent_on_unique_key(self, mock_session) -> None:
        """Calling attach twice for the same (attachment, parent_kind, parent_id, usage)
        must not raise and must call upsert (which does nothing on conflict)."""
        ws_id, org_id, parent_id = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(
            ws_id=ws_id, org_id=org_id, is_temporary=False,
            attached_at=datetime.datetime.now(datetime.timezone.utc)
        )
        svc._repo.get = AsyncMock(return_value=att)
        link = SimpleNamespace(
            id=uuid.uuid7(),
            attachment_id=att.id,
            parent_kind="task",
            parent_id=parent_id,
            usage="",
            workspace_id=ws_id,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        svc._link_repo.upsert = AsyncMock(return_value=link)
        svc._repo.mark_permanent = AsyncMock()

        payload = AttachIn(
            attachment_ids=[att.id],
            parent_kind="task",
            parent_id=parent_id,
        )
        # Call twice
        await svc.attach(payload, workspace_id=ws_id)
        await svc.attach(payload, workspace_id=ws_id)

        assert svc._link_repo.upsert.await_count == 2
        # already permanent on second call, mark_permanent not called again
        assert svc._repo.mark_permanent.await_count == 0

    @pytest.mark.asyncio
    async def test_attach_invalid_parent_kind_422(self, mock_session) -> None:
        ws_id = uuid.uuid7()
        svc = AttachmentService(mock_session)
        _wire(svc)

        payload = AttachIn(
            attachment_ids=[uuid.uuid7()],
            parent_kind="company",  # not a valid kind
            parent_id=uuid.uuid7(),
        )
        with pytest.raises(AppError) as ei:
            await svc.attach(payload, workspace_id=ws_id)
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT_KIND"

    @pytest.mark.asyncio
    async def test_attach_missing_attachment_404(self, mock_session) -> None:
        ws_id, parent_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.get = AsyncMock(return_value=None)

        payload = AttachIn(
            attachment_ids=[uuid.uuid7()],
            parent_kind="lead",
            parent_id=parent_id,
        )
        with pytest.raises(AppError) as ei:
            await svc.attach(payload, workspace_id=ws_id)
        assert ei.value.status_code == 404
        assert ei.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_attach_mail_message_owned_succeeds(self, mock_session) -> None:
        """parent_kind='mail_message' for a message visible to the caller (RLS-scoped
        SELECT returns a row) attaches normally, same as any other parent kind."""
        ws_id, org_id, user_id, message_id = _ids(4)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, org_id=org_id, uploaded_by=user_id, is_temporary=True)
        svc._repo.get = AsyncMock(return_value=att)

        exec_result = MagicMock()
        exec_result.first.return_value = (1,)  # row visible under RLS
        mock_session.execute = AsyncMock(return_value=exec_result)

        link = SimpleNamespace(
            id=uuid.uuid7(),
            attachment_id=att.id,
            parent_kind="mail_message",
            parent_id=message_id,
            usage="",
            workspace_id=ws_id,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        svc._link_repo.upsert = AsyncMock(return_value=link)
        svc._repo.mark_permanent = AsyncMock(
            side_effect=lambda a, attached_at: setattr(a, "is_temporary", False) or a
        )

        payload = AttachIn(
            attachment_ids=[att.id],
            parent_kind="mail_message",
            parent_id=message_id,
        )
        out = await svc.attach(payload, workspace_id=ws_id)

        mock_session.execute.assert_awaited_once()
        svc._link_repo.upsert.assert_awaited_once()
        assert len(out.links) == 1
        assert out.links[0].parent_kind == "mail_message"

    @pytest.mark.asyncio
    async def test_attach_mail_message_foreign_owner_404(self, mock_session) -> None:
        """A message that exists but belongs to another user is invisible under
        that message's owner-scoped RLS policy — the SELECT returns no row, and
        attach() must 404 rather than silently link it."""
        ws_id, message_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)

        exec_result = MagicMock()
        exec_result.first.return_value = None  # RLS filtered it out
        mock_session.execute = AsyncMock(return_value=exec_result)

        payload = AttachIn(
            attachment_ids=[uuid.uuid7()],
            parent_kind="mail_message",
            parent_id=message_id,
        )
        with pytest.raises(AppError) as ei:
            await svc.attach(payload, workspace_id=ws_id)
        assert ei.value.status_code == 404
        assert ei.value.code == "E_NOT_FOUND"
        # Never reaches attachment resolution — the parent check runs first.
        svc._repo.get.assert_not_awaited()


# ---------------------------------------------------------------------------
# Delete (soft) tests
# ---------------------------------------------------------------------------


class TestDelete:
    @pytest.mark.asyncio
    async def test_delete_soft_deletes_own_attachment(self, mock_session) -> None:
        ws_id, user_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, uploaded_by=user_id)
        svc._repo.get = AsyncMock(return_value=att)
        svc._repo.soft_delete = AsyncMock()

        await svc.delete(att.id, workspace_id=ws_id, caller_user_id=user_id, is_manager=False)
        svc._repo.soft_delete.assert_awaited_once_with(att)

    @pytest.mark.asyncio
    async def test_delete_other_users_attachment_forbidden(self, mock_session) -> None:
        ws_id, uploader, intruder = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, uploaded_by=uploader)
        svc._repo.get = AsyncMock(return_value=att)

        with pytest.raises(AppError) as ei:
            await svc.delete(att.id, workspace_id=ws_id, caller_user_id=intruder, is_manager=False)
        assert ei.value.status_code == 403
        assert ei.value.code == "E_PERM_DENIED"

    @pytest.mark.asyncio
    async def test_delete_manager_can_delete_any(self, mock_session) -> None:
        ws_id, uploader, mgr = _ids(3)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, uploaded_by=uploader)
        svc._repo.get = AsyncMock(return_value=att)
        svc._repo.soft_delete = AsyncMock()

        # is_manager=True skips the ownership guard
        await svc.delete(att.id, workspace_id=ws_id, caller_user_id=mgr, is_manager=True)
        svc._repo.soft_delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_not_found_404(self, mock_session) -> None:
        ws_id = uuid.uuid7()
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.get = AsyncMock(return_value=None)

        with pytest.raises(AppError) as ei:
            await svc.delete(uuid.uuid7(), workspace_id=ws_id)
        assert ei.value.status_code == 404


# ---------------------------------------------------------------------------
# Detach-from-parent tests (remove a link, keep the universal file)
# ---------------------------------------------------------------------------


class TestDetachFromParent:
    @pytest.mark.asyncio
    async def test_detach_removes_link_only_not_attachment(self, mock_session) -> None:
        ws_id, parent_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, is_temporary=False)
        svc._repo.get = AsyncMock(return_value=att)
        svc._repo.soft_delete = AsyncMock()
        svc._link_repo.delete_by_parent = AsyncMock(return_value=1)

        await svc.detach_from_parent(
            att.id, parent_kind="task", parent_id=parent_id, workspace_id=ws_id
        )

        svc._link_repo.delete_by_parent.assert_awaited_once_with(
            attachment_id=att.id,
            parent_kind="task",
            parent_id=parent_id,
            workspace_id=ws_id,
            usage=None,
        )
        # The universal workspace file must NOT be deleted.
        svc._repo.soft_delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_detach_is_idempotent_when_no_link(self, mock_session) -> None:
        ws_id, parent_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, is_temporary=False)
        svc._repo.get = AsyncMock(return_value=att)
        svc._link_repo.delete_by_parent = AsyncMock(return_value=0)

        # No matching link → no error (DELETE stays idempotent).
        await svc.detach_from_parent(
            att.id, parent_kind="deal", parent_id=parent_id, workspace_id=ws_id
        )
        svc._link_repo.delete_by_parent.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_detach_invalid_parent_kind_422(self, mock_session) -> None:
        ws_id, parent_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)

        with pytest.raises(AppError) as ei:
            await svc.detach_from_parent(
                uuid.uuid7(),
                parent_kind="nope",
                parent_id=parent_id,
                workspace_id=ws_id,
            )
        assert ei.value.status_code == 422
        assert ei.value.code == "E_INVALID_PARENT_KIND"

    @pytest.mark.asyncio
    async def test_detach_missing_attachment_404(self, mock_session) -> None:
        ws_id, parent_id = _ids(2)
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.get = AsyncMock(return_value=None)

        with pytest.raises(AppError) as ei:
            await svc.detach_from_parent(
                uuid.uuid7(),
                parent_kind="task",
                parent_id=parent_id,
                workspace_id=ws_id,
            )
        assert ei.value.status_code == 404


# ---------------------------------------------------------------------------
# Orphan purge tests
# ---------------------------------------------------------------------------


class TestOrphanPurge:
    @pytest.mark.asyncio
    async def test_purge_only_selects_stale_temporaries(self, mock_session) -> None:
        ws_id = uuid.uuid7()
        svc = AttachmentService(mock_session)
        _wire(svc)

        now = datetime.datetime.now(datetime.timezone.utc)
        old_tmp = _make_attachment(ws_id=ws_id, is_temporary=True)
        old_tmp.created_at = now - datetime.timedelta(hours=48)

        permanent = _make_attachment(ws_id=ws_id, is_temporary=False)
        permanent.created_at = now - datetime.timedelta(hours=48)

        # Only stale temporaries returned by list_stale_temporaries
        svc._repo.list_stale_temporaries = AsyncMock(return_value=[old_tmp])
        svc._repo.soft_delete = AsyncMock()

        deleted = await svc.purge_orphans(ttl_hours=24)
        svc._repo.list_stale_temporaries.assert_awaited_once()
        svc._repo.soft_delete.assert_awaited_once_with(old_tmp)
        assert deleted == 1

    @pytest.mark.asyncio
    async def test_purge_returns_zero_when_nothing_stale(self, mock_session) -> None:
        svc = AttachmentService(mock_session)
        _wire(svc)
        svc._repo.list_stale_temporaries = AsyncMock(return_value=[])
        svc._repo.soft_delete = AsyncMock()

        deleted = await svc.purge_orphans(ttl_hours=24)
        assert deleted == 0
        svc._repo.soft_delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_purge_calls_storage_delete(self, mock_session) -> None:
        ws_id = uuid.uuid7()
        svc = AttachmentService(mock_session)
        _wire(svc)

        att = _make_attachment(ws_id=ws_id, is_temporary=True)
        att.storage_key = f"{ws_id}/some-file.pdf"
        # Pre-load the in-memory storage
        svc._storage._store[att.storage_key] = b"content"

        svc._repo.list_stale_temporaries = AsyncMock(return_value=[att])
        svc._repo.soft_delete = AsyncMock()

        await svc.purge_orphans(ttl_hours=1)
        # Storage object should be gone
        assert not svc._storage.exists(att.storage_key)
