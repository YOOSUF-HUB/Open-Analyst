import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.api.v1.router import api_router
from app.config import get_settings
from app.database import dispose_engine
from app.exceptions import (
    pool_timeout_handler,
    turn_in_progress_handler,
    unhandled_exception_handler,
)
from app.logging_config import configure_logging
from app.services.conversation.errors import TurnInProgressError
from app.services.llm.factory import close_shared_http_client, settle_pending_usage

configure_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    logger.info("Open Analyst API starting — environment=%s", settings.environment)
    try:
        yield
    finally:
        try:
            settle_pending_usage()  # needs the database; never raises
            close_shared_http_client()
        finally:
            dispose_engine()
    logger.info("Open Analyst API shutting down")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Open Analyst API",
        description="Open-source AI Data Analyst — backend API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.is_development else None,
        redoc_url="/api/redoc" if settings.is_development else None,
        openapi_url="/api/openapi.json" if settings.is_development else None,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # Let browser clients read the analysis API's response headers.
        expose_headers=["Location", "Retry-After", "X-Analysis-Record-Id"],
    )

    app.add_exception_handler(PoolTimeoutError, pool_timeout_handler)
    app.add_exception_handler(TurnInProgressError, turn_in_progress_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
    app.include_router(api_router)

    return app


app = create_app()
