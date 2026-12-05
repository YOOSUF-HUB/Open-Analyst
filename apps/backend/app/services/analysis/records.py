"""
Analysis record orchestration (Phase 2, Milestone 5).

Connects the HTTP layer to the M4 engine and the ``AnalysisRecord`` table.
It adds no analytical logic: readiness checks, request validation and
execution are the existing loader/engine functions.

Submit lifecycle
----------------
1. TX-A (short): load the dataset, check readiness (``require_analysable``)
   and validate the request (``validate_analysis_request``).  Failures here
   create **no** record.
2. Acquire an execution slot (process-wide ``BoundedSemaphore``).  If none
   is free, ``AnalysisCapacityError`` — again no record.
3. Insert the record as ``running`` and COMMIT.  An immutable
   ``DatasetSnapshot`` taken before the commit is all execution uses; no ORM
   object is touched afterwards, so **no transaction is open while the file
   is read and DuckDB runs**.
4. Execute via ``execute_analysis``.
5. TX-B (short): reload the record, move it to ``completed`` (with the
   result) or ``failed`` (with a user-safe message), COMMIT.
6. Release the slot (always, in ``finally``).

Every handled path ends in ``completed`` or ``failed``.  Only a process crash,
or the database failing while recording the failure, can leave a record
``running``; that case is logged with the record id (startup reconciliation
is deliberately deferred).
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.analysis import AnalysisRecord, AnalysisStatus
from app.models.dataset import Dataset
from app.schemas.analysis import (
    AnalysisRecordResponse,
    AnalysisRecordSummary,
    AnalysisResult,
)
from app.services.analysis.dataset_loader import DatasetSnapshot, require_analysable
from app.services.analysis.engine import (
    AnalysisRequestModel,
    execute_analysis,
    validate_analysis_request,
)
from app.services.analysis.exceptions import AnalysisEngineError, QueryBuilderError
from app.services.storage.base import StorageBackend

logger = logging.getLogger(__name__)

GENERIC_FAILURE_MESSAGE = "An unexpected error occurred while running the analysis."
PERSISTENCE_FAILURE_MESSAGE = "The analysis result could not be saved."


# ---------------------------------------------------------------------------
# Service exceptions (mapped to HTTP by the route module)
# ---------------------------------------------------------------------------


class AnalysisServiceError(Exception):
    """Base for orchestration errors; ``str(exc)`` is user-safe."""


class DatasetNotFoundError(AnalysisServiceError):
    def __init__(self, dataset_id: uuid.UUID) -> None:
        super().__init__(f"Dataset {dataset_id} not found.")


class AnalysisNotFoundError(AnalysisServiceError):
    def __init__(self, record_id: uuid.UUID) -> None:
        super().__init__(f"Analysis {record_id} not found.")


class AnalysisCapacityError(AnalysisServiceError):
    """All execution slots are busy; the request was not started."""


class AnalysisRecordGoneError(AnalysisServiceError):
    """The record (or its dataset) was deleted while the analysis was running."""

    def __init__(self, record_id: uuid.UUID) -> None:
        self.record_id = record_id
        super().__init__("The analysis was deleted before it completed.")


class AnalysisPersistenceError(AnalysisServiceError):
    """The result was computed but could not be saved."""


class InvalidStatusTransitionError(RuntimeError):
    """Programming error: a record was moved along a disallowed status edge."""


class AnalysisFailedError(AnalysisServiceError):
    """Execution failed after a record was created.

    ``cause`` is the underlying error (typed engine errors carry a user-safe
    message); ``record_id`` identifies the persisted record.
    """

    def __init__(self, record_id: uuid.UUID, cause: BaseException) -> None:
        self.record_id = record_id
        self.cause = cause
        super().__init__(str(cause))


# ---------------------------------------------------------------------------
# Concurrency limit
# ---------------------------------------------------------------------------


class AnalysisSlots:
    """Non-blocking, process-wide cap on concurrently executing analyses."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._semaphore = threading.BoundedSemaphore(capacity)

    @contextmanager
    def acquire(self) -> Iterator[None]:
        if not self._semaphore.acquire(blocking=False):
            raise AnalysisCapacityError(
                "The server is already running the maximum number of analyses. "
                "Please retry shortly."
            )
        try:
            yield
        finally:
            self._semaphore.release()


_slots: AnalysisSlots | None = None
_slots_lock = threading.Lock()


def get_analysis_slots(settings: Settings) -> AnalysisSlots:
    """Return the process-wide slots, sized from ``max_concurrent_analyses``.

    Rebuilt only if the configured capacity changes (settings are cached, so
    in practice that happens only in tests).  A holder of the previous
    instance still releases into that instance.
    """
    global _slots
    with _slots_lock:
        if _slots is None or _slots.capacity != settings.max_concurrent_analyses:
            _slots = AnalysisSlots(settings.max_concurrent_analyses)
        return _slots


# ---------------------------------------------------------------------------
# Status transitions
# ---------------------------------------------------------------------------

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    AnalysisStatus.PENDING: frozenset({AnalysisStatus.RUNNING, AnalysisStatus.FAILED}),
    AnalysisStatus.RUNNING: frozenset({AnalysisStatus.COMPLETED, AnalysisStatus.FAILED}),
    AnalysisStatus.COMPLETED: frozenset(),
    AnalysisStatus.FAILED: frozenset(),
}


def transition(record: AnalysisRecord, new_status: str) -> None:
    """Move *record* to *new_status*, enforcing the allowed lifecycle."""
    allowed = _ALLOWED_TRANSITIONS.get(record.status, frozenset())
    if new_status not in allowed:
        raise InvalidStatusTransitionError(
            f"Analysis status cannot change from {record.status!r} to {new_status!r}."
        )
    record.status = new_status


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    status: str
    result: AnalysisResult | None = None
    error_message: str | None = None


def submit_analysis(
    db: Session,
    dataset_id: uuid.UUID,
    request: AnalysisRequestModel,
    *,
    storage: StorageBackend,
    settings: Settings,
) -> AnalysisRecordResponse:
    """Validate, record, execute and persist one analysis (see module docstring)."""
    # --- TX-A: read + validate (no record yet) ---------------------------
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:
        raise DatasetNotFoundError(dataset_id)
    profile = require_analysable(dataset)  # AnalysisEngineError → no record
    validate_analysis_request(request, profile, settings=settings)  # QueryBuilderError
    snapshot = DatasetSnapshot.from_model(dataset)

    with get_analysis_slots(settings).acquire():  # AnalysisCapacityError → no record
        record_id = _create_running_record(db, snapshot.id, request)

        # --- Execution: no DB transaction open ----------------------------
        try:
            result = execute_analysis(request, snapshot, storage=storage, settings=settings)
        except (AnalysisEngineError, QueryBuilderError) as exc:
            logger.info(
                "Analysis %s failed: %s", record_id, type(exc).__name__
            )  # message may name columns; class is enough for logs
            _finish_failed(db, record_id, str(exc))
            raise AnalysisFailedError(record_id, exc) from exc
        except Exception as exc:
            logger.exception("Analysis %s failed unexpectedly", record_id)
            _finish_failed(db, record_id, GENERIC_FAILURE_MESSAGE)
            raise AnalysisFailedError(record_id, exc) from exc

        # --- TX-B: persist the result ------------------------------------
        return _finish_completed(db, record_id, result)


def _create_running_record(
    db: Session, dataset_id: uuid.UUID, request: AnalysisRequestModel
) -> uuid.UUID:
    record_id = uuid.uuid4()
    db.add(
        AnalysisRecord(
            id=record_id,
            dataset_id=dataset_id,
            operation=request.operation,
            parameters=request.model_dump(mode="json"),
            status=AnalysisStatus.RUNNING,
            # Set here (microsecond precision on every backend) so history
            # ordering is exact; the DB default remains for other writers.
            created_at=datetime.now(UTC),
        )
    )
    try:
        db.commit()
    except IntegrityError as exc:
        # The dataset was deleted between the readiness check and the insert.
        db.rollback()
        raise DatasetNotFoundError(dataset_id) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        logger.exception("Could not create analysis record for dataset %s", dataset_id)
        raise AnalysisPersistenceError("The analysis could not be started.") from exc
    # record_id is a local value: reading the (now expired) ORM object here
    # would silently open a new transaction for the duration of execution.
    return record_id


def _finish_completed(
    db: Session, record_id: uuid.UUID, result: AnalysisResult
) -> AnalysisRecordResponse:
    try:
        return _apply_outcome(db, record_id, _Outcome(AnalysisStatus.COMPLETED, result=result))
    except AnalysisRecordGoneError:
        raise
    except Exception as exc:
        logger.exception("Could not persist result of analysis %s", record_id)
        _finish_failed(db, record_id, PERSISTENCE_FAILURE_MESSAGE)
        raise AnalysisFailedError(
            record_id, AnalysisPersistenceError(PERSISTENCE_FAILURE_MESSAGE)
        ) from exc


def _finish_failed(db: Session, record_id: uuid.UUID, message: str) -> None:
    try:
        _apply_outcome(db, record_id, _Outcome(AnalysisStatus.FAILED, error_message=message))
    except AnalysisRecordGoneError:
        raise
    except Exception:
        # Nothing more can be done in-process; the record may remain
        # 'running' (documented limitation — no startup reconciliation yet).
        logger.exception("Could not mark analysis %s as failed; it may remain running", record_id)


def _apply_outcome(db: Session, record_id: uuid.UUID, outcome: _Outcome) -> AnalysisRecordResponse:
    """One short transaction: reload, transition, store, commit."""
    db.rollback()  # discard any failed/half-done state from an earlier attempt
    try:
        record = db.get(AnalysisRecord, record_id)
        if record is None:
            db.rollback()
            raise AnalysisRecordGoneError(record_id)
        transition(record, outcome.status)
        if outcome.status == AnalysisStatus.COMPLETED:
            if outcome.result is None:
                raise InvalidStatusTransitionError("A completed analysis requires a result.")
            record.result = outcome.result.model_dump(mode="json")
            record.error_message = None
            record.completed_at = datetime.now(UTC)
        else:
            record.result = None
            record.error_message = outcome.error_message
        db.commit()
        db.refresh(record)
        response = to_response(record)
        db.commit()  # end the refresh's read transaction
        return response
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------------------
# Read / delete
# ---------------------------------------------------------------------------


def list_analyses(
    db: Session, dataset_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[AnalysisRecordSummary], int]:
    """Newest-first page of a dataset's records, without result payloads."""
    if db.scalar(select(Dataset.id).where(Dataset.id == dataset_id)) is None:
        raise DatasetNotFoundError(dataset_id)

    total = db.scalar(
        select(func.count())
        .select_from(AnalysisRecord)
        .where(AnalysisRecord.dataset_id == dataset_id)
    )
    rows = db.execute(
        select(
            AnalysisRecord.id,
            AnalysisRecord.operation,
            AnalysisRecord.status,
            AnalysisRecord.error_message,
            AnalysisRecord.created_at,
            AnalysisRecord.completed_at,
        )
        .where(AnalysisRecord.dataset_id == dataset_id)
        .order_by(AnalysisRecord.created_at.desc(), AnalysisRecord.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    summaries = [
        AnalysisRecordSummary(
            record_id=row.id,
            operation=row.operation,
            status=row.status,
            error_message=row.error_message,
            created_at=row.created_at,
            completed_at=row.completed_at,
        )
        for row in rows
    ]
    return summaries, int(total or 0)


def get_analysis(db: Session, record_id: uuid.UUID) -> AnalysisRecordResponse:
    record = db.get(AnalysisRecord, record_id)
    if record is None:
        raise AnalysisNotFoundError(record_id)
    return to_response(record)


def delete_analysis(db: Session, record_id: uuid.UUID) -> None:
    record = db.get(AnalysisRecord, record_id)
    if record is None:
        raise AnalysisNotFoundError(record_id)
    db.delete(record)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise


def to_response(record: AnalysisRecord) -> AnalysisRecordResponse:
    return AnalysisRecordResponse(
        record_id=record.id,
        dataset_id=record.dataset_id,
        operation=record.operation,  # type: ignore[arg-type]
        parameters=record.parameters,
        status=record.status,  # type: ignore[arg-type]
        result=AnalysisResult.model_validate(record.result) if record.result else None,
        error_message=record.error_message,
        created_at=record.created_at,
        updated_at=record.updated_at,
        completed_at=record.completed_at,
    )
