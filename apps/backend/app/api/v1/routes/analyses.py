"""
Analysis API routes (Phase 2, Milestone 5).

POST   /datasets/{dataset_id}/analyses   submit and run an analysis
GET    /datasets/{dataset_id}/analyses   list a dataset's analyses (newest first)
GET    /analyses/{analysis_id}           one analysis with its result
DELETE /analyses/{analysis_id}           delete one analysis

Handlers are plain ``def`` (not ``async def``): they do blocking database,
file and DuckDB work, so FastAPI runs them in its threadpool instead of on
the event loop.

This module only maps service/engine exceptions to HTTP responses.  Every
``detail`` is the exception's ``str()``, which the typed exceptions
guarantee is user-safe; anything else becomes a generic 500.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.schemas.analysis import (
    AnalysisDeleteResponse,
    AnalysisListResponse,
    AnalysisRecordResponse,
    AnalysisRequest,
)
from app.services.analysis import records
from app.services.analysis.exceptions import (
    AnalysisEngineError,
    AnalysisExecutionError,
    AnalysisTimeoutError,
    DatasetFileNotFoundError,
    DatasetLoadError,
    DatasetNotReadyError,
    QueryBuilderError,
    UnsupportedDatasetFormatError,
)
from app.services.storage.local import get_storage

logger = logging.getLogger(__name__)
router = APIRouter(tags=["analyses"])

RECORD_ID_HEADER = "X-Analysis-Record-Id"
RETRY_AFTER_SECONDS = 5
GENERIC_500_DETAIL = "An unexpected error occurred. Please try again later."

# Most specific first.  4xx: the request or the dataset's data is the
# problem; 5xx: the server/engine is.  Codes follow Phase 1 conventions
# (not profiled → 400, stored file missing → 404, unparseable → 422).
_STATUS_BY_EXCEPTION: tuple[tuple[type[Exception], int], ...] = (
    (QueryBuilderError, 400),
    (DatasetNotReadyError, 400),
    (DatasetFileNotFoundError, 404),
    (UnsupportedDatasetFormatError, 422),
    (DatasetLoadError, 422),  # includes NonFiniteValueError and invalid stored profiles
    (AnalysisTimeoutError, 504),
    (AnalysisExecutionError, 500),
)


def status_for(exc: BaseException) -> int | None:
    """HTTP status for a typed, user-safe exception; ``None`` if not one."""
    for exc_type, status in _STATUS_BY_EXCEPTION:
        if isinstance(exc, exc_type):
            return status
    return None


@router.post(
    "/datasets/{dataset_id}/analyses",
    status_code=201,
    response_model=AnalysisRecordResponse,
)
def submit_analysis(
    dataset_id: uuid.UUID,
    request: AnalysisRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> AnalysisRecordResponse:
    try:
        record = records.submit_analysis(
            db, dataset_id, request, storage=get_storage(), settings=get_settings()
        )
    except records.DatasetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except records.AnalysisCapacityError as exc:
        raise HTTPException(
            status_code=503, detail=str(exc), headers={"Retry-After": str(RETRY_AFTER_SECONDS)}
        ) from exc
    except records.AnalysisRecordGoneError as exc:
        raise HTTPException(
            status_code=409, detail=str(exc), headers={RECORD_ID_HEADER: str(exc.record_id)}
        ) from exc
    except records.AnalysisFailedError as exc:
        status = status_for(exc.cause)
        headers = {RECORD_ID_HEADER: str(exc.record_id)}
        if status is None:  # unexpected error or result persistence failure
            raise HTTPException(
                status_code=500, detail=GENERIC_500_DETAIL, headers=headers
            ) from exc
        raise HTTPException(status_code=status, detail=str(exc.cause), headers=headers) from exc
    except records.AnalysisPersistenceError as exc:
        # The record could not be created; nothing ran and nothing was saved.
        raise HTTPException(status_code=500, detail=GENERIC_500_DETAIL) from exc
    except (QueryBuilderError, AnalysisEngineError) as exc:
        # Raised before any record exists: invalid request, dataset not ready,
        # invalid stored profile or unsupported file type.
        raise _mapped(exc) from exc

    response.headers["Location"] = f"/api/v1/analyses/{record.record_id}"
    return record


@router.get("/datasets/{dataset_id}/analyses", response_model=AnalysisListResponse)
def list_analyses(
    dataset_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> AnalysisListResponse:
    try:
        summaries, total = records.list_analyses(db, dataset_id, limit=limit, offset=offset)
    except records.DatasetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return AnalysisListResponse(
        dataset_id=dataset_id, records=summaries, total=total, limit=limit, offset=offset
    )


@router.get("/analyses/{analysis_id}", response_model=AnalysisRecordResponse)
def get_analysis(
    analysis_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> AnalysisRecordResponse:
    try:
        return records.get_analysis(db, analysis_id)
    except records.AnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/analyses/{analysis_id}", response_model=AnalysisDeleteResponse)
def delete_analysis(
    analysis_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> AnalysisDeleteResponse:
    try:
        records.delete_analysis(db, analysis_id)
    except records.AnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return AnalysisDeleteResponse(message="Analysis record deleted.", record_id=analysis_id)


def _mapped(exc: Exception) -> HTTPException:
    status = status_for(exc)
    if status is None:
        logger.error("Unmapped analysis service error: %s", type(exc).__name__)
        return HTTPException(status_code=500, detail=GENERIC_500_DETAIL)
    return HTTPException(status_code=status, detail=str(exc))
