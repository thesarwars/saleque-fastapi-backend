import uvicorn
from fastapi import FastAPI

from app.core.events import lifespan
from app.core.exceptions import register_exception_handlers
from app.core.logging_config import configure_logging
from app.core.middleware import setup_middleware
from app.core.routers import include_routers


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(
        title="Saleque API",
        version="0.1.0",
        lifespan=lifespan,
    )
    setup_middleware(app)
    register_exception_handlers(app)
    include_routers(app)
    return app


app = create_app()


def run() -> None:
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
    )


if __name__ == "__main__":
    run()
