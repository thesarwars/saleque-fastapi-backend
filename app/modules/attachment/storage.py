"""Storage abstraction for attachment files.

Drivers
-------
- ``LocalStorage``: writes under a configurable root directory on the local
  filesystem.  Key scheme: ``{workspace_id}/{uuid}-{safe_filename}``.
- ``S3Storage``: stub — raises ``NotImplementedError`` until boto3 is wired.

Factory
-------
``get_storage()`` reads ``settings.storage_backend`` (``"local"`` | ``"s3"``)
and returns the appropriate driver singleton.
"""

from __future__ import annotations

import os
import re
import uuid
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

from app.core.config import get_settings


def _safe_filename(name: str) -> str:
    """Replace any character that is not alphanumeric, dot, hyphen, or underscore."""
    safe = re.sub(r"[^\w.\-]", "_", name)
    # Collapse consecutive underscores and strip leading/trailing underscores
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe or "file"


@runtime_checkable
class StorageService(Protocol):
    def save(
        self,
        workspace_id: str,
        key_hint: str,
        fileobj: BinaryIO | bytes,
        content_type: str,
    ) -> str:
        """Persist *fileobj* and return the stable ``storage_key``."""
        ...

    def open(self, storage_key: str) -> bytes:
        """Return the raw bytes for *storage_key*."""
        ...

    def delete(self, storage_key: str) -> None:
        """Remove the object.  Silently succeeds if the key does not exist."""
        ...

    def exists(self, storage_key: str) -> bool:
        """Return ``True`` if the key is present in the backend."""
        ...


class LocalStorage:
    """Filesystem-backed storage driver.

    Files are stored under ``root_dir/{workspace_id}/{uuid}-{safe_filename}``.
    ``root_dir`` is created automatically on first use.
    """

    def __init__(self, root_dir: str) -> None:
        self._root = Path(root_dir)

    def _abs(self, storage_key: str) -> Path:
        return self._root / storage_key

    def _ensure_dir(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)

    def save(
        self,
        workspace_id: str,
        key_hint: str,
        fileobj: BinaryIO | bytes,
        content_type: str,
    ) -> str:
        safe = _safe_filename(key_hint)
        key = f"{workspace_id}/{uuid.uuid4()}-{safe}"
        dest = self._abs(key)
        self._ensure_dir(dest)
        data = fileobj if isinstance(fileobj, bytes) else fileobj.read()
        dest.write_bytes(data)
        return key

    def open(self, storage_key: str) -> bytes:
        path = self._abs(storage_key)
        if not path.exists():
            raise FileNotFoundError(f"storage_key not found: {storage_key}")
        return path.read_bytes()

    def delete(self, storage_key: str) -> None:
        path = self._abs(storage_key)
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def exists(self, storage_key: str) -> bool:
        return self._abs(storage_key).exists()


class S3Storage:
    """S3 storage driver — stub until boto3 is configured.

    SEAM: replace the body of each method with real boto3 calls once
    ``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, and ``S3_BUCKET`` are
    available as settings.
    """

    def save(
        self,
        workspace_id: str,
        key_hint: str,
        fileobj: BinaryIO | bytes,
        content_type: str,
    ) -> str:
        raise NotImplementedError("S3 backend not configured yet")

    def open(self, storage_key: str) -> bytes:
        raise NotImplementedError("S3 backend not configured yet")

    def delete(self, storage_key: str) -> None:
        raise NotImplementedError("S3 backend not configured yet")

    def exists(self, storage_key: str) -> bool:
        raise NotImplementedError("S3 backend not configured yet")


def get_storage() -> StorageService:
    """Return the configured storage driver (singleton-like via module cache)."""
    settings = get_settings()
    backend = settings.storage_backend.lower()
    if backend == "local":
        return LocalStorage(settings.attachment_storage_dir)
    if backend == "s3":
        return S3Storage()
    raise ValueError(f"Unknown storage_backend: {backend!r}. Must be 'local' or 's3'.")
