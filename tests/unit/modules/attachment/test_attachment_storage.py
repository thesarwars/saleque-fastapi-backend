"""Unit tests for the LocalStorage driver and factory function."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.modules.attachment.storage import LocalStorage, S3Storage, _safe_filename, get_storage


# ---------------------------------------------------------------------------
# _safe_filename
# ---------------------------------------------------------------------------


def test_safe_filename_replaces_spaces() -> None:
    assert " " not in _safe_filename("my file name.pdf")


def test_safe_filename_keeps_dots_and_hyphens() -> None:
    result = _safe_filename("report-2026.pdf")
    assert result == "report-2026.pdf"


def test_safe_filename_replaces_special_chars() -> None:
    result = _safe_filename("invoice #42 (final).pdf")
    assert "#" not in result
    assert "(" not in result
    assert ")" not in result


def test_safe_filename_empty_produces_file() -> None:
    assert _safe_filename("") == "file"


# ---------------------------------------------------------------------------
# LocalStorage
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(str(tmp_path))


def test_local_save_and_open(tmp_storage: LocalStorage) -> None:
    ws = str(uuid.uuid4())
    key = tmp_storage.save(ws, "test.txt", b"hello", "text/plain")
    assert ws in key
    assert tmp_storage.exists(key)
    assert tmp_storage.open(key) == b"hello"


def test_local_save_creates_subdirectory(tmp_storage: LocalStorage) -> None:
    ws = str(uuid.uuid4())
    key = tmp_storage.save(ws, "doc.pdf", b"pdf content", "application/pdf")
    assert (tmp_storage._root / key).exists()


def test_local_delete_removes_file(tmp_storage: LocalStorage) -> None:
    ws = str(uuid.uuid4())
    key = tmp_storage.save(ws, "file.txt", b"data", "text/plain")
    assert tmp_storage.exists(key)
    tmp_storage.delete(key)
    assert not tmp_storage.exists(key)


def test_local_delete_nonexistent_is_silent(tmp_storage: LocalStorage) -> None:
    # Should not raise
    tmp_storage.delete("nonexistent/key")


def test_local_open_missing_key_raises(tmp_storage: LocalStorage) -> None:
    with pytest.raises(FileNotFoundError):
        tmp_storage.open("nonexistent/key.pdf")


def test_local_save_accepts_file_like_object(tmp_storage: LocalStorage) -> None:
    from io import BytesIO

    ws = str(uuid.uuid4())
    fileobj = BytesIO(b"stream content")
    key = tmp_storage.save(ws, "stream.txt", fileobj, "text/plain")
    assert tmp_storage.open(key) == b"stream content"


def test_local_key_contains_workspace_id(tmp_storage: LocalStorage) -> None:
    ws = str(uuid.uuid4())
    key = tmp_storage.save(ws, "any.jpg", b"img", "image/jpeg")
    assert key.startswith(ws)


# ---------------------------------------------------------------------------
# S3Storage (boto3 client mocked — no live S3/LocalStack needed)
# ---------------------------------------------------------------------------


def _make_s3(monkeypatch):
    """Build an S3Storage with its boto3 client replaced by a MagicMock."""
    from unittest.mock import MagicMock

    client = MagicMock()
    monkeypatch.setattr(
        S3Storage, "_build_client", staticmethod(lambda *a, **k: client)
    )
    s3 = S3Storage(
        bucket="b",
        region="us-east-1",
        endpoint_url="http://localstack:4566",
        access_key="test",
        secret_key="test",
    )
    return s3, client


def test_s3_save_puts_object_and_returns_scoped_key(monkeypatch) -> None:
    s3, client = _make_s3(monkeypatch)
    key = s3.save("ws1", "my file.pdf", b"data", "application/pdf")
    assert key.startswith("ws1/")
    assert key.endswith("my_file.pdf")
    client.put_object.assert_called_once()
    kwargs = client.put_object.call_args.kwargs
    assert kwargs["Bucket"] == "b"
    assert kwargs["Key"] == key
    assert kwargs["Body"] == b"data"
    assert kwargs["ContentType"] == "application/pdf"


def test_s3_open_returns_bytes(monkeypatch) -> None:
    from io import BytesIO

    s3, client = _make_s3(monkeypatch)
    client.get_object.return_value = {"Body": BytesIO(b"hello")}
    assert s3.open("ws1/k") == b"hello"
    client.get_object.assert_called_once_with(Bucket="b", Key="ws1/k")


def test_s3_open_missing_raises_filenotfound(monkeypatch) -> None:
    from botocore.exceptions import ClientError

    s3, client = _make_s3(monkeypatch)
    client.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey"}}, "GetObject"
    )
    with pytest.raises(FileNotFoundError):
        s3.open("ws1/missing")


def test_s3_delete_calls_delete_object(monkeypatch) -> None:
    s3, client = _make_s3(monkeypatch)
    s3.delete("ws1/k")
    client.delete_object.assert_called_once_with(Bucket="b", Key="ws1/k")


def test_s3_public_url_presigns(monkeypatch) -> None:
    s3, client = _make_s3(monkeypatch)
    client.generate_presigned_url.return_value = "http://localhost:4566/b/ws1/k?sig=x"
    url = s3.public_url("ws1/k")
    assert url == "http://localhost:4566/b/ws1/k?sig=x"
    args = client.generate_presigned_url.call_args
    assert args.args[0] == "get_object"
    assert args.kwargs["Params"] == {"Bucket": "b", "Key": "ws1/k"}


def test_local_public_url_is_none(tmp_path) -> None:
    assert LocalStorage(str(tmp_path)).public_url("ws/k") is None


def test_s3_exists_true_and_false(monkeypatch) -> None:
    from botocore.exceptions import ClientError

    s3, client = _make_s3(monkeypatch)
    assert s3.exists("ws1/k") is True
    client.head_object.side_effect = ClientError(
        {"Error": {"Code": "404"}}, "HeadObject"
    )
    assert s3.exists("ws1/missing") is False


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def test_get_storage_returns_local_by_default(monkeypatch) -> None:
    """Default backend is 'local' — returns a LocalStorage instance."""
    fake_settings = type("S", (), {"storage_backend": "local", "attachment_storage_dir": "/tmp/test_att"})()
    monkeypatch.setattr(
        "app.modules.attachment.storage.get_settings",
        lambda: fake_settings,
    )
    storage = get_storage()
    assert isinstance(storage, LocalStorage)


def test_get_storage_returns_s3_when_configured(monkeypatch) -> None:
    """'s3' backend — returns an S3Storage instance (client build mocked)."""
    from unittest.mock import MagicMock

    monkeypatch.setattr(
        S3Storage, "_build_client", staticmethod(lambda *a, **k: MagicMock())
    )
    fake_settings = type(
        "S",
        (),
        {
            "storage_backend": "s3",
            "s3_bucket": "saleque-attachments",
            "s3_region": "us-east-1",
            "s3_endpoint_url": "http://localstack:4566",
            "s3_public_endpoint_url": "http://localhost:4566",
            "s3_presign_expiry_seconds": 3600,
            "aws_access_key_id": "test",
            "aws_secret_access_key": "test",
            "s3_use_path_style": True,
        },
    )()
    monkeypatch.setattr(
        "app.modules.attachment.storage.get_settings",
        lambda: fake_settings,
    )
    storage = get_storage()
    assert isinstance(storage, S3Storage)


def test_get_storage_raises_on_unknown_backend(monkeypatch) -> None:
    """Unknown backend raises ValueError."""
    fake_settings = type("S", (), {"storage_backend": "gcs"})()
    monkeypatch.setattr(
        "app.modules.attachment.storage.get_settings",
        lambda: fake_settings,
    )
    with pytest.raises(ValueError, match="Unknown storage_backend"):
        get_storage()
