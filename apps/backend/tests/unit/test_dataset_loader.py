"""
Tests for app/services/analysis/dataset_loader.py and the end-to-end
execute_analysis() path (trusted metadata → stored file → DuckDB).

Uses a real LocalStorage rooted in tmp_path and transient (unsaved) Dataset
ORM objects; no database is required.
"""

from __future__ import annotations

import copy
import hashlib
import io
import uuid
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from app.config import Settings
from app.models.dataset import Dataset, DatasetStatus
from app.schemas.analysis import (
    AggregateRequest,
    AggregationSpec,
    DescribeRequest,
    FilterCondition,
    FilterRequest,
    SortColumn,
    SortRequest,
)
from app.schemas.dataset import ProfileSummary
from app.services.analysis.dataset_loader import coerce_to_profile, load_dataset
from app.services.analysis.engine import execute_analysis
from app.services.analysis.exceptions import (
    DatasetFileNotFoundError,
    DatasetLoadError,
    DatasetNotReadyError,
    NonFiniteValueError,
    UnsupportedDatasetFormatError,
)
from app.services.ingestion.csv_reader import read_csv
from app.services.ingestion.excel_reader import read_excel
from app.services.profiling.profiler import profile_dataframe
from app.services.storage.local import LocalStorage

SETTINGS = Settings()

CSV_BYTES = (
    b"customer_id,zip,region,amount,signup_date,notes\n"
    b"00123,02139,North,10.5,2024-01-15,first\n"
    b"A-7,10001,South,20.0,2024-02-20,\n"
    b"00042,02139,North,,2024-03-05,third\n"
    b"B-9,94105,East,40.25,,fourth\n"
)


@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path / "uploads")


def _store(storage: LocalStorage, data: bytes, ext: str) -> str:
    key = f"{uuid.uuid4()}.{ext}"
    src = storage.get_path(key).parent / f"src-{key}"
    src.write_bytes(data)
    stored = storage.save(src, key)
    src.unlink()
    return stored


def _csv_dataset(storage: LocalStorage, data: bytes = CSV_BYTES) -> Dataset:
    key = _store(storage, data, "csv")
    profile = profile_dataframe(read_csv(data, 100_000, 200), "people.csv", "csv")
    return Dataset(
        id=uuid.uuid4(),
        original_filename="people.csv",
        storage_filename=key,
        file_type="csv",
        file_size=len(data),
        storage_path=key,
        status=DatasetStatus.PROFILED,
        profile_summary=profile.model_dump(),
    )


def _xlsx_bytes(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _xlsx_dataset(
    storage: LocalStorage, data: bytes, sheet: str, profile_ok: bool = True
) -> Dataset:
    key = _store(storage, data, "xlsx")
    summary = None
    if profile_ok:
        summary = profile_dataframe(
            read_excel(data, sheet, 100_000, 200), "b.xlsx", "xlsx"
        ).model_dump()
    return Dataset(
        id=uuid.uuid4(),
        original_filename="book.xlsx",
        storage_filename=key,
        file_type="xlsx",
        file_size=len(data),
        storage_path=key,
        selected_sheet=sheet,
        status=DatasetStatus.PROFILED,
        profile_summary=summary,
    )


# ---------------------------------------------------------------------------
# CSV loading and type preservation
# ---------------------------------------------------------------------------


def test_csv_load_types_follow_profile(storage: LocalStorage) -> None:
    loaded = load_dataset(_csv_dataset(storage), storage=storage, settings=SETTINGS)
    types = {c.name: c.logical_type for c in loaded.profile.columns}
    frame = loaded.frame
    assert types["customer_id"] == "categorical"
    assert types["amount"] == "numeric"
    assert types["signup_date"] == "datetime"
    assert pd.api.types.is_float_dtype(frame["amount"])
    assert pd.api.types.is_datetime64_any_dtype(frame["signup_date"])
    assert pd.api.types.is_string_dtype(frame["customer_id"])
    assert len(frame) == 4


def test_csv_identifier_leading_zeros_preserved(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    result = execute_analysis(
        FilterRequest(
            conditions=[FilterCondition(column="customer_id", operator="eq", value="00123")]
        ),
        ds,
        storage=storage,
        settings=SETTINGS,
    )
    assert result.row_count == 1
    row = dict(zip(result.columns, result.rows[0], strict=True))
    assert row["customer_id"] == "00123"
    assert row["signup_date"] == "2024-01-15T00:00:00"


def test_all_digit_column_follows_profiled_numeric_type(storage: LocalStorage) -> None:
    """Documented limitation: an all-digit column like ZIP is profiled numeric by
    Phase 1, so its leading zeros are already gone before M4 sees it."""
    loaded = load_dataset(_csv_dataset(storage), storage=storage, settings=SETTINGS)
    zip_type = next(c.logical_type for c in loaded.profile.columns if c.name == "zip")
    assert zip_type == "numeric"
    assert loaded.frame["zip"].iloc[0] == 2139


def test_csv_nulls_consistent(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    nulls = execute_analysis(
        FilterRequest(conditions=[FilterCondition(column="amount", operator="is_null")]),
        ds,
        storage=storage,
        settings=SETTINGS,
    )
    assert nulls.row_count == 1
    notes_null = execute_analysis(
        FilterRequest(conditions=[FilterCondition(column="notes", operator="is_null")]),
        ds,
        storage=storage,
        settings=SETTINGS,
    )
    assert notes_null.row_count == 1  # empty CSV field → NULL, not ""


def test_csv_end_to_end_aggregate(storage: LocalStorage) -> None:
    result = execute_analysis(
        AggregateRequest(
            group_by=["region"],
            aggregations=[
                AggregationSpec(function="SUM", column="amount", alias="total"),
                AggregationSpec(function="COUNT", column="customer_id", alias="n"),
            ],
        ),
        _csv_dataset(storage),
        storage=storage,
        settings=SETTINGS,
    )
    assert result.rows == [["East", 40.25, 1], ["North", 10.5, 2], ["South", 20.0, 1]]


# ---------------------------------------------------------------------------
# Non-finite numeric values
# ---------------------------------------------------------------------------


def _assert_unchanged(storage: LocalStorage, ds: Dataset, digest: str, profile: dict) -> None:
    path = storage.get_path(ds.storage_path)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert ds.profile_summary == profile


@pytest.mark.parametrize("token", ["inf", "-inf", "Infinity", "-Infinity", "+inf"], ids=lambda t: t)
def test_csv_infinite_values_rejected(storage: LocalStorage, token: str) -> None:
    data = f"v,w\n1,1\n{token},2\n3,3\n".encode()
    ds = _csv_dataset(storage, data)
    assert {
        c.name: c.logical_type for c in ProfileSummary.model_validate(ds.profile_summary).columns
    }["v"] == "numeric"
    digest = hashlib.sha256(storage.get_path(ds.storage_path).read_bytes()).hexdigest()
    profile = copy.deepcopy(ds.profile_summary)

    with pytest.raises(NonFiniteValueError) as info:
        load_dataset(ds, storage=storage, settings=SETTINGS)
    message = str(info.value)
    assert "'v'" in message and "1 infinite value" in message
    assert ds.storage_path not in message and "/" not in message
    assert isinstance(info.value, DatasetLoadError)  # same family as other load errors
    _assert_unchanged(storage, ds, digest, profile)


def test_csv_infinite_values_counted(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage, b"v\ninf\n1\n-inf\n2\n")
    with pytest.raises(NonFiniteValueError, match="2 infinite value"):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_csv_infinite_values_rejected_through_engine(storage: LocalStorage) -> None:
    with pytest.raises(NonFiniteValueError):
        execute_analysis(
            SortRequest(columns=[SortColumn(column="v")]),
            _csv_dataset(storage, b"v,w\n1,1\ninf,2\n"),
            storage=storage,
            settings=SETTINGS,
        )


@pytest.mark.parametrize("token", ["NaN", "nan", "NA", ""], ids=["NaN", "nan", "NA", "blank"])
def test_csv_nan_is_missing_value(storage: LocalStorage, token: str) -> None:
    """NaN text is a standard missing marker: profiled as null, analysed as NULL."""
    ds = _csv_dataset(storage, f"v,w\n1,1\n{token},2\n3,3\n".encode())
    column = next(
        c for c in ProfileSummary.model_validate(ds.profile_summary).columns if c.name == "v"
    )
    assert column.missing_count == 1  # Phase 1 profile already counted it as missing
    result = execute_analysis(
        DescribeRequest(columns=["v"]), ds, storage=storage, settings=SETTINGS
    )
    row = dict(zip(result.columns, result.rows[0], strict=True))
    assert row["count"] == 2 and row["mean"] == 2.0


def test_csv_finite_values_unaffected(storage: LocalStorage) -> None:
    data = b"v\n1.5\n-2\n1e300\n-1e-300\n0\n"
    loaded = load_dataset(_csv_dataset(storage, data), storage=storage, settings=SETTINGS)
    assert loaded.frame["v"].tolist() == [1.5, -2.0, 1e300, -1e-300, 0.0]


@pytest.mark.parametrize("token", ["inf", "-inf", "Infinity"])
def test_xlsx_infinite_text_in_numeric_column_rejected(storage: LocalStorage, token: str) -> None:
    # Excel cannot store ±Infinity as a number; it arrives as text that pandas
    # converts to a float infinity in an otherwise numeric column.
    data = _xlsx_bytes({"S": [["v"], [1.0], [token], [3.0]]})
    ds = _xlsx_dataset(storage, data, "S")
    digest = hashlib.sha256(storage.get_path(ds.storage_path).read_bytes()).hexdigest()
    profile = copy.deepcopy(ds.profile_summary)
    with pytest.raises(NonFiniteValueError, match="'v'"):
        load_dataset(ds, storage=storage, settings=SETTINGS)
    _assert_unchanged(storage, ds, digest, profile)


def test_xlsx_nan_text_is_missing_and_finite_values_kept(storage: LocalStorage) -> None:
    data = _xlsx_bytes({"S": [["v", "k"], [1.0, "a"], ["NaN", "b"], [3.5, "c"], [None, "d"]]})
    loaded = load_dataset(_xlsx_dataset(storage, data, "S"), storage=storage, settings=SETTINGS)
    values = loaded.frame["v"].tolist()
    assert values[0] == 1.0 and values[2] == 3.5
    assert pd.isna(values[1]) and pd.isna(values[3])


def test_coerce_rejects_infinity_in_object_numeric_column() -> None:
    profile = profile_dataframe(pd.DataFrame({"v": [1.0, 2.0, 3.0]}), "t.csv", "csv")
    with pytest.raises(NonFiniteValueError):
        coerce_to_profile(pd.DataFrame({"v": ["1", "inf", "3"]}), profile)


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------


def test_xlsx_selected_sheet_loaded(storage: LocalStorage) -> None:
    data = _xlsx_bytes(
        {
            "Ignore": [["x"], [1]],
            "Sales": [
                ["code", "units", "day"],
                ["007", 5, "2024-01-01"],
                ["X1", 7, "2024-01-02"],
                ["007", 3, None],
            ],
        }
    )
    ds = _xlsx_dataset(storage, data, "Sales")
    result = execute_analysis(
        AggregateRequest(
            group_by=["code"], aggregations=[AggregationSpec(function="SUM", column="units")]
        ),
        ds,
        storage=storage,
        settings=SETTINGS,
    )
    assert result.rows == [["007", 8], ["X1", 7]]  # text cell "007" keeps its zeros


def test_xlsx_sort(storage: LocalStorage) -> None:
    data = _xlsx_bytes({"S": [["n", "label"], [3, "c"], [1, "a"], [2, "b"]]})
    result = execute_analysis(
        SortRequest(columns=[SortColumn(column="n")]),
        _xlsx_dataset(storage, data, "S"),
        storage=storage,
        settings=SETTINGS,
    )
    assert [r[1] for r in result.rows] == ["a", "b", "c"]


def test_xlsx_empty_worksheet_is_load_error(storage: LocalStorage) -> None:
    data = _xlsx_bytes({"Empty": []})
    ds = _xlsx_dataset(storage, data, "Empty", profile_ok=False)
    ds.profile_summary = profile_dataframe(pd.DataFrame({"a": [1]}), "b.xlsx", "xlsx").model_dump()
    with pytest.raises(DatasetLoadError, match="could not be parsed"):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_xlsx_without_selected_sheet_not_ready(storage: LocalStorage) -> None:
    data = _xlsx_bytes({"S": [["n"], [1]]})
    ds = _xlsx_dataset(storage, data, "S")
    ds.selected_sheet = None
    with pytest.raises(DatasetNotReadyError):
        load_dataset(ds, storage=storage, settings=SETTINGS)


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status", [DatasetStatus.UPLOADED, DatasetStatus.NEEDS_SHEET_SELECTION, DatasetStatus.FAILED]
)
def test_unprofiled_dataset_rejected(storage: LocalStorage, status: str) -> None:
    ds = _csv_dataset(storage)
    ds.status = status
    with pytest.raises(DatasetNotReadyError):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_missing_profile_rejected(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    ds.profile_summary = None
    with pytest.raises(DatasetNotReadyError):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_corrupt_profile_rejected(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    ds.profile_summary = {"columns": "not-a-list"}
    with pytest.raises(DatasetLoadError, match="profile is invalid"):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_unsupported_file_type(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    ds.file_type = "parquet"
    with pytest.raises(UnsupportedDatasetFormatError):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_missing_file_message_has_no_path(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    storage.get_path(ds.storage_path).unlink()
    with pytest.raises(DatasetFileNotFoundError) as info:
        load_dataset(ds, storage=storage, settings=SETTINGS)
    assert ds.storage_path not in str(info.value)
    assert "/" not in str(info.value)


@pytest.mark.parametrize("key", ["../outside.csv", "/etc/passwd", "sub/dir.csv"])
def test_path_traversal_storage_key_rejected(storage: LocalStorage, key: str) -> None:
    ds = _csv_dataset(storage)
    ds.storage_path = key
    with pytest.raises(DatasetFileNotFoundError) as info:
        load_dataset(ds, storage=storage, settings=SETTINGS)
    assert key not in str(info.value)


def test_directory_instead_of_file_rejected(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    path = storage.get_path(ds.storage_path)
    path.unlink()
    path.mkdir()
    with pytest.raises(DatasetFileNotFoundError):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_unparseable_file_is_load_error(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    storage.get_path(ds.storage_path).write_bytes(b"   \n  \n")
    with pytest.raises(DatasetLoadError, match="could not be parsed"):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_file_no_longer_matching_profile(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    storage.get_path(ds.storage_path).write_bytes(b"other,cols\n1,2\n")
    with pytest.raises(DatasetLoadError, match="no longer matches"):
        load_dataset(ds, storage=storage, settings=SETTINGS)


def test_row_limit_lowered_after_upload_is_load_error(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    with pytest.raises(DatasetLoadError):
        load_dataset(ds, storage=storage, settings=Settings(max_dataset_rows=2))


# ---------------------------------------------------------------------------
# Immutability of stored file and profile
# ---------------------------------------------------------------------------


def test_stored_file_and_profile_unchanged(storage: LocalStorage) -> None:
    ds = _csv_dataset(storage)
    path = storage.get_path(ds.storage_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    mtime = path.stat().st_mtime_ns
    profile_before = copy.deepcopy(ds.profile_summary)

    for req in (
        SortRequest(columns=[SortColumn(column="amount", direction="desc")]),
        DescribeRequest(),
        FilterRequest(conditions=[FilterCondition(column="region", operator="eq", value="North")]),
    ):
        execute_analysis(req, ds, storage=storage, settings=SETTINGS)

    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert path.stat().st_mtime_ns == mtime
    assert ds.profile_summary == profile_before
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]  # no temp/db files


# ---------------------------------------------------------------------------
# coerce_to_profile unit behaviour
# ---------------------------------------------------------------------------


def test_coerce_drops_unprofiled_columns_and_does_not_mutate() -> None:
    raw = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    profile = profile_dataframe(raw[["a"]], "t.csv", "csv")
    before = raw.copy()
    out = coerce_to_profile(raw, profile)
    assert list(out.columns) == ["a"]
    pd.testing.assert_frame_equal(raw, before)


def test_coerce_mixed_timezone_datetimes_normalised_to_utc() -> None:
    # Phase 1 profiles mixed-offset text as categorical (its parse raises), so
    # this defensive path is exercised with a hand-built datetime profile.
    from tests.unit.test_query_builder import _make_profile

    raw = pd.DataFrame(
        {"t": ["2024-01-01T10:00:00+02:00", "2024-01-01T10:00:00+00:00", "2024-01-02"]}
    )
    profile = _make_profile(("t", "datetime"))
    out = coerce_to_profile(raw, profile)
    assert pd.api.types.is_datetime64_any_dtype(out["t"])
    assert out["t"].dt.tz is None
    assert out["t"].iloc[0] == pd.Timestamp("2024-01-01 08:00:00")


def test_coerce_unparseable_datetime_values_become_null() -> None:
    raw = pd.DataFrame({"t": ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04", "garbage"]})
    profile = profile_dataframe(raw, "t.csv", "csv")
    out = coerce_to_profile(raw, profile)
    assert out["t"].isna().tolist() == [False, False, False, False, True]


def test_coerce_mixed_object_text_stringified() -> None:
    raw = pd.DataFrame({"c": pd.Series([7, "x", 7.5, None, "y", "x"] * 3, dtype=object)})
    profile = profile_dataframe(raw, "t.xlsx", "xlsx")
    out = coerce_to_profile(raw, profile)
    assert out["c"].iloc[:4].tolist()[:3] == ["7", "x", "7.5"]
    assert pd.isna(out["c"].iloc[3])
