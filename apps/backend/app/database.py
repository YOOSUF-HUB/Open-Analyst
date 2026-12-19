"""
Database engine, sessions and declarative base.

One engine (and connection pool) per process, created on first use so the app
starts even when PostgreSQL is down, and disposed in the application lifespan.

Handlers that use the database must be plain ``def``: a blocking call in an
``async def`` handler would hold the event loop while waiting for a pooled
connection.
"""

import logging
import threading
from collections.abc import Generator

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _initialise() -> tuple[Engine, sessionmaker[Session]]:
    """Return the shared engine and session factory, creating both once."""
    global _engine, _session_factory
    with _lock:
        if _engine is None or _session_factory is None:
            settings = get_settings()
            _engine = create_engine(
                settings.db_url,
                pool_pre_ping=True,
                pool_size=settings.db_pool_size,
                max_overflow=settings.db_max_overflow,
                pool_timeout=settings.db_pool_timeout_seconds,
            )
            _session_factory = sessionmaker(bind=_engine, autocommit=False, autoflush=False)
        return _engine, _session_factory


def get_engine() -> Engine:
    return _initialise()[0]


def get_session_factory() -> sessionmaker[Session]:
    return _initialise()[1]


def dispose_engine() -> None:
    """Close the pool.  The next use creates a new engine (repeated lifespans)."""
    global _engine, _session_factory
    with _lock:
        engine, _engine, _session_factory = _engine, None, None
    if engine is not None:
        engine.dispose()


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()


def check_db_connection() -> bool:
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        # Class name only: driver messages can contain connection details.
        logger.warning("Database check failed: %s", type(exc).__name__)
        return False
