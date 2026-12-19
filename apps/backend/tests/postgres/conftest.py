"""
Fixtures for the PostgreSQL integration suite.

These tests need a real PostgreSQL server and are marked ``postgres``.  They
are deselected by default (``addopts = -m "not postgres"``) and run with:

    TEST_DATABASE_URL=postgresql+psycopg2://user:pass@host:5432/db \
        pytest -m postgres tests/postgres

The database is migrated with ``alembic upgrade head`` (in a subprocess, so
Alembic's logging configuration cannot affect the test process) and every
table is truncated between tests.  **All data in that database is deleted** —
point it at a dedicated test database.  If ``TEST_DATABASE_URL`` is missing
the suite fails rather than skipping, so CI cannot pass without running it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.database import get_db
from app.main import app
from app.services.storage.local import LocalStorage

BACKEND_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def pg_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run the PostgreSQL suite (-m postgres).")
    return url


@pytest.fixture(scope="session")
def pg_engine(pg_url: str) -> Generator[Engine, None, None]:
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": pg_url},
        capture_output=True,
        text=True,
    )
    if migrated.returncode != 0:
        pytest.fail(f"alembic upgrade head failed:\n{migrated.stderr[-4000:]}")
    engine = create_engine(pg_url, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(pg_engine: Engine) -> Generator[None, None, None]:
    yield
    with pg_engine.begin() as conn:
        conn.execute(text("TRUNCATE analysis_records, datasets, llm_usage_daily CASCADE"))


@pytest.fixture
def pg_sessionmaker(pg_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=pg_engine, autocommit=False, autoflush=False)


@pytest.fixture
def upload_dir(tmp_path: Path) -> Path:
    path = tmp_path / "uploads"
    path.mkdir()
    return path


@pytest.fixture
def pg_client(
    pg_sessionmaker: sessionmaker[Session], upload_dir: Path
) -> Generator[TestClient, None, None]:
    """App client with a fresh PostgreSQL session per request, as in production."""
    storage = LocalStorage(upload_dir)

    def override_get_db() -> Generator[Session, None, None]:
        db = pg_sessionmaker()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with (
        patch("app.api.v1.routes.datasets.get_storage", return_value=storage),
        patch("app.api.v1.routes.analyses.get_storage", return_value=storage),
        TestClient(app) as client,
    ):
        yield client
    app.dependency_overrides.clear()
