import logging

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

POOL_TIMEOUT_RETRY_AFTER_SECONDS = 5


async def pool_timeout_handler(request: Request, exc: Exception) -> JSONResponse:
    """No database connection became free in time (``DB_POOL_TIMEOUT_SECONDS``)."""
    logger.warning("Database connection pool exhausted on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=503,
        content={"detail": "The server is busy. Please retry shortly."},
        headers={"Retry-After": str(POOL_TIMEOUT_RETRY_AFTER_SECONDS)},
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected error occurred. Please try again later."},
    )
