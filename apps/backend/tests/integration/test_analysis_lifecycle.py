"""
Lifecycle, transaction and concurrency tests for analysis submission (M5).

Covers what the API contract tests cannot see directly: status-transition
rules, the execution-slot semaphore, that no DB transaction is open while the
engine runs, and recovery when commits fail or records disappear mid-run.
"""

from __future__ import annotations

import io
import logging
import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.analysis import AnalysisRecord, AnalysisStatus
from app.models.dataset import Dataset
from app.services.analysis import records
from app.services.analysis.dataset_loader import DatasetSnapshot
from tests.integration.conftest import make_csv

CSV = "region,revenue,units\nNorth,10.5,1\nSouth,20.0,2\nNorth,30.0,3\n"
DESCRIBE = {"operation": "describe"}


def _upload(client: TestClient) -> uuid.UUID:
    response = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("s.csv", io.BytesIO(make_csv(CSV)), "text/csv")},
    )
    assert response.status_code == 201
    return uuid.UUID(response.json()["dataset_id"])


def _records(db_engine) -> list[AnalysisRecord]:
    with sessionmaker(bind=db_engine, expire_on_commit=False)() as fresh:
        rows = list(fresh.scalars(select(AnalysisRecord)))
        fresh.expunge_all()
        return rows


@pytest.fixture
def dataset_id(client: TestClient) -> uuid.UUID:
    return _upload(client)


# ---------------------------------------------------------------------------
# Status transitions
# ---------------------------------------------------------------------------


def _record(status: str) -> AnalysisRecord:
    return AnalysisRecord(
        id=uuid.uuid4(), dataset_id=uuid.uuid4(), operation="describe", parameters={}, status=status
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (AnalysisStatus.RUNNING, AnalysisStatus.COMPLETED),
        (AnalysisStatus.RUNNING, AnalysisStatus.FAILED),
        (AnalysisStatus.PENDING, AnalysisStatus.RUNNING),
        (AnalysisStatus.PENDING, AnalysisStatus.FAILED),
    ],
)
def test_allowed_transitions(start: str, end: str) -> None:
    record = _record(start)
    records.transition(record, end)
    assert record.status == end


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (AnalysisStatus.COMPLETED, AnalysisStatus.RUNNING),
        (AnalysisStatus.COMPLETED, AnalysisStatus.FAILED),
        (AnalysisStatus.FAILED, AnalysisStatus.COMPLETED),
        (AnalysisStatus.FAILED, AnalysisStatus.RUNNING),
        (AnalysisStatus.RUNNING, AnalysisStatus.PENDING),
        (AnalysisStatus.RUNNING, AnalysisStatus.RUNNING),
        (AnalysisStatus.PENDING, AnalysisStatus.COMPLETED),
    ],
)
def test_disallowed_transitions(start: str, end: str) -> None:
    record = _record(start)
    with pytest.raises(records.InvalidStatusTransitionError):
        records.transition(record, end)
    assert record.status == start


def test_no_handled_path_leaves_running_records(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)  # success

    def _boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(records, "execute_analysis", _boom)
    client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)  # failure
    statuses = sorted(r.status for r in _records(db_engine))
    assert statuses == [AnalysisStatus.COMPLETED, AnalysisStatus.FAILED]


# ---------------------------------------------------------------------------
# Execution slots (BoundedSemaphore)
# ---------------------------------------------------------------------------


def test_slots_acquire_reject_release_reacquire() -> None:
    slots = records.AnalysisSlots(2)
    with (
        slots.acquire(),
        slots.acquire(),
        pytest.raises(records.AnalysisCapacityError),
        slots.acquire(),
    ):
        pass  # third concurrent acquisition is rejected immediately
    # Both released: two more acquisitions succeed.
    with slots.acquire(), slots.acquire():
        pass


def test_slot_released_after_exception_in_block() -> None:
    slots = records.AnalysisSlots(1)
    with pytest.raises(ValueError), slots.acquire():
        raise ValueError("engine failure")
    with slots.acquire():  # would raise AnalysisCapacityError if leaked
        pass


def test_rejected_acquisition_does_not_release_a_slot() -> None:
    """A rejected request must not 'give back' a slot it never took."""
    slots = records.AnalysisSlots(1)
    with slots.acquire():
        for _ in range(3):
            with pytest.raises(records.AnalysisCapacityError), slots.acquire():
                pass
        # Still exactly one slot held: another acquisition is still rejected.
        with pytest.raises(records.AnalysisCapacityError), slots.acquire():
            pass


def test_slots_are_thread_safe_under_contention() -> None:
    slots = records.AnalysisSlots(2)
    inside = 0
    peak = 0
    rejected = 0
    lock = threading.Lock()
    gate = threading.Barrier(8)

    def worker() -> None:
        nonlocal inside, peak, rejected
        gate.wait()
        try:
            with slots.acquire():
                with lock:
                    inside += 1
                    peak = max(peak, inside)
                threading.Event().wait(0.05)
                with lock:
                    inside -= 1
        except records.AnalysisCapacityError:
            with lock:
                rejected += 1

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak <= 2
    assert rejected >= 1
    with slots.acquire(), slots.acquire():  # all released afterwards
        pass


def test_slots_resized_from_settings() -> None:
    from app.config import Settings

    a = records.get_analysis_slots(Settings(max_concurrent_analyses=3))
    assert a.capacity == 3
    assert records.get_analysis_slots(Settings(max_concurrent_analyses=3)) is a
    assert records.get_analysis_slots(Settings(max_concurrent_analyses=1)).capacity == 1


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


def test_no_transaction_open_during_execution(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, monkeypatch
) -> None:
    observed: dict[str, object] = {}
    real = records.execute_analysis

    def _spy(request, dataset, **kwargs):
        observed["in_transaction"] = db_session.in_transaction()
        observed["dataset_type"] = type(dataset)
        return real(request, dataset, **kwargs)

    monkeypatch.setattr(records, "execute_analysis", _spy)
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert response.status_code == 201
    assert observed["in_transaction"] is False
    # Execution sees an immutable snapshot, not the session-bound ORM row.
    assert observed["dataset_type"] is DatasetSnapshot


def test_snapshot_is_immutable_and_detached(db_session: Session, client, dataset_id) -> None:
    dataset = db_session.get(Dataset, dataset_id)
    snapshot = DatasetSnapshot.from_model(dataset)
    with pytest.raises(AttributeError):
        snapshot.status = "FAILED"  # type: ignore[misc]
    dataset.profile_summary["columns"].clear()  # mutate the ORM JSON in place
    assert snapshot.profile_summary["columns"]  # snapshot holds its own copy
    db_session.rollback()


def test_running_record_committed_before_execution(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    """While the engine runs, the record is visible to other sessions as 'running'."""
    seen: list[str] = []
    real = records.execute_analysis

    def _spy(request, dataset, **kwargs):
        seen.extend(r.status for r in _records(db_engine))
        return real(request, dataset, **kwargs)

    monkeypatch.setattr(records, "execute_analysis", _spy)
    client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert seen == [AnalysisStatus.RUNNING]


class _FailingCommits:
    """Make selected Session.commit calls (1-based) raise an OperationalError."""

    def __init__(self, session: Session, fail_on: set[int]) -> None:
        self.calls = 0
        self.fail_on = fail_on
        self._real = session.commit

    def __call__(self) -> None:
        from sqlalchemy.exc import OperationalError

        self.calls += 1
        if self.calls in self.fail_on:
            raise OperationalError("COMMIT", {}, Exception("simulated database failure"))
        self._real()


def test_result_commit_failure_marks_record_failed(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, db_engine, monkeypatch
) -> None:
    # Commit 1 creates the running record; commit 2 stores the result (fails);
    # the recovery commit marks the record failed.
    failing = _FailingCommits(db_session, fail_on={2})
    monkeypatch.setattr(db_session, "commit", failing)
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)

    assert response.status_code == 500
    assert response.json()["detail"] == "An unexpected error occurred. Please try again later."
    assert "simulated" not in response.text
    [record] = _records(db_engine)
    assert str(record.id) == response.headers["x-analysis-record-id"]
    assert record.status == AnalysisStatus.FAILED
    assert record.result is None  # no partially persisted result
    assert record.error_message == records.PERSISTENCE_FAILURE_MESSAGE


def test_unrecoverable_commit_failure_is_logged_and_leaves_running(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, db_engine, monkeypatch, caplog
) -> None:
    """Documented limitation: if the DB rejects both the result and the failure
    update, the record stays 'running' (no startup reconciliation yet)."""
    failing = _FailingCommits(db_session, fail_on={2, 3})
    monkeypatch.setattr(db_session, "commit", failing)
    with caplog.at_level(logging.ERROR, logger="app.services.analysis.records"):
        response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert response.status_code == 500
    [record] = _records(db_engine)
    assert record.status == AnalysisStatus.RUNNING
    assert record.result is None
    assert any("may remain running" in m and str(record.id) in m for m in caplog.messages)


def test_record_creation_commit_failure_creates_nothing(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, db_engine, monkeypatch
) -> None:
    failing = _FailingCommits(db_session, fail_on={1})
    monkeypatch.setattr(db_session, "commit", failing)
    ran = []
    monkeypatch.setattr(records, "execute_analysis", lambda *a, **k: ran.append(1))
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert response.status_code == 500
    assert "x-analysis-record-id" not in response.headers
    assert _records(db_engine) == []
    assert ran == []  # never executed without a record


def test_slot_released_after_database_failure(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, monkeypatch
) -> None:
    from app.config import Settings

    settings = Settings(max_concurrent_analyses=1)
    monkeypatch.setattr("app.api.v1.routes.analyses.get_settings", lambda: settings)
    failing = _FailingCommits(db_session, fail_on={1})
    monkeypatch.setattr(db_session, "commit", failing)
    assert client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE).status_code == 500
    monkeypatch.setattr(db_session, "commit", failing._real)
    assert client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE).status_code == 201


# ---------------------------------------------------------------------------
# Records / datasets disappearing mid-run
# ---------------------------------------------------------------------------


def test_record_deleted_during_execution_is_409(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    real = records.execute_analysis

    def _delete_then_run(request, dataset, **kwargs):
        with sessionmaker(bind=db_engine)() as other:
            other.query(AnalysisRecord).delete()
            other.commit()
        return real(request, dataset, **kwargs)

    monkeypatch.setattr(records, "execute_analysis", _delete_then_run)
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert response.status_code == 409
    assert response.json()["detail"] == "The analysis was deleted before it completed."
    assert _records(db_engine) == []


def test_dataset_deleted_during_execution_is_409_without_orphans(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    real = records.execute_analysis

    def _delete_dataset_then_run(request, dataset, **kwargs):
        with sessionmaker(bind=db_engine)() as other:
            other.delete(other.get(Dataset, dataset_id))
            other.commit()
        return real(request, dataset, **kwargs)  # file still exists; data already read

    monkeypatch.setattr(records, "execute_analysis", _delete_dataset_then_run)
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert response.status_code == 409
    with sessionmaker(bind=db_engine)() as fresh:
        assert fresh.scalar(select(func.count()).select_from(AnalysisRecord)) == 0


def test_dataset_deleted_before_record_insert_is_404(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    real_validate = records.validate_analysis_request

    def _delete_dataset_then_validate(request, profile, **kwargs):
        with sessionmaker(bind=db_engine)() as other:
            other.delete(other.get(Dataset, dataset_id))
            other.commit()
        return real_validate(request, profile, **kwargs)

    monkeypatch.setattr(records, "validate_analysis_request", _delete_dataset_then_validate)
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=DESCRIBE)
    assert response.status_code == 404
    assert "x-analysis-record-id" not in response.headers
    assert _records(db_engine) == []
