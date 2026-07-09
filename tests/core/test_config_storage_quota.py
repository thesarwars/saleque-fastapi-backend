"""Unit tests for the billing-plan attachment storage quota resolver — EPIC-15.

`Settings.storage_quota_bytes_for_plan` maps an org's `plan_id` to its
attachment-storage byte limit; free/unknown plans fall back to the flat
`workspace_storage_quota_bytes` default. Pure settings tests — no DB, no
network (mirrors tests/core/test_config_calendar_gate.py).
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings


def _make_settings(**overrides: Any) -> Settings:
    """Construct Settings directly (bypasses get_settings()'s lru_cache, which
    may already be populated from a .env file in the test environment)."""
    return Settings(**overrides)


def test_storage_quota_defaults() -> None:
    s = _make_settings()
    assert s.workspace_storage_quota_bytes == 100 * 1024 * 1024
    assert s.plan_storage_quota_silver_bytes == 5 * 1024**3
    assert s.plan_storage_quota_gold_bytes == 50 * 1024**3


def test_storage_quota_bytes_for_plan_free() -> None:
    s = _make_settings()
    assert s.storage_quota_bytes_for_plan("free") == s.workspace_storage_quota_bytes


def test_storage_quota_bytes_for_plan_none() -> None:
    """No plan_id (e.g. org lookup failed) -> the free-tier default."""
    s = _make_settings()
    assert s.storage_quota_bytes_for_plan(None) == s.workspace_storage_quota_bytes


def test_storage_quota_bytes_for_plan_unknown() -> None:
    """An unrecognized plan_id must not raise — it degrades to the default."""
    s = _make_settings()
    assert s.storage_quota_bytes_for_plan("platinum") == s.workspace_storage_quota_bytes


def test_storage_quota_bytes_for_plan_silver() -> None:
    s = _make_settings()
    assert s.storage_quota_bytes_for_plan("silver") == 5 * 1024**3


def test_storage_quota_bytes_for_plan_gold() -> None:
    s = _make_settings()
    assert s.storage_quota_bytes_for_plan("gold") == 50 * 1024**3


def test_storage_quota_bytes_for_plan_silver_env_override() -> None:
    s = _make_settings(PLAN_STORAGE_QUOTA_SILVER_BYTES=10 * 1024**3)
    assert s.storage_quota_bytes_for_plan("silver") == 10 * 1024**3
    # Gold and the free default are unaffected by the silver override.
    assert s.storage_quota_bytes_for_plan("gold") == 50 * 1024**3
    assert s.storage_quota_bytes_for_plan("free") == s.workspace_storage_quota_bytes
