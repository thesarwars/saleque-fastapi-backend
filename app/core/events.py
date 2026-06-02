"""Startup/shutdown hooks and in-process event bus wiring."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db.session import engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Event bus and worker wiring will be added in later epics.
    yield
    await engine.dispose()
