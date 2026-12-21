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

Assistant analyses (Phase 3, M3.3)
----------------------------------
With ``provenance`` the same steps run for one step of a conversation's plan.
The record and its tool invocation are then created together and closed
together, under the conversation locks (``conversation/locking.py``), and
nothing is written once the turn has ended.  A record left ``running`` is
closed when its turn is finalised or recovered.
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
from app.services.conversation.errors import ConversationNotFoundError, TurnNotActiveError
from app.services.conversation.locking import lock_conversation, lock_running_turn, transaction
from app.services.conversation.plans import (
    AnalysisProvenance,
    begin_step,
    finish_step,
    step_error_code,
)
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
    # Stored on the tool invocation only.
    error_code: str = "execution_failed"


def submit_analysis(
    db: Session,
    dataset_id: uuid.UUID,
    request: AnalysisRequestModel,
    *,
    storage: StorageBackend,
    settings: Settings,
    provenance: AnalysisProvenance | None = None,
) -> AnalysisRecordResponse:
    """Validate, record, execute and persist one analysis (see module docstring).

    With ``provenance``, also raises the conversation errors of ``begin_step``
    (nothing was started) and ``TurnNotActiveError`` if the turn ended while the
    analysis was running (its result is discarded).
    """
    # --- TX-A: read + validate (no record yet) ---------------------------
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:
        raise DatasetNotFoundError(dataset_id)
    profile = require_analysable(dataset)  # AnalysisEngineError → no record
    validate_analysis_request(request, profile, settings=settings)  # QueryBuilderError
    snapshot = DatasetSnapshot.from_model(dataset)

    with get_analysis_slots(settings).acquire():  # AnalysisCapacityError → no record
        record_id = _create_running_record(db, snapshot.id, request, provenance)

        # --- Execution: no DB transaction open ----------------------------
        try:
            result = execute_analysis(request, snapshot, storage=storage, settings=settings)
        except (AnalysisEngineError, QueryBuilderError) as exc:
            logger.info(
                "Analysis %s failed: %s", record_id, type(exc).__name__
            )  # message may name columns; class is enough for logs
            _finish_failed(db, record_id, str(exc), step_error_code(exc), provenance)
            raise AnalysisFailedError(record_id, exc) from exc
        except Exception as exc:
            logger.exception("Analysis %s failed unexpectedly", record_id)
            _finish_failed(db, record_id, GENERIC_FAILURE_MESSAGE, step_error_code(exc), provenance)
            raise AnalysisFailedError(record_id, exc) from exc

        # --- TX-B: persist the result ------------------------------------
        return _finish_completed(db, record_id, result, provenance)


def _create_running_record(
    db: Session,
    dataset_id: uuid.UUID,
    request: AnalysisRequestModel,
    provenance: AnalysisProvenance | None,
) -> uuid.UUID:
    record_id = uuid.uuid4()
    if provenance is not None:
        try:
            begin_step(
                db,
                provenance,
                record_id=record_id,
                dataset_id=dataset_id,
                arguments=request.model_dump(mode="json"),
                created_at=datetime.now(UTC),
            )
        except SQLAlchemyError as exc:
            logger.exception("Could not create analysis record for dataset %s", dataset_id)
            raise AnalysisPersistenceError("The analysis could not be started.") from exc
        return record_id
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
    db: Session,
    record_id: uuid.UUID,
    result: AnalysisResult,
    provenance: AnalysisProvenance | None,
) -> AnalysisRecordResponse:
    try:
        return _apply_outcome(
            db, record_id, _Outcome(AnalysisStatus.COMPLETED, result=result), provenance
        )
    except (AnalysisRecordGoneError, TurnNotActiveError):
        raise
    except Exception as exc:
        logger.exception("Could not persist result of analysis %s", record_id)
        _finish_failed(db, record_id, PERSISTENCE_FAILURE_MESSAGE, "persistence_failed", provenance)
        raise AnalysisFailedError(
            record_id, AnalysisPersistenceError(PERSISTENCE_FAILURE_MESSAGE)
        ) from exc


def _finish_failed(
    db: Session,
    record_id: uuid.UUID,
    message: str,
    error_code: str,
    provenance: AnalysisProvenance | None,
) -> None:
    outcome = _Outcome(AnalysisStatus.FAILED, error_message=message, error_code=error_code)
    try:
        _apply_outcome(db, record_id, outcome, provenance)
    except (AnalysisRecordGoneError, TurnNotActiveError):
        raise
    except Exception:
        # Nothing more can be done in-process; the record may remain
        # 'running' (documented limitation — no startup reconciliation yet).
        logger.exception("Could not mark analysis %s as failed; it may remain running", record_id)


def _apply_outcome(
    db: Session,
    record_id: uuid.UUID,
    outcome: _Outcome,
    provenance: AnalysisProvenance | None,
) -> AnalysisRecordResponse:
    """One short transaction: reload, transition, store, commit."""
    if provenance is not None:
        return _apply_step_outcome(db, record_id, outcome, provenance)
    db.rollback()  # discard any failed/half-done state from an earlier attempt
    try:
        record = db.get(AnalysisRecord, record_id)
        if record is None:
            db.rollback()
            raise AnalysisRecordGoneError(record_id)
        _store_outcome(record, outcome)
        db.commit()
        db.refresh(record)
        response = to_response(record)
        db.commit()  # end the refresh's read transaction
        return response
    except Exception:
        db.rollback()
        raise


def _store_outcome(record: AnalysisRecord, outcome: _Outcome) -> None:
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


def _apply_step_outcome(
    db: Session, record_id: uuid.UUID, outcome: _Outcome, provenance: AnalysisProvenance
) -> AnalysisRecordResponse:
    """As ``_apply_outcome``, closing the record and its invocation together."""
    db.rollback()
    try:
        with transaction(db):
            _, turn = lock_running_turn(db, provenance.turn)
            record = _lock_record(db, record_id)
            if record is None:
                error = ("record_deleted", "The analysis was deleted before it completed.")
                finish_step(db, provenance, turn, error=error)
            else:
                _store_outcome(record, outcome)
                db.flush()
                failed = outcome.status == AnalysisStatus.FAILED
                error = (outcome.error_code, outcome.error_message or "") if failed else None
                finish_step(db, provenance, turn, error=error)
                return to_response(record)
    except ConversationNotFoundError as exc:
        raise AnalysisRecordGoneError(record_id) from exc
    raise AnalysisRecordGoneError(record_id)


def _lock_record(db: Session, record_id: uuid.UUID) -> AnalysisRecord | None:
    return db.scalar(
        select(AnalysisRecord)
        .where(AnalysisRecord.id == record_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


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
            AnalysisRecord.origin,
            AnalysisRecord.conversation_id,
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
            origin=row.origin,
            conversation_id=row.conversation_id,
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
    if record.conversation_id is not None:
        _delete_assistant_analysis(db, record_id, record.conversation_id)
        return
    db.delete(record)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise


def _delete_assistant_analysis(
    db: Session, record_id: uuid.UUID, conversation_id: uuid.UUID
) -> None:
    """The cascade also clears the invocation's link, so use the lock order."""
    try:
        with transaction(db):
            lock_conversation(db, conversation_id)
            record = _lock_record(db, record_id)
            if record is None:
                raise AnalysisNotFoundError(record_id)
            db.delete(record)
    except ConversationNotFoundError as exc:
        raise AnalysisNotFoundError(record_id) from exc


def to_response(record: AnalysisRecord) -> AnalysisRecordResponse:
    return AnalysisRecordResponse(
        record_id=record.id,
        dataset_id=record.dataset_id,
        origin=record.origin,  # type: ignore[arg-type]
        conversation_id=record.conversation_id,
        operation=record.operation,  # type: ignore[arg-type]
        parameters=record.parameters,
        status=record.status,  # type: ignore[arg-type]
        result=AnalysisResult.model_validate(record.result) if record.result else None,
        error_message=record.error_message,
        created_at=record.created_at,
        updated_at=record.updated_at,
        completed_at=record.completed_at,
    )
