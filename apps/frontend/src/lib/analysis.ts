/**
 * Pure helpers for the analysis panel (Phase 2, M6.2).
 *
 * Nothing here computes analytical results: the backend does all of that.
 * These helpers only (a) limit form choices to what the backend accepts,
 * (b) check that a request is structurally complete before it is sent,
 * (c) format backend values for display, (d) turn API errors into UI
 * messages, and (e) map backend results onto ECharts options unchanged.
 *
 * The backend remains the authority: anything allowed here that it rejects
 * comes back as a 400 with a clear message.
 */

import type { EChartsOption } from "echarts";
import { ApiError, NETWORK_ERROR_STATUS } from "@/services/api";
import type {
  AggregationFunction,
  AnalysisOperation,
  AnalysisRequest,
  AnalysisResult,
  AnalysisStatus,
  FilterCondition,
  FilterOperator,
  ResultValue,
} from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";

export type LogicalType = ColumnProfile["logical_type"];

// ---------------------------------------------------------------------------
// Backend rules mirrored for form choices
// ---------------------------------------------------------------------------
// Source: apps/backend/app/services/analysis/query_builder.py
// (_OPERATORS_BY_TYPE, _NO_VALUE_OPERATORS, _FUNCTION_TYPES).  Keep in sync.

export const OPERATORS_BY_TYPE: Readonly<Record<LogicalType, readonly FilterOperator[]>> = {
  numeric: ["eq", "neq", "gt", "gte", "lt", "lte", "is_null", "is_not_null"],
  datetime: ["eq", "neq", "gt", "gte", "lt", "lte", "is_null", "is_not_null"],
  categorical: ["eq", "neq", "contains", "is_null", "is_not_null"],
  text: ["eq", "neq", "contains", "is_null", "is_not_null"],
  boolean: ["eq", "neq", "is_null", "is_not_null"],
};

const NO_VALUE_OPERATORS: ReadonlySet<FilterOperator> = new Set(["is_null", "is_not_null"]);

const ALL_TYPES: readonly LogicalType[] = ["numeric", "categorical", "text", "boolean", "datetime"];

export const FUNCTION_TYPES: Readonly<Record<AggregationFunction, readonly LogicalType[]>> = {
  SUM: ["numeric"],
  AVG: ["numeric"],
  MEDIAN: ["numeric"],
  STDDEV: ["numeric"],
  MIN: ALL_TYPES,
  MAX: ALL_TYPES,
  COUNT: ALL_TYPES,
  DISTINCT_COUNT: ALL_TYPES,
};

export const AGGREGATION_FUNCTIONS = Object.keys(FUNCTION_TYPES) as AggregationFunction[];

/**
 * Structural ceilings from apps/backend/app/schemas/analysis.py.  The
 * configured limits can only be lower; those surface as backend 400s.
 */
export const REQUEST_LIMITS = {
  filterConditions: 20,
  sortColumns: 10,
  groupByColumns: 5,
  aggregations: 20,
  filterStringLength: 1000,
} as const;

export function operatorsForType(type: LogicalType): readonly FilterOperator[] {
  return OPERATORS_BY_TYPE[type];
}

export function operatorNeedsValue(operator: FilterOperator): boolean {
  return !NO_VALUE_OPERATORS.has(operator);
}

export function isFunctionAllowed(fn: AggregationFunction, type: LogicalType): boolean {
  return FUNCTION_TYPES[fn].includes(type);
}

/** Columns an aggregation function may be applied to, in profile order. */
export function columnsForFunction(
  fn: AggregationFunction,
  columns: readonly ColumnProfile[],
): ColumnProfile[] {
  return columns.filter((column) => isFunctionAllowed(fn, column.logical_type));
}

export function numericColumns(columns: readonly ColumnProfile[]): string[] {
  return columns.filter((column) => column.logical_type === "numeric").map((column) => column.name);
}

/** The output name the backend gives an aggregation without an alias. */
export function defaultAlias(fn: AggregationFunction, column: string): string {
  return `${fn.toLowerCase()}_${column}`;
}

// ---------------------------------------------------------------------------
// Display labels
// ---------------------------------------------------------------------------

export const OPERATION_LABELS: Readonly<Record<AnalysisOperation, string>> = {
  filter: "Filter",
  sort: "Sort",
  aggregate: "Aggregate",
  describe: "Describe",
  correlate: "Correlate",
};

export const OPERATOR_LABELS: Readonly<Record<FilterOperator, string>> = {
  eq: "equals",
  neq: "does not equal",
  gt: "greater than",
  gte: "greater than or equal to",
  lt: "less than",
  lte: "less than or equal to",
  contains: "contains",
  is_null: "is empty",
  is_not_null: "is not empty",
};

export const FUNCTION_LABELS: Readonly<Record<AggregationFunction, string>> = {
  SUM: "Sum",
  AVG: "Average",
  COUNT: "Count",
  MIN: "Minimum",
  MAX: "Maximum",
  MEDIAN: "Median",
  STDDEV: "Standard deviation",
  DISTINCT_COUNT: "Distinct count",
};

export const STATUS_LABELS: Readonly<Record<AnalysisStatus, string>> = {
  pending: "Pending",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
};

/** Header labels for the describe result columns (backend names as keys). */
const DESCRIBE_LABELS: Readonly<Record<string, string>> = {
  column: "Column",
  count: "Count",
  mean: "Mean",
  median: "Median",
  std: "Std dev",
  min: "Min",
  max: "Max",
  q1: "Q1",
  q3: "Q3",
};

/** Display header for a result column; only describe's fixed names are relabelled. */
export function resultColumnLabel(operation: AnalysisOperation, name: string, index: number): string {
  if (operation === "describe") return DESCRIBE_LABELS[name] ?? name;
  if (operation === "correlate" && index === 0 && name === "column") return "";
  return name;
}

// ---------------------------------------------------------------------------
// Filter value input → typed request value
// ---------------------------------------------------------------------------

const DECIMAL_PATTERN = /^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$/;

export type ParsedFilterValue =
  | { ok: true; value: string | number | boolean }
  | { ok: false; message: string };

/**
 * Convert a form input string to the JSON type the backend expects for a
 * column of this logical type.  Only the type is checked here; whether the
 * value is acceptable (e.g. a valid date) is decided by the backend.
 */
export function parseFilterValue(raw: string, type: LogicalType): ParsedFilterValue {
  const trimmed = raw.trim();
  if (trimmed === "") return { ok: false, message: "Enter a value." };
  switch (type) {
    case "numeric": {
      // Plain decimal notation only (Number() would also accept "0x10", "Infinity").
      const value = DECIMAL_PATTERN.test(trimmed) ? Number(trimmed) : Number.NaN;
      return Number.isFinite(value)
        ? { ok: true, value }
        : { ok: false, message: "Enter a number." };
    }
    case "boolean":
      if (trimmed === "true") return { ok: true, value: true };
      if (trimmed === "false") return { ok: true, value: false };
      return { ok: false, message: "Choose true or false." };
    case "datetime":
      return { ok: true, value: trimmed };
    case "categorical":
    case "text":
      return raw.length > REQUEST_LIMITS.filterStringLength
        ? {
            ok: false,
            message: `Use at most ${REQUEST_LIMITS.filterStringLength} characters.`,
          }
        : { ok: true, value: raw };
  }
}

// ---------------------------------------------------------------------------
// Request completeness (structure only — the backend validates the rest)
// ---------------------------------------------------------------------------

function conditionIssue(condition: FilterCondition, index: number): string | null {
  const label = `Condition ${index + 1}`;
  if (!condition.column) return `${label}: choose a column.`;
  const needsValue = operatorNeedsValue(condition.operator);
  const value = condition.value;
  if (needsValue && (value === undefined || value === null || value === "")) {
    return `${label}: enter a value.`;
  }
  if (!needsValue && value !== undefined && value !== null) {
    return `${label}: '${OPERATOR_LABELS[condition.operator]}' takes no value.`;
  }
  return null;
}

/**
 * Problems that would make the request incomplete or structurally invalid.
 * An empty list means the request can be submitted.
 */
export function getRequestIssues(request: AnalysisRequest): string[] {
  const issues: string[] = [];
  switch (request.operation) {
    case "filter": {
      if (request.conditions.length === 0) issues.push("Add at least one condition.");
      if (request.conditions.length > REQUEST_LIMITS.filterConditions) {
        issues.push(`Use at most ${REQUEST_LIMITS.filterConditions} conditions.`);
      }
      request.conditions.forEach((condition, index) => {
        const issue = conditionIssue(condition, index);
        if (issue) issues.push(issue);
      });
      break;
    }
    case "sort": {
      if (request.columns.length === 0) issues.push("Add at least one sort column.");
      if (request.columns.length > REQUEST_LIMITS.sortColumns) {
        issues.push(`Sort by at most ${REQUEST_LIMITS.sortColumns} columns.`);
      }
      request.columns.forEach((column, index) => {
        if (!column.column) issues.push(`Sort column ${index + 1}: choose a column.`);
      });
      break;
    }
    case "aggregate": {
      const groupBy = request.group_by ?? [];
      if (groupBy.length > REQUEST_LIMITS.groupByColumns) {
        issues.push(`Group by at most ${REQUEST_LIMITS.groupByColumns} columns.`);
      }
      if (request.aggregations.length === 0) issues.push("Add at least one aggregation.");
      if (request.aggregations.length > REQUEST_LIMITS.aggregations) {
        issues.push(`Use at most ${REQUEST_LIMITS.aggregations} aggregations.`);
      }
      request.aggregations.forEach((spec, index) => {
        if (!spec.column) issues.push(`Aggregation ${index + 1}: choose a column.`);
        if (spec.alias !== undefined && spec.alias !== null && spec.alias.trim() === "") {
          issues.push(`Aggregation ${index + 1}: the name cannot be blank.`);
        }
      });
      break;
    }
    case "describe": {
      if (request.columns && request.columns.length === 0) {
        issues.push("Choose at least one column, or use all numeric columns.");
      }
      break;
    }
    case "correlate": {
      if (request.columns && request.columns.length < 2) {
        issues.push("Choose at least two columns, or use all numeric columns.");
      }
      break;
    }
  }
  return issues;
}

// ---------------------------------------------------------------------------
// Display formatting
// ---------------------------------------------------------------------------

export const NULL_DISPLAY = "null";

/** Display text for one result cell.  Formatting only — values are not changed. */
export function formatCell(value: ResultValue, locale?: string): string {
  if (value === null) return NULL_DISPLAY;
  if (typeof value === "number") {
    return value.toLocaleString(locale, { maximumFractionDigits: 6 });
  }
  if (typeof value === "boolean") return value ? "true" : "false";
  return value;
}

/** A backend UTC timestamp in the viewer's local time (or `timeZone`). */
export function formatTimestamp(
  iso: string | null,
  options: { locale?: string; timeZone?: string } = {},
): string {
  if (iso === null) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(options.locale, {
    dateStyle: "medium",
    timeStyle: "medium",
    timeZone: options.timeZone,
  });
}

export function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms.toFixed(ms < 10 ? 1 : 0)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

/** Explanation of a truncated result; null when nothing was cut. */
export function describeTruncation(result: AnalysisResult): string | null {
  if (!result.truncated) return null;
  const rows = result.row_count.toLocaleString();
  if (result.truncation_reason === "byte_limit") {
    return `Showing ${rows} rows — the result was trimmed to stay within the size limit. Add filters to narrow it.`;
  }
  const limit = result.result_limit !== null ? result.result_limit.toLocaleString() : rows;
  return `Showing the first ${rows} rows — results are limited to ${limit} rows. Add filters to narrow it.`;
}

// ---------------------------------------------------------------------------
// API errors → UI messages
// ---------------------------------------------------------------------------

/** Which call failed — the same status means different things per call. */
export type AnalysisErrorContext = "submit" | "load" | "delete" | "history";

export type AnalysisErrorKind =
  | "validation" // 400 / 422 before any record existed
  | "record_failed" // the analysis ran (or started) and its record is now `failed`
  | "dataset_not_found"
  | "analysis_not_found"
  | "deleted_during_run" // 409
  | "busy" // 503
  | "timeout" // 504
  | "server" // 500 without a record
  | "network" // backend unreachable
  | "unknown";

export interface AnalysisErrorInfo {
  kind: AnalysisErrorKind;
  message: string;
  /** Record created by a failed submission (from X-Analysis-Record-Id). */
  recordId?: string;
  /** Seconds to wait before retrying (503). */
  retryAfterSeconds?: number;
  /** The history list changed (a record was created, failed or deleted). */
  refreshHistory: boolean;
}

const MESSAGES = {
  datasetGone: "This dataset no longer exists.",
  analysisGone: "This analysis has been deleted.",
  alreadyDeleted: "This analysis was already deleted.",
  deletedDuringRun: "The analysis was deleted before it completed.",
  timeoutHint: "Try narrowing it with filters or fewer columns.",
  unknown: "An unexpected error occurred. Please try again.",
} as const;

function busyMessage(seconds: number | undefined): string {
  const when =
    seconds === undefined || seconds <= 0
      ? "shortly"
      : `in ${seconds} second${seconds === 1 ? "" : "s"}`;
  return `The server is busy running other analyses. Try again ${when}.`;
}

/** Map any error from the analysis API functions to what the UI should show and do. */
export function describeAnalysisError(
  error: unknown,
  context: AnalysisErrorContext,
): AnalysisErrorInfo {
  if (!(error instanceof ApiError)) {
    return { kind: "unknown", message: MESSAGES.unknown, refreshHistory: false };
  }
  const { status, message, analysisRecordId: recordId, retryAfterSeconds } = error;

  if (status === NETWORK_ERROR_STATUS) {
    return { kind: "network", message, refreshHistory: false };
  }
  if (status === 503) {
    return { kind: "busy", message: busyMessage(retryAfterSeconds), retryAfterSeconds, refreshHistory: false };
  }
  if (status === 409) {
    return { kind: "deleted_during_run", message: MESSAGES.deletedDuringRun, recordId, refreshHistory: true };
  }
  if (status === 404) {
    if (context === "load") {
      return { kind: "analysis_not_found", message: MESSAGES.analysisGone, refreshHistory: true };
    }
    if (context === "delete") {
      return { kind: "analysis_not_found", message: MESSAGES.alreadyDeleted, refreshHistory: true };
    }
    if (!recordId) {
      return { kind: "dataset_not_found", message: MESSAGES.datasetGone, refreshHistory: false };
    }
  }
  if (status === 504) {
    return {
      kind: "timeout",
      message: `${message} ${MESSAGES.timeoutHint}`,
      recordId,
      refreshHistory: recordId !== undefined,
    };
  }
  if (recordId) {
    // 404 (stored file missing), 422 (file unreadable), 500 — the record is `failed`.
    return { kind: "record_failed", message, recordId, refreshHistory: true };
  }
  if (status === 400 || status === 422) {
    return { kind: "validation", message, refreshHistory: false };
  }
  if (status >= 500) {
    return { kind: "server", message, refreshHistory: false };
  }
  return { kind: "unknown", message, refreshHistory: false };
}

// ---------------------------------------------------------------------------
// Charts — backend values mapped onto ECharts options unchanged
// ---------------------------------------------------------------------------

export const MAX_BAR_CHART_GROUPS = 50;
export const MAX_HEATMAP_COLUMNS = 30;

/** `group_by` from a stored record's `parameters`, or [] if absent or malformed. */
export function groupByFromParameters(parameters: Record<string, unknown>): string[] {
  const value = parameters.group_by;
  return Array.isArray(value) && value.every((item) => typeof item === "string") ? value : [];
}

export interface AggregateChartSpec {
  /** Result column index holding the group labels. */
  categoryIndex: number;
  /** Result column indexes holding numeric aggregation values. */
  seriesIndexes: number[];
}

/**
 * Bar-chart layout for an aggregate result, or null when a chart would not
 * help: exactly one group-by column, 1–50 groups, and at least one
 * aggregation column whose non-null values are all numbers.
 */
export function aggregateChartSpec(
  result: AnalysisResult,
  groupBy: readonly string[],
): AggregateChartSpec | null {
  if (result.operation !== "aggregate" || groupBy.length !== 1) return null;
  if (result.rows.length === 0 || result.rows.length > MAX_BAR_CHART_GROUPS) return null;
  const seriesIndexes: number[] = [];
  for (let index = 1; index < result.columns.length; index += 1) {
    const values = result.rows.map((row) => row[index]);
    const nonNull = values.filter((value) => value !== null);
    if (nonNull.length > 0 && nonNull.every((value) => typeof value === "number")) {
      seriesIndexes.push(index);
    }
  }
  return seriesIndexes.length > 0 ? { categoryIndex: 0, seriesIndexes } : null;
}

export function buildAggregateBarOption(
  result: AnalysisResult,
  spec: AggregateChartSpec,
): EChartsOption {
  const categories = result.rows.map((row) => formatCell(row[spec.categoryIndex]));
  return {
    tooltip: { trigger: "axis" },
    legend: spec.seriesIndexes.length > 1 ? { top: 0 } : undefined,
    grid: { left: 8, right: 16, top: spec.seriesIndexes.length > 1 ? 32 : 16, bottom: 8, containLabel: true },
    xAxis: {
      type: "category",
      data: categories,
      name: result.columns[spec.categoryIndex],
      axisLabel: { interval: 0, rotate: categories.length > 8 ? 45 : 0 },
    },
    yAxis: { type: "value" },
    series: spec.seriesIndexes.map((index) => ({
      type: "bar" as const,
      name: result.columns[index],
      data: result.rows.map((row) => row[index] as number | null),
    })),
  };
}

/** True when a correlate result has the expected square shape and is small enough to draw. */
export function isHeatmapRenderable(result: AnalysisResult): boolean {
  if (result.operation !== "correlate") return false;
  const size = result.columns.length - 1;
  if (size < 2 || size > MAX_HEATMAP_COLUMNS || result.rows.length !== size) return false;
  return result.rows.every((row) => row.length === size + 1 && typeof row[0] === "string");
}

/**
 * Heatmap of the backend's Pearson matrix.  Cells carry the backend values
 * unchanged; a null coefficient (e.g. a constant column) is passed as "-",
 * ECharts' marker for an empty cell, and labelled "—".
 */
export function buildCorrelationHeatmapOption(result: AnalysisResult): EChartsOption {
  const names = result.columns.slice(1);
  const data: [number, number, number | "-"][] = [];
  result.rows.forEach((row, y) => {
    names.forEach((_, x) => {
      const value = row[x + 1];
      data.push([x, y, typeof value === "number" ? value : "-"]);
    });
  });
  const showLabels = names.length <= 12;
  return {
    tooltip: { position: "top" },
    grid: { left: 8, right: 8, top: 8, bottom: 64, containLabel: true },
    xAxis: { type: "category", data: names, axisLabel: { interval: 0, rotate: 45 }, splitArea: { show: true } },
    yAxis: { type: "category", data: names, inverse: true, axisLabel: { interval: 0 }, splitArea: { show: true } },
    visualMap: {
      min: -1,
      max: 1,
      calculable: true,
      orient: "horizontal",
      left: "center",
      bottom: 0,
      inRange: { color: ["#2563eb", "#f8fafc", "#dc2626"] },
    },
    series: [
      {
        type: "heatmap",
        name: "Pearson correlation",
        data,
        label: {
          show: showLabels,
          formatter: (params) => {
            const cell = (params as { value?: unknown }).value;
            const value = Array.isArray(cell) ? cell[2] : undefined;
            return typeof value === "number" ? value.toFixed(2) : "—";
          },
        },
        emphasis: { itemStyle: { borderColor: "#0f172a", borderWidth: 1 } },
      },
    ],
  };
}
