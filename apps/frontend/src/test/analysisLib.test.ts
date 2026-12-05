import { describe, it, expect } from "vitest";
import {
  AGGREGATION_FUNCTIONS,
  MAX_BAR_CHART_GROUPS,
  MAX_HEATMAP_COLUMNS,
  NULL_DISPLAY,
  OPERATORS_BY_TYPE,
  REQUEST_LIMITS,
  aggregateChartSpec,
  buildAggregateBarOption,
  buildCorrelationHeatmapOption,
  columnsForFunction,
  defaultAlias,
  describeAnalysisError,
  describeTruncation,
  formatCell,
  formatDuration,
  formatTimestamp,
  getRequestIssues,
  groupByFromParameters,
  isFunctionAllowed,
  isHeatmapRenderable,
  numericColumns,
  operatorNeedsValue,
  operatorsForType,
  parseFilterValue,
  resultColumnLabel,
} from "@/lib/analysis";
import { ApiError } from "@/services/api";
import type { AnalysisRequest, AnalysisResult } from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";

function column(name: string, logical_type: ColumnProfile["logical_type"]): ColumnProfile {
  return {
    name,
    logical_type,
    row_count: 4,
    non_null_count: 4,
    missing_count: 0,
    missing_percentage: 0,
    unique_count: 4,
    unique_percentage: 100,
  };
}

const COLUMNS: ColumnProfile[] = [
  column("region", "categorical"),
  column("revenue", "numeric"),
  column("note", "text"),
  column("units", "numeric"),
  column("active", "boolean"),
  column("joined_at", "datetime"),
];

function result(overrides: Partial<AnalysisResult>): AnalysisResult {
  return {
    operation: "filter",
    columns: [],
    rows: [],
    row_count: 0,
    truncated: false,
    truncation_reason: null,
    result_limit: 10000,
    execution_ms: 3.2,
    ...overrides,
  };
}

// Results as returned by the M5 API for a 4-row sales CSV.
const AGGREGATE_RESULT = result({
  operation: "aggregate",
  columns: ["region", "total"],
  rows: [
    ["East", 40.25],
    ["North", 40.5],
    ["South", 20.0],
  ],
  row_count: 3,
});

const CORRELATE_RESULT = result({
  operation: "correlate",
  columns: ["column", "revenue", "units"],
  rows: [
    ["revenue", 1.0, 0.999854101183224],
    ["units", 0.999854101183224, 1.0],
  ],
  row_count: 2,
  result_limit: null,
});

// ---------------------------------------------------------------------------
// Mirrored backend rules
// ---------------------------------------------------------------------------

describe("operator and function rules", () => {
  it("offers only the operators the backend allows per type", () => {
    expect(operatorsForType("numeric")).not.toContain("contains");
    expect(operatorsForType("text")).toContain("contains");
    expect(operatorsForType("text")).not.toContain("gt");
    expect(operatorsForType("boolean")).toEqual(["eq", "neq", "is_null", "is_not_null"]);
    expect([...operatorsForType("datetime")].sort()).toEqual([...operatorsForType("numeric")].sort());
    for (const operators of Object.values(OPERATORS_BY_TYPE)) {
      expect(operators).toContain("is_null");
      expect(operators).toContain("is_not_null");
    }
  });

  it("knows which operators take no value", () => {
    expect(operatorNeedsValue("is_null")).toBe(false);
    expect(operatorNeedsValue("is_not_null")).toBe(false);
    expect(operatorNeedsValue("eq")).toBe(true);
    expect(operatorNeedsValue("contains")).toBe(true);
  });

  it("restricts arithmetic aggregations to numeric columns", () => {
    expect(AGGREGATION_FUNCTIONS).toHaveLength(8);
    for (const fn of ["SUM", "AVG", "MEDIAN", "STDDEV"] as const) {
      expect(columnsForFunction(fn, COLUMNS).map((c) => c.name)).toEqual(["revenue", "units"]);
      expect(isFunctionAllowed(fn, "text")).toBe(false);
    }
    for (const fn of ["COUNT", "DISTINCT_COUNT", "MIN", "MAX"] as const) {
      expect(columnsForFunction(fn, COLUMNS)).toHaveLength(COLUMNS.length);
    }
  });

  it("lists numeric columns in profile order", () => {
    expect(numericColumns(COLUMNS)).toEqual(["revenue", "units"]);
    expect(numericColumns([])).toEqual([]);
  });

  it("predicts the backend's default aggregation alias", () => {
    expect(defaultAlias("SUM", "revenue")).toBe("sum_revenue");
    expect(defaultAlias("DISTINCT_COUNT", "region")).toBe("distinct_count_region");
  });
});

// ---------------------------------------------------------------------------
// Filter value parsing
// ---------------------------------------------------------------------------

describe("parseFilterValue", () => {
  it("sends numbers for numeric columns", () => {
    expect(parseFilterValue("20", "numeric")).toEqual({ ok: true, value: 20 });
    expect(parseFilterValue(" -1.5e3 ", "numeric")).toEqual({ ok: true, value: -1500 });
    expect(parseFilterValue(".5", "numeric")).toEqual({ ok: true, value: 0.5 });
  });

  it.each(["abc", "0x10", "Infinity", "NaN", "1,000", "1e999"])(
    "rejects %j for numeric columns",
    (raw) => {
      expect(parseFilterValue(raw, "numeric")).toEqual({ ok: false, message: "Enter a number." });
    },
  );

  it("sends booleans for boolean columns", () => {
    expect(parseFilterValue("true", "boolean")).toEqual({ ok: true, value: true });
    expect(parseFilterValue("false", "boolean")).toEqual({ ok: true, value: false });
    expect(parseFilterValue("yes", "boolean").ok).toBe(false);
  });

  it("passes datetime text through for the backend to validate", () => {
    expect(parseFilterValue("2024-01-31", "datetime")).toEqual({ ok: true, value: "2024-01-31" });
    expect(parseFilterValue("2024-01-31T09:30", "datetime")).toEqual({
      ok: true,
      value: "2024-01-31T09:30",
    });
  });

  it("keeps text exactly as typed, within the length limit", () => {
    expect(parseFilterValue(" North ", "categorical")).toEqual({ ok: true, value: " North " });
    expect(parseFilterValue("x".repeat(REQUEST_LIMITS.filterStringLength), "text").ok).toBe(true);
    expect(parseFilterValue("x".repeat(REQUEST_LIMITS.filterStringLength + 1), "text")).toEqual({
      ok: false,
      message: "Use at most 1000 characters.",
    });
  });

  it("requires a value", () => {
    for (const type of ["numeric", "text", "boolean", "datetime", "categorical"] as const) {
      expect(parseFilterValue("   ", type)).toEqual({ ok: false, message: "Enter a value." });
    }
  });
});

// ---------------------------------------------------------------------------
// Request completeness
// ---------------------------------------------------------------------------

describe("getRequestIssues", () => {
  it.each<AnalysisRequest>([
    { operation: "filter", conditions: [{ column: "revenue", operator: "gte", value: 20 }] },
    { operation: "filter", conditions: [{ column: "note", operator: "is_null" }] },
    { operation: "filter", conditions: [{ column: "active", operator: "eq", value: false }] },
    { operation: "sort", columns: [{ column: "revenue", direction: "desc" }] },
    { operation: "aggregate", aggregations: [{ function: "COUNT", column: "region" }] },
    {
      operation: "aggregate",
      group_by: ["region"],
      aggregations: [{ function: "SUM", column: "revenue", alias: "total" }],
    },
    { operation: "describe" },
    { operation: "describe", columns: null },
    { operation: "describe", columns: ["revenue"] },
    { operation: "correlate" },
    { operation: "correlate", columns: ["revenue", "units"] },
  ])("accepts a complete $operation request", (analysisRequest) => {
    expect(getRequestIssues(analysisRequest)).toEqual([]);
  });

  it("reports incomplete filter conditions", () => {
    expect(
      getRequestIssues({
        operation: "filter",
        conditions: [
          { column: "", operator: "eq", value: 1 },
          { column: "revenue", operator: "gt" },
          { column: "note", operator: "contains", value: "" },
          { column: "note", operator: "is_null", value: "x" },
        ],
      }),
    ).toEqual([
      "Condition 1: choose a column.",
      "Condition 2: enter a value.",
      "Condition 3: enter a value.",
      "Condition 4: 'is empty' takes no value.",
    ]);
    expect(getRequestIssues({ operation: "filter", conditions: [] })).toEqual([
      "Add at least one condition.",
    ]);
  });

  it("enforces the schema's row ceilings", () => {
    const condition = { column: "revenue", operator: "gt" as const, value: 1 };
    expect(
      getRequestIssues({ operation: "filter", conditions: Array(21).fill(condition) }),
    ).toContain("Use at most 20 conditions.");
    expect(
      getRequestIssues({ operation: "sort", columns: Array(11).fill({ column: "revenue" }) }),
    ).toContain("Sort by at most 10 columns.");
    expect(
      getRequestIssues({
        operation: "aggregate",
        group_by: ["a", "b", "c", "d", "e", "f"],
        aggregations: Array(21).fill({ function: "COUNT", column: "region" }),
      }),
    ).toEqual(["Group by at most 5 columns.", "Use at most 20 aggregations."]);
  });

  it("reports incomplete sort and aggregate requests", () => {
    expect(getRequestIssues({ operation: "sort", columns: [] })).toEqual([
      "Add at least one sort column.",
    ]);
    expect(getRequestIssues({ operation: "sort", columns: [{ column: "" }] })).toEqual([
      "Sort column 1: choose a column.",
    ]);
    expect(
      getRequestIssues({
        operation: "aggregate",
        aggregations: [
          { function: "SUM", column: "" },
          { function: "COUNT", column: "region", alias: "  " },
        ],
      }),
    ).toEqual(["Aggregation 1: choose a column.", "Aggregation 2: the name cannot be blank."]);
    expect(getRequestIssues({ operation: "aggregate", aggregations: [] })).toEqual([
      "Add at least one aggregation.",
    ]);
  });

  it("requires enough columns for describe and correlate when chosen explicitly", () => {
    expect(getRequestIssues({ operation: "describe", columns: [] })).toEqual([
      "Choose at least one column, or use all numeric columns.",
    ]);
    expect(getRequestIssues({ operation: "correlate", columns: ["revenue"] })).toEqual([
      "Choose at least two columns, or use all numeric columns.",
    ]);
  });
});

// ---------------------------------------------------------------------------
// Formatting
// ---------------------------------------------------------------------------

describe("formatting", () => {
  it("formats cells without changing values", () => {
    expect(formatCell(null)).toBe(NULL_DISPLAY);
    expect(formatCell(true)).toBe("true");
    expect(formatCell(false)).toBe("false");
    expect(formatCell("North")).toBe("North");
    expect(formatCell("2024-01-02T03:04:05")).toBe("2024-01-02T03:04:05");
    expect(formatCell(1234567, "en-US")).toBe("1,234,567");
    expect(formatCell(0.999854101183224, "en-US")).toBe("0.999854");
    expect(formatCell(-12.814989595521853, "en-US")).toBe("-12.81499");
    expect(formatCell(0, "en-US")).toBe("0");
  });

  it("shows UTC timestamps in the requested time zone", () => {
    expect(
      formatTimestamp("2026-12-05T13:34:49.359689Z", { locale: "en-US", timeZone: "UTC" }),
    ).toBe("Dec 5, 2026, 1:34:49 PM");
    expect(
      formatTimestamp("2026-12-05T13:34:49.359689Z", {
        locale: "en-US",
        timeZone: "Asia/Colombo",
      }),
    ).toBe("Dec 5, 2026, 7:04:49 PM");
    expect(formatTimestamp(null)).toBe("—");
    expect(formatTimestamp("not a date")).toBe("not a date");
  });

  it("formats execution time", () => {
    expect(formatDuration(3.21)).toBe("3.2 ms");
    expect(formatDuration(12.4)).toBe("12 ms");
    expect(formatDuration(1534)).toBe("1.53 s");
  });

  it("relabels describe headers only", () => {
    expect(resultColumnLabel("describe", "std", 4)).toBe("Std dev");
    expect(resultColumnLabel("describe", "q1", 7)).toBe("Q1");
    expect(resultColumnLabel("aggregate", "std", 1)).toBe("std");
    expect(resultColumnLabel("correlate", "column", 0)).toBe("");
    expect(resultColumnLabel("correlate", "revenue", 1)).toBe("revenue");
    expect(resultColumnLabel("filter", "column", 0)).toBe("column");
  });

  it("explains truncation", () => {
    expect(describeTruncation(AGGREGATE_RESULT)).toBeNull();
    expect(
      describeTruncation(
        result({ truncated: true, truncation_reason: "row_limit", row_count: 10000, result_limit: 10000 }),
      ),
    ).toBe("Showing the first 10,000 rows — results are limited to 10,000 rows. Add filters to narrow it.");
    expect(
      describeTruncation(result({ truncated: true, truncation_reason: "byte_limit", row_count: 812 })),
    ).toBe(
      "Showing 812 rows — the result was trimmed to stay within the size limit. Add filters to narrow it.",
    );
  });
});

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

describe("describeAnalysisError", () => {
  const RECORD = "53a38e03-3312-4489-8e93-dde52e80703f";

  it("shows backend validation messages without touching history", () => {
    const info = describeAnalysisError(
      new ApiError(400, "Column 'nope' does not exist in this dataset."),
      "submit",
    );
    expect(info).toEqual({
      kind: "validation",
      message: "Column 'nope' does not exist in this dataset.",
      refreshHistory: false,
    });
    expect(
      describeAnalysisError(new ApiError(422, "conditions.0.operator: Field required"), "submit").kind,
    ).toBe("validation");
  });

  it("treats a 404 without a record as a missing dataset", () => {
    expect(describeAnalysisError(new ApiError(404, "Dataset x not found."), "submit")).toEqual({
      kind: "dataset_not_found",
      message: "This dataset no longer exists.",
      refreshHistory: false,
    });
    expect(describeAnalysisError(new ApiError(404, "Dataset x not found."), "history").kind).toBe(
      "dataset_not_found",
    );
  });

  it("treats errors with a record id as a failed record", () => {
    for (const status of [404, 422, 500]) {
      const info = describeAnalysisError(
        new ApiError(status, "The dataset's stored file could not be found.", {
          analysisRecordId: RECORD,
        }),
        "submit",
      );
      expect(info).toEqual({
        kind: "record_failed",
        message: "The dataset's stored file could not be found.",
        recordId: RECORD,
        refreshHistory: true,
      });
    }
  });

  it("explains 409, 503 and 504", () => {
    expect(
      describeAnalysisError(
        new ApiError(409, "The analysis was deleted before it completed.", { analysisRecordId: RECORD }),
        "submit",
      ),
    ).toEqual({
      kind: "deleted_during_run",
      message: "The analysis was deleted before it completed.",
      recordId: RECORD,
      refreshHistory: true,
    });

    const busy = describeAnalysisError(
      new ApiError(503, "busy", { retryAfterSeconds: 5 }),
      "submit",
    );
    expect(busy).toEqual({
      kind: "busy",
      message: "The server is busy running other analyses. Try again in 5 seconds.",
      retryAfterSeconds: 5,
      refreshHistory: false,
    });
    expect(describeAnalysisError(new ApiError(503, "busy", { retryAfterSeconds: 1 }), "submit").message).toBe(
      "The server is busy running other analyses. Try again in 1 second.",
    );
    expect(describeAnalysisError(new ApiError(503, "busy"), "submit").message).toBe(
      "The server is busy running other analyses. Try again shortly.",
    );

    expect(
      describeAnalysisError(
        new ApiError(504, "The analysis exceeded the time limit of 30 seconds.", {
          analysisRecordId: RECORD,
        }),
        "submit",
      ),
    ).toEqual({
      kind: "timeout",
      message:
        "The analysis exceeded the time limit of 30 seconds. Try narrowing it with filters or fewer columns.",
      recordId: RECORD,
      refreshHistory: true,
    });
  });

  it("distinguishes a deleted analysis when loading or deleting", () => {
    expect(describeAnalysisError(new ApiError(404, "Analysis x not found."), "load")).toEqual({
      kind: "analysis_not_found",
      message: "This analysis has been deleted.",
      refreshHistory: true,
    });
    expect(describeAnalysisError(new ApiError(404, "Analysis x not found."), "delete").message).toBe(
      "This analysis was already deleted.",
    );
  });

  it("handles server, network and unknown errors", () => {
    expect(
      describeAnalysisError(new ApiError(500, "An unexpected error occurred. Please try again later."), "submit"),
    ).toEqual({
      kind: "server",
      message: "An unexpected error occurred. Please try again later.",
      refreshHistory: false,
    });
    expect(
      describeAnalysisError(
        new ApiError(0, "Cannot reach the server. Check that the backend is running."),
        "history",
      ),
    ).toEqual({
      kind: "network",
      message: "Cannot reach the server. Check that the backend is running.",
      refreshHistory: false,
    });
    expect(describeAnalysisError(new TypeError("boom"), "submit")).toEqual({
      kind: "unknown",
      message: "An unexpected error occurred. Please try again.",
      refreshHistory: false,
    });
    expect(describeAnalysisError(new ApiError(418, "teapot"), "submit").kind).toBe("unknown");
  });
});

// ---------------------------------------------------------------------------
// Charts
// ---------------------------------------------------------------------------

describe("aggregate bar chart", () => {
  it("reads group_by from stored parameters safely", () => {
    expect(groupByFromParameters({ operation: "aggregate", group_by: ["region"] })).toEqual(["region"]);
    expect(groupByFromParameters({ operation: "aggregate" })).toEqual([]);
    expect(groupByFromParameters({ group_by: "region" })).toEqual([]);
    expect(groupByFromParameters({ group_by: [1, 2] })).toEqual([]);
  });

  it("charts one group-by column with numeric aggregations", () => {
    expect(aggregateChartSpec(AGGREGATE_RESULT, ["region"])).toEqual({
      categoryIndex: 0,
      seriesIndexes: [1],
    });
  });

  it("skips non-numeric aggregation columns and keeps null gaps", () => {
    const mixed = result({
      operation: "aggregate",
      columns: ["region", "total", "max_note", "avg_units"],
      rows: [
        ["East", 40.25, "z", null],
        [null, 10, "a", 2.5],
      ],
      row_count: 2,
    });
    const spec = aggregateChartSpec(mixed, ["region"]);
    expect(spec).toEqual({ categoryIndex: 0, seriesIndexes: [1, 3] });
    const option = buildAggregateBarOption(mixed, spec!);
    expect(option.xAxis).toMatchObject({ type: "category", data: ["East", "null"], name: "region" });
    expect(option.series).toEqual([
      { type: "bar", name: "total", data: [40.25, 10] },
      { type: "bar", name: "avg_units", data: [null, 2.5] },
    ]);
    expect(option.legend).toBeDefined();
  });

  it("passes backend values to the chart unchanged", () => {
    const option = buildAggregateBarOption(AGGREGATE_RESULT, { categoryIndex: 0, seriesIndexes: [1] });
    expect(option.series).toEqual([{ type: "bar", name: "total", data: [40.25, 40.5, 20.0] }]);
    expect(option.legend).toBeUndefined();
  });

  it("declines to chart when a chart would not help", () => {
    expect(aggregateChartSpec(AGGREGATE_RESULT, [])).toBeNull();
    expect(aggregateChartSpec(AGGREGATE_RESULT, ["region", "product"])).toBeNull();
    expect(aggregateChartSpec({ ...AGGREGATE_RESULT, rows: [], row_count: 0 }, ["region"])).toBeNull();
    const tooMany = Array.from({ length: MAX_BAR_CHART_GROUPS + 1 }, (_, i) => [`g${i}`, i]);
    expect(aggregateChartSpec({ ...AGGREGATE_RESULT, rows: tooMany }, ["region"])).toBeNull();
    const textOnly = result({
      operation: "aggregate",
      columns: ["region", "min_note"],
      rows: [["East", "a"]],
      row_count: 1,
    });
    expect(aggregateChartSpec(textOnly, ["region"])).toBeNull();
    const allNull = { ...textOnly, rows: [["East", null]] };
    expect(aggregateChartSpec(allNull, ["region"])).toBeNull();
    expect(aggregateChartSpec(CORRELATE_RESULT, ["region"])).toBeNull();
  });
});

describe("correlation heatmap", () => {
  it("accepts a square correlate result", () => {
    expect(isHeatmapRenderable(CORRELATE_RESULT)).toBe(true);
  });

  it("rejects other shapes and oversized matrices", () => {
    expect(isHeatmapRenderable(AGGREGATE_RESULT)).toBe(false);
    expect(isHeatmapRenderable({ ...CORRELATE_RESULT, rows: CORRELATE_RESULT.rows.slice(1) })).toBe(false);
    expect(
      isHeatmapRenderable({ ...CORRELATE_RESULT, columns: ["column", "revenue"], rows: [["revenue", 1]] }),
    ).toBe(false);
    const n = MAX_HEATMAP_COLUMNS + 1;
    const names = Array.from({ length: n }, (_, i) => `c${i}`);
    const big = result({
      operation: "correlate",
      columns: ["column", ...names],
      rows: names.map((name) => [name, ...names.map(() => 0.5)]),
      row_count: n,
    });
    expect(isHeatmapRenderable(big)).toBe(false);
  });

  it("maps the backend matrix onto cells unchanged, nulls as empty cells", () => {
    const withNull = result({
      operation: "correlate",
      columns: ["column", "revenue", "flat"],
      rows: [
        ["revenue", 1.0, null],
        ["flat", null, null],
      ],
      row_count: 2,
    });
    const option = buildCorrelationHeatmapOption(withNull);
    expect(option.xAxis).toMatchObject({ data: ["revenue", "flat"] });
    expect(option.yAxis).toMatchObject({ data: ["revenue", "flat"], inverse: true });
    expect(option.visualMap).toMatchObject({ min: -1, max: 1 });
    const [series] = option.series as [{ data: unknown[]; label: { formatter: (p: unknown) => string } }];
    expect(series.data).toEqual([
      [0, 0, 1.0],
      [1, 0, "-"],
      [0, 1, "-"],
      [1, 1, "-"],
    ]);
    expect(series.label.formatter({ value: [0, 0, 0.999854101183224] })).toBe("1.00");
    expect(series.label.formatter({ value: [1, 0, "-"] })).toBe("—");
  });

  it("keeps exact coefficients in the data", () => {
    const option = buildCorrelationHeatmapOption(CORRELATE_RESULT);
    const [series] = option.series as [{ data: unknown[] }];
    expect(series.data).toContainEqual([1, 0, 0.999854101183224]);
    expect(series.data).toContainEqual([0, 1, 0.999854101183224]);
  });
});
