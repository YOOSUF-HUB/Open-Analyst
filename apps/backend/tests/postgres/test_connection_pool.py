"""
The application's own engine against PostgreSQL: pool limits, leaks,
exhaustion, and no event-loop blocking (design F1 and F4).
"""

import io
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, make_url, text

from app import database
from app.config import Settings
from app.main import app
from app.services.storage.local import LocalStorage
from tests.integration.conftest import make_xlsx

pytestmark = pytest.mark.postgres

POOL_SIZE, OVERFLOW, TIMEOUT = 2, 1, 1.0
LIMIT = POOL_SIZE + OVERFLOW
APP_NAME = "oa_pool_test"


@pytest.fixture
def app_engine(pg_engine: Engine, pg_url: str, monkeypatch) -> Iterator[Engine]:
    """The shared engine, with a small pool, on the migrated test database."""
    url = make_url(pg_url).update_query_dict({"application_name": APP_NAME})
    settings = Settings(
        _env_file=None,
        database_url=url.render_as_string(hide_password=False),
        db_pool_size=POOL_SIZE,
        db_max_overflow=OVERFLOW,
        db_pool_timeout_seconds=TIMEOUT,
    )
    database.dispose_engine()
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    yield database.get_engine()
    database.dispose_engine()


@pytest.fixture
def client(app_engine: Engine, upload_dir: Path) -> Iterator[TestClient]:
    """No ``get_db`` override: requests use the real pool and one event loop."""
    storage = LocalStorage(upload_dir)
    with (
        patch("app.api.v1.routes.datasets.get_storage", return_value=storage),
        patch("app.api.v1.routes.analyses.get_storage", return_value=storage),
        TestClient(app) as c,
    ):
        yield c


def _server_connections(pg_engine: Engine) -> int:
    with pg_engine.connect() as conn:
        return conn.scalar(
            text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :n"),
            {"n": APP_NAME},
        )


def _upload(client: TestClient, name: str = "s.csv", data: bytes = b"a,b\n1,2\n3,4\n"):
    return client.post("/api/v1/datasets/upload", files={"file": (name, io.BytesIO(data))})


def _hold_all(engine: Engine) -> ExitStack:
    stack = ExitStack()
    for _ in range(LIMIT):
        stack.enter_context(engine.connect())
    return stack


def test_sequential_sessions_reuse_connections(app_engine: Engine, pg_engine: Engine) -> None:
    """Before M3.2 every request built its own pool: 200 uses, 19 connections."""
    peak = 0
    for _ in range(200):
        for db in database.get_db():
            db.execute(text("SELECT 1"))
        assert database.check_db_connection()
        peak = max(peak, app_engine.pool.checkedin())
    assert peak == 1
    assert _server_connections(pg_engine) == 1
    assert app_engine.pool.checkedout() == 0


def test_dispose_closes_the_server_connections(app_engine: Engine, pg_engine: Engine) -> None:
    assert database.check_db_connection()
    database.dispose_engine()
    deadline = time.monotonic() + 5
    while _server_connections(pg_engine) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _server_connections(pg_engine) == 0


def test_connections_stay_within_the_limit_under_load(
    client: TestClient, app_engine: Engine, pg_engine: Engine
) -> None:
    dataset_id = _upload(client).json()["dataset_id"]
    base = f"/api/v1/datasets/{dataset_id}"
    paths = [base, f"{base}/profile", f"{base}/preview", f"{base}/analyses", "/api/v1/health/ready"]
    open_connections = []
    event.listen(
        app_engine,
        "checkout",
        lambda *_: open_connections.append(app_engine.pool.checkedout()),
    )
    with ThreadPoolExecutor(30) as pool:
        responses = list(pool.map(lambda n: client.get(paths[n % 5]), range(150)))
    assert {r.status_code for r in responses} == {200}
    assert max(open_connections) <= LIMIT
    assert _server_connections(pg_engine) <= LIMIT
    assert app_engine.pool.checkedout() == 0


def test_exhausted_pool_returns_503_and_recovers(client: TestClient, app_engine: Engine) -> None:
    dataset_id = _upload(client).json()["dataset_id"]
    with _hold_all(app_engine):
        started = time.monotonic()
        for path in (f"/api/v1/datasets/{dataset_id}", f"/api/v1/datasets/{dataset_id}/analyses"):
            response = client.get(path)
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "5"
            assert response.json() == {"detail": "The server is busy. Please retry shortly."}
        assert time.monotonic() - started < 2 * TIMEOUT + 2
    assert client.get(f"/api/v1/datasets/{dataset_id}").status_code == 200


def test_conversation_endpoints_return_503_when_the_pool_is_exhausted(
    client: TestClient, app_engine: Engine
) -> None:
    dataset_id = _upload(client).json()["dataset_id"]
    created = client.post(f"/api/v1/datasets/{dataset_id}/conversations")
    conversation_id = created.json()["conversation_id"]
    calls = (
        ("POST", f"/api/v1/datasets/{dataset_id}/conversations"),
        ("GET", f"/api/v1/datasets/{dataset_id}/conversations"),
        ("GET", f"/api/v1/conversations/{conversation_id}"),
        ("GET", f"/api/v1/conversations/{conversation_id}/messages"),
        ("DELETE", f"/api/v1/conversations/{conversation_id}"),
    )
    with _hold_all(app_engine):
        for method, path in calls:
            response = client.request(method, path)
            assert response.status_code == 503, (method, path)
            assert response.headers["Retry-After"] == "5"
            assert response.json() == {"detail": "The server is busy. Please retry shortly."}
    # Nothing was changed while the pool was exhausted, and it recovers.
    listed = client.get(f"/api/v1/datasets/{dataset_id}/conversations").json()
    assert [c["conversation_id"] for c in listed["conversations"]] == [conversation_id]
    assert client.delete(f"/api/v1/conversations/{conversation_id}").status_code == 200


def test_waiting_dataset_request_does_not_block_the_event_loop(
    client: TestClient, app_engine: Engine
) -> None:
    """Regression test for F4: an ``async def`` handler stalled every request."""
    dataset_id = _upload(client).json()["dataset_id"]
    with ThreadPoolExecutor(4) as pool:
        with _hold_all(app_engine):
            waiting = [
                pool.submit(client.get, f"/api/v1/datasets/{dataset_id}"),
                pool.submit(client.get, "/api/v1/health/ready"),
            ]
            time.sleep(0.2)
            for _ in range(5):
                started = time.monotonic()
                assert client.get("/api/v1/health").status_code == 200
                assert time.monotonic() - started < TIMEOUT / 4
            assert not any(f.done() for f in waiting)
        # Connections are free again before the timeout: both requests succeed.
        assert [f.result(timeout=5).status_code for f in waiting] == [200, 200]


@pytest.mark.parametrize(
    ("name", "data", "status"),
    [
        ("s.csv", b"a,b\n1,2\n3,4\n", "PROFILED"),
        ("one.xlsx", make_xlsx(), "PROFILED"),
        ("two.xlsx", make_xlsx({"A": [["x"], [1]], "B": [["y"], [2]]}), "NEEDS_SHEET_SELECTION"),
    ],
)
def test_upload_needs_only_one_checkout(
    client: TestClient, app_engine: Engine, name: str, data: bytes, status: str
) -> None:
    """A second checkout after the commit could time out and make a saved
    upload look failed (and delete its file)."""
    checkouts = []
    event.listen(app_engine, "checkout", lambda *_: checkouts.append(1))
    response = _upload(client, name, data)
    assert response.status_code == 201
    assert len(checkouts) == 1
    body = response.json()
    stored = client.get(f"/api/v1/datasets/{body['dataset_id']}").json()
    assert body["status"] == stored["status"] == status
    assert body["created_at"] == stored["created_at"]


def test_upload_during_exhaustion_leaves_no_file(
    client: TestClient, app_engine: Engine, upload_dir: Path
) -> None:
    with _hold_all(app_engine):
        assert _upload(client).status_code == 503
    assert [p for p in upload_dir.rglob("*") if p.is_file()] == []
