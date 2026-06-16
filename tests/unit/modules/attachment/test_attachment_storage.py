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
# S3Storage stub
# ---------------------------------------------------------------------------


def test_s3_save_raises_not_implemented() -> None:
    s3 = S3Storage()
    with pytest.raises(NotImplementedError, match="S3 backend not configured yet"):
        s3.save("ws", "file.pdf", b"data", "application/pdf")


def test_s3_open_raises_not_implemented() -> None:
    s3 = S3Storage()
    with pytest.raises(NotImplementedError):
        s3.open("some/key")


def test_s3_delete_raises_not_implemented() -> None:
    s3 = S3Storage()
    with pytest.raises(NotImplementedError):
        s3.delete("some/key")


def test_s3_exists_raises_not_implemented() -> None:
    s3 = S3Storage()
    with pytest.raises(NotImplementedError):
        s3.exists("some/key")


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
    """'s3' backend — returns an S3Storage instance."""
    fake_settings = type("S", (), {"storage_backend": "s3"})()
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
