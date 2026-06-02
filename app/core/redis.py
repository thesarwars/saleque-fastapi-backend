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
