"""Shared engine lifecycle, pool settings and pool-exhaustion responses."""

import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine as real_create_engine
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import database
from app.api.v1.router import api_router
from app.config import Settings
from app.main import app

UNREACHABLE = "postgresql+psycopg2://u:secret-pw@127.0.0.1:1/none"


@pytest.fixture(autouse=True)
def _fresh_engine(monkeypatch):
    """No engine before or after a test; settings point at a closed port."""
    database.dispose_engine()
    settings = Settings(_env_file=None, database_url=UNREACHABLE)
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    yield
    database.dispose_engine()


def test_engine_is_lazy_and_single():
    assert database._engine is None
    engine = database.get_engine()
    assert database.get_engine() is engine
    assert engine.pool.checkedout() == 0  # creating it does not connect


def test_creation_is_thread_safe(monkeypatch):
    created = []

    def slow_create(*args, **kwargs):
        time.sleep(0.05)
        created.append(real_create_engine(*args, **kwargs))
        return created[-1]

    monkeypatch.setattr(database, "create_engine", slow_create)
    barrier = threading.Barrier(16)

    def use(n: int):
        barrier.wait()
        return database.get_engine() if n % 2 else database.get_session_factory().kw["bind"]

    with ThreadPoolExecutor(16) as pool:
        engines = set(pool.map(use, range(16)))
    assert len(created) == 1
    assert engines == {created[0]}


def test_session_factory_is_shared_and_bound_to_the_engine():
    factory = database.get_session_factory()
    assert database.get_session_factory() is factory
    sessions = [next(database.get_db()) for _ in range(2)]
    assert all(s.get_bind() is database.get_engine() for s in sessions)


def test_pool_uses_the_settings():
    pool = database.get_engine().pool
    assert (pool.size(), pool._max_overflow, pool.timeout()) == (5, 10, 5.0)


def test_dispose_then_recreate():
    first, factory = database.get_engine(), database.get_session_factory()
    database.dispose_engine()
    database.dispose_engine()  # safe to repeat
    assert database.get_engine() is not first
    assert database.get_session_factory() is not factory


def test_repeated_lifespans_dispose_the_engine():
    engines = []
    for _ in range(3):
        with TestClient(app) as client:
            assert client.get("/api/v1/health").status_code == 200
            engines.append(database.get_engine())
        assert database._engine is None
    assert len(set(engines)) == 3


def test_engine_is_disposed_even_if_http_cleanup_fails(monkeypatch):
    def fail() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.main.close_shared_http_client", fail)
    with pytest.raises(RuntimeError, match="boom"), TestClient(app):
        database.get_engine()
    assert database._engine is None


def test_app_starts_while_the_database_is_down(caplog):
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
        response = client.get("/api/v1/health/ready")
        assert response.status_code == 503
        assert response.json()["detail"]["database"] == "unreachable"
    assert "secret-pw" not in caplog.text


def test_readiness_reuses_the_shared_engine(monkeypatch):
    calls = []
    monkeypatch.setattr(
        database, "create_engine", lambda *a, **k: calls.append(1) or real_create_engine(*a, **k)
    )
    with TestClient(app) as client:
        for _ in range(3):
            client.get("/api/v1/health/ready")
    assert len(calls) == 1


def test_pool_timeout_returns_503_with_retry_after():
    def exhausted():
        raise PoolTimeoutError("QueuePool limit of size 5 overflow 10 reached")
        yield

    app.dependency_overrides[database.get_db] = exhausted
    try:
        with TestClient(app) as client:
            response = client.get(
                "/api/v1/datasets/00000000-0000-0000-0000-000000000001",
                headers={"Origin": "http://localhost:5173"},
            )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json() == {"detail": "The server is busy. Please retry shortly."}
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


@pytest.mark.parametrize(
    "bad", [{"db_pool_size": 0}, {"db_max_overflow": -1}, {"db_pool_timeout_seconds": 0}]
)
def test_pool_settings_are_validated(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **bad)


def test_handlers_that_use_the_database_are_not_coroutines():
    """An ``async def`` one would block the event loop while the pool is busy."""

    def uses_db(dependant) -> bool:
        return any(d.call is database.get_db or uses_db(d) for d in dependant.dependencies)

    found = []

    def walk(routes) -> None:
        for route in routes:
            if hasattr(route, "dependant"):
                if uses_db(route.dependant) or route.path.endswith("/ready"):
                    found.append(route.path)
                    assert not inspect.iscoroutinefunction(route.endpoint), route.path
            else:
                nested = getattr(route, "original_router", None) or route
                walk(getattr(nested, "routes", []))

    walk(api_router.routes)
    assert len(found) == 16  # 6 dataset, 4 analysis, 5 conversation, readiness
