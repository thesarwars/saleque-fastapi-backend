"""Unit tests for EPIC-26 realtime settings and worker_redis() factory."""

import asyncio

from app.core.config import Settings
from app.core.redis import get_redis, worker_redis

# ---------------------------------------------------------------------------
# Settings defaults
# ---------------------------------------------------------------------------


def test_realtime_settings_defaults() -> None:
    """Three new EPIC-26 settings must load with their documented defaults."""
    # Construct directly to bypass the lru_cache on get_settings(), which may
    # already be populated with values from a .env file in the test environment.
    s = Settings()
    assert s.realtime_ticket_ttl_seconds == 30
    assert s.realtime_rate_limit_per_sec == 100
    assert s.presence_ttl_seconds == 60


# ---------------------------------------------------------------------------
# worker_redis() — distinct instances, not the singleton
# ---------------------------------------------------------------------------


def test_worker_redis_returns_distinct_instances() -> None:
    """worker_redis() must produce a NEW client object on every call."""
    client_a = worker_redis()
    client_b = worker_redis()
    try:
        assert client_a is not client_b, (
            "worker_redis() must return a fresh client each time"
        )
    finally:
        # Close synchronously using the underlying connection pool.
        asyncio.run(client_a.aclose())
        asyncio.run(client_b.aclose())


def test_worker_redis_is_not_singleton() -> None:
    """worker_redis() must not return the same object as get_redis()."""
    singleton = get_redis()
    fresh = worker_redis()
    try:
        assert fresh is not singleton, (
            "worker_redis() must not return the module-level singleton"
        )
    finally:
        asyncio.run(fresh.aclose())
