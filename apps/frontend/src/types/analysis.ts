/**
 * Analysis API contracts (Phase 2).
 *
 * Mirrors apps/backend/app/schemas/analysis.py exactly — field names are the
 * backend's snake_case JSON names.  Conventions:
 *
 * - Request fields that have a Pydantic default are optional (`?`); the
 *   backend fills the default in.  `operation` is required on every request
 *   because it is the discriminator of the `AnalysisRequest` union.
 * - Response fields are always present in the JSON (FastAPI serialises
 *   defaults), so nullable response fields are typed `T | null`, not `?`.
 * - Timestamps are ISO 8601 strings in UTC (`...Z`).
 */

// ---------------------------------------------------------------------------
// Literals
// ---------------------------------------------------------------------------

/** The five operations, in the backend's declaration order. */
export const ANALYSIS_OPERATIONS = ["filter", "sort", "aggregate", "describe", "correlate"] as const;

export type AnalysisOperation = (typeof ANALYSIS_OPERATIONS)[number];

/** Record lifecycle.  `pending` exists in the schema but the API never stores it. */
export type AnalysisStatus = "pending" | "running" | "completed" | "failed";

export type FilterOperator =
  | "eq"
  | "neq"
  | "gt"
  | "lt"
  | "gte"
  | "lte"
  | "contains"
  | "is_null"
  | "is_not_null";

export type AggregationFunction =
  | "SUM"
  | "AVG"
  | "COUNT"
  | "MIN"
  | "MAX"
  | "MEDIAN"
  | "STDDEV"
  | "DISTINCT_COUNT";

export type SortDirection = "asc" | "desc";

// ---------------------------------------------------------------------------
// Requests
// ---------------------------------------------------------------------------

/** One predicate.  `value` must be omitted (or null) for `is_null` / `is_not_null`. */
export interface FilterCondition {
  column: string;
  operator: FilterOperator;
  value?: string | number | boolean | null;
}

/** Rows matching ALL conditions (AND).  1–20 conditions. */
export interface FilterRequest {
  operation: "filter";
  conditions: FilterCondition[];
}

export interface SortColumn {
  column: string;
  /** Defaults to "asc". */
  direction?: SortDirection;
}

/** 1–10 sort columns. */
export interface SortRequest {
  operation: "sort";
  columns: SortColumn[];
}

export interface AggregationSpec {
  function: AggregationFunction;
  column: string;
  /** Output column name; the backend defaults to `<function lowercased>_<column>`. */
  alias?: string | null;
}

/** 0–5 group-by columns (empty = one total row), 1–20 aggregations. */
export interface AggregateRequest {
  operation: "aggregate";
  /** Defaults to []. */
  group_by?: string[];
  aggregations: AggregationSpec[];
}

/** `columns` omitted or null = all numeric columns. */
export interface DescribeRequest {
  operation: "describe";
  columns?: string[] | null;
}

/** `columns` omitted or null = all numeric columns (at least 2 required). */
export interface CorrelateRequest {
  operation: "correlate";
  columns?: string[] | null;
  /** Only Pearson is supported; defaults to "pearson". */
  method?: "pearson";
}

/** Request body of `POST /datasets/{dataset_id}/analyses`, discriminated by `operation`. */
export type AnalysisRequest =
  | FilterRequest
  | SortRequest
  | AggregateRequest
  | DescribeRequest
  | CorrelateRequest;

// ---------------------------------------------------------------------------
// Results and records
// ---------------------------------------------------------------------------

/** One result cell.  Datetimes arrive as ISO strings; NaN/Infinity as null. */
export type ResultValue = string | number | boolean | null;

/**
 * Engine output — the same tabular shape for every operation.  `rows` are
 * positional lists aligned with `columns` (names may repeat).
 *
 * - filter / sort: the dataset's columns, one row per record.
 * - aggregate: group-by columns, then aggregation aliases.
 * - describe: ["column","count","mean","median","std","min","max","q1","q3"].
 * - correlate: ["column", <c1>, <c2>, ...] — a symmetric Pearson matrix.
 */
export interface AnalysisResult {
  operation: AnalysisOperation;
  columns: string[];
  rows: ResultValue[][];
  /** Number of rows in `rows` (≥ 0). */
  row_count: number;
  /** True when more rows existed than were returned. */
  truncated: boolean;
  truncation_reason: "row_limit" | "byte_limit" | null;
  /** Row limit applied to filter/sort/aggregate; null for describe/correlate. */
  result_limit: number | null;
  execution_ms: number;
}

/** Full record: submit (201), `GET /analyses/{id}`. */
export interface AnalysisRecordResponse {
  record_id: string;
  dataset_id: string;
  operation: AnalysisOperation;
  /**
   * The validated request as stored, defaults filled in.  Typed as the
   * backend declares it (`dict`), not as `AnalysisRequest`.
   */
  parameters: Record<string, unknown>;
  status: AnalysisStatus;
  /** Set only when `completed`. */
  result: AnalysisResult | null;
  /** User-safe message, set only when `failed`. */
  error_message: string | null;
  created_at: string;
  updated_at: string;
  /** Set only when `completed`. */
  completed_at: string | null;
}

/** History entry — no `parameters`, no `result`, no `updated_at`, no `dataset_id`. */
export interface AnalysisRecordSummary {
  record_id: string;
  operation: AnalysisOperation;
  status: AnalysisStatus;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
}

/** One page of `GET /datasets/{dataset_id}/analyses`, newest first. */
export interface AnalysisListResponse {
  dataset_id: string;
  records: AnalysisRecordSummary[];
  /** Total records for the dataset across all pages. */
  total: number;
  limit: number;
  offset: number;
}

/** `DELETE /analyses/{id}`. */
export interface AnalysisDeleteResponse {
  message: string;
  record_id: string;
}

/** Query options for `listAnalyses`.  Backend bounds: limit 1–200 (default 50), offset ≥ 0. */
export interface ListAnalysesOptions {
  limit?: number;
  offset?: number;
}
