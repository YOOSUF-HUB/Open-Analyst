"""
Load a profiled dataset into a pandas DataFrame ready for DuckDB.

Design
------
- The file location comes only from trusted ``Dataset`` metadata
  (``storage_path`` resolved through the storage backend, which rejects
  anything other than a bare filename).  Analysis requests never carry paths.
- Parsing reuses the Phase 1 readers (``read_csv`` / ``read_excel``) with the
  same limits, so the frame is exactly what was profiled: same delimiter
  sniffing, encoding fallback, column de-duplication and empty-row removal.
- Each column is then coerced to the logical type recorded in the stored
  profile, so DuckDB sees the types the query builder validated against.
- The stored file and the stored profile are only read, never written.

Type coercion
-------------
numeric      → pandas numeric dtype (already numeric from the reader).
               ±Infinity is rejected (``NonFiniteValueError``); NaN is the
               reader's missing-value marker (blank, ``NaN``, ``NA`` …) and
               stays NULL, as it was counted at profiling.
boolean      → kept as bool (Phase 1 only profiles true ``bool`` columns as boolean).
datetime     → ``datetime64``; values that do not parse become NULL.  Offsets are
               normalised to UTC and dropped (DuckDB ``TIMESTAMP``).
categorical/ → string.  The reader left these as raw text, so identifier-like
text           values such as ``"00123"`` keep their leading zeros.

Columns absent from the profile (Phase 1 skips a column whose profiling
failed) are excluded: the query builder cannot reference them, and leaving
them out keeps ``SELECT *`` output to validated columns.

XLSX
----
Loaded via openpyxl from cached cell values (formulas are never evaluated),
using the sheet chosen at profiling time.  Limitations: cell formatting is
lost (e.g. a ZIP code stored as a number has no leading zeros to keep), and
mixed-type text columns are stringified (``7`` → ``"7"``, ``7.0`` → ``"7.0"``).
"""

from __future__ import annotations

import copy
import logging
import uuid
import warnings
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
import pandas as pd

from app.config import Settings, get_settings
from app.models.dataset import Dataset, DatasetStatus
from app.schemas.dataset import ProfileSummary
from app.services.analysis.exceptions import (
    DatasetFileNotFoundError,
    DatasetLoadError,
    DatasetNotReadyError,
    NonFiniteValueError,
    UnsupportedDatasetFormatError,
)
from app.services.ingestion.csv_reader import read_csv
from app.services.ingestion.excel_reader import read_excel
from app.services.storage.base import StorageBackend
from app.services.storage.local import get_storage

logger = logging.getLogger(__name__)

SUPPORTED_FILE_TYPES: frozenset[str] = frozenset({"csv", "xlsx"})


@dataclass(frozen=True)
class LoadedDataset:
    frame: pd.DataFrame
    profile: ProfileSummary


class DatasetSource(Protocol):
    """The ``Dataset`` attributes analysis reads — satisfied by the ORM row or a snapshot."""

    @property
    def id(self) -> uuid.UUID: ...
    @property
    def status(self) -> str: ...
    @property
    def file_type(self) -> str: ...
    @property
    def storage_path(self) -> str: ...
    @property
    def selected_sheet(self) -> str | None: ...
    @property
    def profile_summary(self) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class DatasetSnapshot:
    """Immutable copy of the metadata analysis needs, detached from any DB session.

    Lets callers commit or close their session before the (potentially slow)
    file read and DuckDB execution without touching expired ORM state.
    ``profile_summary`` is deep-copied so later changes to the ORM row's JSON
    cannot leak in.
    """

    id: uuid.UUID
    status: str
    file_type: str
    storage_path: str
    selected_sheet: str | None
    profile_summary: dict[str, Any] | None

    @classmethod
    def from_model(cls, dataset: Dataset) -> DatasetSnapshot:
        return cls(
            id=dataset.id,
            status=dataset.status,
            file_type=dataset.file_type,
            storage_path=dataset.storage_path,
            selected_sheet=dataset.selected_sheet,
            profile_summary=copy.deepcopy(dataset.profile_summary),
        )


def load_dataset(
    dataset: DatasetSource,
    *,
    storage: StorageBackend | None = None,
    settings: Settings | None = None,
) -> LoadedDataset:
    """Read a profiled dataset's stored file and return a typed DataFrame.

    Raises an ``AnalysisEngineError`` subclass with a user-safe message on
    any failure.
    """
    settings = settings or get_settings()
    storage = storage or get_storage()

    profile = require_analysable(dataset)
    data = _read_stored_bytes(dataset, storage)
    raw = _parse(dataset, data, settings)
    frame = coerce_to_profile(raw, profile)
    return LoadedDataset(frame=frame, profile=profile)


def require_analysable(dataset: DatasetSource) -> ProfileSummary:
    """Metadata-only readiness checks; return the validated stored profile.

    Reads no files, so callers can run it before creating any records.
    Raises ``DatasetNotReadyError``, ``DatasetLoadError`` (invalid stored
    profile) or ``UnsupportedDatasetFormatError``.
    """
    if dataset.status != DatasetStatus.PROFILED or dataset.profile_summary is None:
        raise DatasetNotReadyError(
            f"Dataset is not ready for analysis (status: {dataset.status}). "
            "It must be successfully profiled first."
        )

    try:
        profile = ProfileSummary.model_validate(dataset.profile_summary)
    except ValueError as exc:
        logger.error("Stored profile for dataset %s is invalid", dataset.id)
        raise DatasetLoadError("The dataset's stored profile is invalid.") from exc

    if dataset.file_type not in SUPPORTED_FILE_TYPES:
        raise UnsupportedDatasetFormatError(
            f"File type {dataset.file_type!r} is not supported for analysis. "
            f"Supported: {', '.join(sorted(SUPPORTED_FILE_TYPES))}."
        )
    return profile


def _read_stored_bytes(dataset: DatasetSource, storage: StorageBackend) -> bytes:
    try:
        path = storage.get_path(dataset.storage_path)
    except ValueError as exc:
        logger.error("Dataset %s has an invalid storage key", dataset.id)
        raise DatasetFileNotFoundError("The dataset's stored file could not be located.") from exc

    if not path.is_file():
        logger.error("Stored file missing for dataset %s", dataset.id)
        raise DatasetFileNotFoundError("The dataset's stored file could not be found.")

    try:
        return path.read_bytes()
    except OSError as exc:
        logger.error("Stored file unreadable for dataset %s: %s", dataset.id, type(exc).__name__)
        raise DatasetFileNotFoundError("The dataset's stored file could not be read.") from exc


def _parse(dataset: DatasetSource, data: bytes, settings: Settings) -> pd.DataFrame:
    try:
        if dataset.file_type == "csv":
            return read_csv(data, settings.max_dataset_rows, settings.max_dataset_columns)
        sheet = dataset.selected_sheet
        if not sheet:
            raise DatasetNotReadyError("No worksheet has been selected for this dataset.")
        return read_excel(data, sheet, settings.max_dataset_rows, settings.max_dataset_columns)
    except ValueError as exc:
        # Phase 1 reader messages describe the file's structure (row/column
        # limits, empty sheet) and contain no paths, but may echo parser
        # internals — keep the user message generic and log the detail.
        logger.warning("Could not parse stored file for dataset %s: %s", dataset.id, exc)
        raise DatasetLoadError("The dataset's stored file could not be parsed.") from exc


def coerce_to_profile(frame: pd.DataFrame, profile: ProfileSummary) -> pd.DataFrame:
    """Return a new frame with only profiled columns, cast to their logical types.

    The input frame is not modified.
    """
    missing = [c.name for c in profile.columns if c.name not in frame.columns]
    if missing:
        raise DatasetLoadError(
            "The stored dataset no longer matches its profile "
            f"({len(missing)} profiled column(s) missing). Re-upload the dataset."
        )

    profiled = {c.name: c.logical_type for c in profile.columns}
    columns: dict[str, pd.Series] = {}
    for name in frame.columns:
        if name not in profiled:
            continue
        try:
            columns[name] = _coerce_series(frame[name], profiled[name])
        except (ValueError, TypeError) as exc:
            raise DatasetLoadError(
                f"Column {name!r} could not be converted to its profiled type ({profiled[name]})."
            ) from exc

    result = pd.DataFrame(columns, index=frame.index).reset_index(drop=True)
    ensure_finite(result)
    return result


def ensure_finite(frame: pd.DataFrame) -> None:
    """Raise ``NonFiniteValueError`` if any numeric column holds ±Infinity.

    NaN is not checked: in a loaded frame it is the missing-value marker.
    """
    for name in frame.columns:
        series = frame[name]
        if not pd.api.types.is_float_dtype(series):
            continue
        count = int(np.isinf(series.to_numpy(dtype="float64", na_value=np.nan)).sum())
        if count:
            raise NonFiniteValueError(
                f"Column {name!r} contains {count} infinite value(s). Infinite values "
                "are not supported for analysis; replace them with finite numbers or "
                "empty cells and re-upload the dataset."
            )


def _coerce_series(series: pd.Series, logical_type: str) -> pd.Series:
    if logical_type == "numeric":
        if not pd.api.types.is_numeric_dtype(series) or pd.api.types.is_bool_dtype(series):
            series = pd.to_numeric(series, errors="coerce")
        # ±Infinity is left in place here and rejected by ensure_finite().
        return series

    if logical_type == "boolean":
        if pd.api.types.is_bool_dtype(series):
            return series
        return series.astype("boolean")

    if logical_type == "datetime":
        return _to_naive_datetime(series)

    # categorical / text — keep the reader's raw text; stringify anything else.
    return series.astype("string")


def _to_naive_datetime(series: pd.Series) -> pd.Series:
    if pd.api.types.is_datetime64_any_dtype(series):
        parsed = series
    else:
        with warnings.catch_warnings():
            # Same unformatted parsing Phase 1 used to detect the type.
            warnings.simplefilter("ignore", UserWarning)
            try:
                parsed = pd.to_datetime(series, errors="coerce")
            except (ValueError, TypeError):
                # Mixed UTC offsets cannot share one dtype without utc=True.
                parsed = pd.to_datetime(series, errors="coerce", utc=True)

    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        parsed = parsed.dt.tz_convert("UTC").dt.tz_localize(None)
    return parsed
