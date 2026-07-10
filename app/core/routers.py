from fastapi import FastAPI

from app.api.backoffice import router as backoffice_router
from app.api.internal import router as internal_router
from app.api.v1.routes import router as v1_router
from app.api.webhooks import router as webhooks_router
from app.core.health import router as health_router


def include_routers(app: FastAPI) -> None:
    app.include_router(health_router)
    app.include_router(internal_router, prefix="/api/internal")
    app.include_router(backoffice_router, prefix="/api/backoffice")
    app.include_router(v1_router, prefix="/api/v1")
    app.include_router(webhooks_router)
