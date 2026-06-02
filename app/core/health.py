from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz() -> dict[str, str | bool]:
    from app.core.redis import ping_redis
    from app.db.session import ping_db

    db_ok = await ping_db()
    redis_ok = await ping_redis()
    if not db_ok or not redis_ok:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=503,
            detail={"status": "not_ready", "database": db_ok, "redis": redis_ok},
        )
    return {"status": "ready", "database": db_ok, "redis": redis_ok}


@router.get("/version")
async def version() -> dict[str, str | None]:
    from app.core.config import get_settings

    settings = get_settings()
    return {"git_sha": settings.git_sha, "build_time": settings.build_time}
