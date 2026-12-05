"""
Exceptions raised by the Phase 2 analysis engine.

Two families:

- ``QueryBuilderError`` (ValueError): the *request* is invalid for this
  dataset — unknown column, type mismatch, limit exceeded.  Messages refer
  only to the caller's own column names and values.  (M5 maps these to 400.)
- ``AnalysisEngineError``: the request was valid but could not be executed —
  dataset unavailable, unreadable, or the query failed or timed out.
  ``str(exc)`` is always a safe, user-facing message: no SQL, file paths or
  internal details.  The underlying cause is chained via ``__cause__`` for
  server-side logging only.
"""


class QueryBuilderError(ValueError):
    """Base exception for all query construction errors."""


class UnknownColumnError(QueryBuilderError):
    """A requested column does not exist in the dataset profile."""


class ColumnTypeError(QueryBuilderError):
    """An operator or function is incompatible with the column's logical type."""


class MissingValueError(QueryBuilderError):
    """An operator that requires a value received None."""


class InvalidAliasError(QueryBuilderError):
    """An aggregation alias is empty or exceeds the maximum length."""


class DuplicateAliasError(QueryBuilderError):
    """Two aggregation specs resolve to the same output alias."""


class ResourceLimitError(QueryBuilderError):
    """A resource limit was exceeded."""


# ---------------------------------------------------------------------------
# Execution-time errors
# ---------------------------------------------------------------------------


class AnalysisEngineError(Exception):
    """Base for failures while loading a dataset or executing a valid request."""


class DatasetNotReadyError(AnalysisEngineError):
    """The dataset has not been successfully profiled, so it cannot be analysed."""


class DatasetFileNotFoundError(AnalysisEngineError):
    """The dataset's stored file is missing or unreadable."""


class UnsupportedDatasetFormatError(AnalysisEngineError):
    """The dataset's file type is not one the engine can load."""


class DatasetLoadError(AnalysisEngineError):
    """The stored file could not be parsed, or no longer matches its profile."""


class NonFiniteValueError(DatasetLoadError):
    """A numeric column contains ±Infinity, which analysis does not support.

    Rejected rather than coerced to NULL so that infinite values can never
    silently change counts, means or other statistics.
    """


class AnalysisExecutionError(AnalysisEngineError):
    """DuckDB failed while executing a built query."""


class AnalysisTimeoutError(AnalysisEngineError):
    """The query exceeded the configured execution time limit."""
