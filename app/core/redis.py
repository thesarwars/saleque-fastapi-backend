from redis.asyncio import Redis

from app.core.config import get_settings

_redis: Redis | None = None


def get_redis() -> Redis:
    global _redis
    if _redis is None:
        settings = get_settings()
        _redis = Redis.from_url(settings.redis_url, decode_responses=True)
    return _redis


async def ping_redis() -> bool:
    try:
        redis = get_redis()
        return bool(await redis.ping())
    except Exception:
        return False


def worker_redis() -> Redis:
    """Return a FRESH Redis client on every call.

    This is intended for worker code that executes inside its own
    ``asyncio.run(...)`` event loop (e.g. Celery tasks).  The module-level
    singleton returned by :func:`get_redis` is bound to the web-application
    event loop and MUST NOT be reused across separate ``asyncio.run`` calls —
    doing so raises ``RuntimeError: Event loop is closed``.

    CALLERS MUST CLOSE the returned client when finished, e.g.::

        client = worker_redis()
        try:
            ...
        finally:
            await client.aclose()
    """
    settings = get_settings()
    return Redis.from_url(settings.redis_url, decode_responses=True)
