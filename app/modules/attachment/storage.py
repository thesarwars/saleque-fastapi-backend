"""Storage abstraction for attachment files.

Drivers
-------
- ``LocalStorage``: writes under a configurable root directory on the local
  filesystem.  Key scheme: ``{workspace_id}/{uuid}-{safe_filename}``.
- ``S3Storage``: S3-compatible driver (real AWS S3 or LocalStack); boto3 is
  imported lazily.

Factory
-------
``get_storage()`` reads ``settings.storage_backend`` (``"local"`` | ``"s3"``)
and returns a new instance of the appropriate driver.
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

    def public_url(self, storage_key: str) -> str | None:
        """A browser-usable URL for the object, or None if the backend has none.

        S3 returns a time-limited presigned GET URL; the local driver returns
        None (callers fall back to serving bytes through the API).
        """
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
        key = f"{workspace_id}/{uuid.uuid7()}-{safe}"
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

    def public_url(self, storage_key: str) -> str | None:
        # No direct public URL for local files — served through the API.
        return None


# boto3 clients are process-cached (keyed by connection params) so we don't
# rebuild one per request, and each bucket is ensured at most once per process.
_S3_CLIENTS: dict[tuple, object] = {}
_ENSURED_BUCKETS: set[str] = set()


class S3Storage:
    """S3-compatible storage driver (real AWS S3 or LocalStack).

    boto3 is imported lazily so the ``local`` backend and the test-suite never
    need it installed. Works against LocalStack via ``endpoint_url`` +
    path-style addressing (virtual-host style can't resolve the LocalStack host).
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        endpoint_url: str | None,
        access_key: str,
        secret_key: str,
        path_style: bool = True,
        public_endpoint_url: str | None = None,
        presign_expiry: int = 3600,
    ) -> None:
        self._bucket = bucket
        self._presign_expiry = presign_expiry
        self._client = self._build_client(
            region, endpoint_url, access_key, secret_key, path_style
        )
        # Presigned URLs are handed to the browser, so they must be signed against
        # the PUBLIC endpoint (e.g. localhost:4566), not the in-container one.
        # Falls back to the main client when no public endpoint is configured.
        self._presign_client = (
            self._build_client(
                region, public_endpoint_url, access_key, secret_key, path_style
            )
            if public_endpoint_url
            else self._client
        )
        self._ensure_bucket()

    @staticmethod
    def _build_client(region, endpoint_url, access_key, secret_key, path_style):
        cache_key = (endpoint_url, region, access_key, path_style)
        client = _S3_CLIENTS.get(cache_key)
        if client is None:
            import boto3
            from botocore.client import Config as BotoConfig

            client = boto3.client(
                "s3",
                region_name=region,
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                config=BotoConfig(
                    s3={"addressing_style": "path" if path_style else "auto"},
                    retries={"max_attempts": 3, "mode": "standard"},
                ),
            )
            _S3_CLIENTS[cache_key] = client
        return client

    def _ensure_bucket(self) -> None:
        if self._bucket in _ENSURED_BUCKETS:
            return
        from botocore.exceptions import ClientError

        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError:
            try:
                self._client.create_bucket(Bucket=self._bucket)
            except ClientError:
                pass  # raced with another worker, or already exists
        _ENSURED_BUCKETS.add(self._bucket)

    def save(
        self,
        workspace_id: str,
        key_hint: str,
        fileobj: BinaryIO | bytes,
        content_type: str,
    ) -> str:
        safe = _safe_filename(key_hint)
        key = f"{workspace_id}/{uuid.uuid7()}-{safe}"
        data = fileobj if isinstance(fileobj, bytes) else fileobj.read()
        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type or "application/octet-stream",
        )
        return key

    def open(self, storage_key: str) -> bytes:
        from botocore.exceptions import ClientError

        try:
            resp = self._client.get_object(Bucket=self._bucket, Key=storage_key)
        except ClientError as exc:
            raise FileNotFoundError(f"storage_key not found: {storage_key}") from exc
        return resp["Body"].read()

    def delete(self, storage_key: str) -> None:
        # delete_object is idempotent — no error if the key is absent.
        self._client.delete_object(Bucket=self._bucket, Key=storage_key)

    def exists(self, storage_key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self._client.head_object(Bucket=self._bucket, Key=storage_key)
            return True
        except ClientError:
            return False

    def public_url(self, storage_key: str) -> str | None:
        return self._presign_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": storage_key},
            ExpiresIn=self._presign_expiry,
        )


def get_storage_for(backend: str | None = None) -> StorageService:
    """Return a storage driver for *backend* (``"local"`` | ``"s3"``).

    When *backend* is ``None`` the process-configured ``settings.storage_backend``
    is used. Resolving per-backend (rather than always using the configured
    default) lets the service serve files that were stored under a *different*
    backend than the one currently configured — e.g. legacy S3 objects after the
    deployment has switched to local storage.
    """
    settings = get_settings()
    backend = (backend or settings.storage_backend).lower()
    if backend == "local":
        return LocalStorage(settings.attachment_storage_dir)
    if backend == "s3":
        return S3Storage(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.aws_access_key_id,
            secret_key=settings.aws_secret_access_key,
            path_style=settings.s3_use_path_style,
            public_endpoint_url=settings.s3_public_endpoint_url,
            presign_expiry=settings.s3_presign_expiry_seconds,
        )
    raise ValueError(f"Unknown storage_backend: {backend!r}. Must be 'local' or 's3'.")


def get_storage() -> StorageService:
    """Return the process-configured storage driver (for new uploads)."""
    return get_storage_for()
