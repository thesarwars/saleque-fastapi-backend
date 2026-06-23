from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db.rls import apply_session_rls

settings = get_settings()

engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,
)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

# Dedicated engine for Celery workers.  Worker tasks run each unit of work in a
# fresh event loop via ``asyncio.run(...)``; a pooled connection bound to a
# previous (now-closed) loop would be reused by the next task and raise
# "got Future attached to a different loop" / "Event loop is closed".  NullPool
# opens (and closes) a connection per use, so nothing is shared across loops.
# Kept separate from ``engine`` so the API keeps its connection pool.
worker_engine = create_async_engine(
    settings.database_url,
    poolclass=NullPool,
)

worker_session_factory = async_sessionmaker(
    worker_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession]:
    async with async_session_factory() as session:
        await apply_session_rls(session)
        yield session


async def ping_db() -> bool:
    from sqlalchemy import text

    try:
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
