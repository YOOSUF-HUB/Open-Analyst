import { describe, it, expect } from "vitest";
import {
  buildAggregateRequest,
  buildCorrelateRequest,
  buildDescribeRequest,
  buildFilterRequest,
  buildRequest,
  buildSortRequest,
  initialDrafts,
  newAggregation,
  newFilterCondition,
  newSortColumn,
  type AggregationDraft,
  type FilterConditionDraft,
} from "@/components/analysis/forms/drafts";
import type { ColumnProfile } from "@/types/dataset";

function column(name: string, logical_type: ColumnProfile["logical_type"]): ColumnProfile {
  return {
    name,
    logical_type,
    row_count: 10,
    non_null_count: 10,
    missing_count: 0,
    missing_percentage: 0,
    unique_count: 10,
    unique_percentage: 100,
  };
}

const COLUMNS: ColumnProfile[] = [
  column("region", "categorical"),
  column("notes", "text"),
  column("active", "boolean"),
  column("order_date", "datetime"),
  column("revenue", "numeric"),
  column("units", "numeric"),
];

function condition(patch: Partial<FilterConditionDraft>): FilterConditionDraft {
  return { ...newFilterCondition(), ...patch };
}

function aggregation(patch: Partial<AggregationDraft>): AggregationDraft {
  return { ...newAggregation(), ...patch };
}

describe("initialDrafts", () => {
  it("starts every operation with one empty row and 'all columns' selections", () => {
    const drafts = initialDrafts();
    expect(drafts.filter.conditions).toHaveLength(1);
    expect(drafts.sort.columns).toHaveLength(1);
    expect(drafts.aggregate).toMatchObject({ groupBy: [] });
    expect(drafts.aggregate.aggregations).toHaveLength(1);
    expect(drafts.describe.columns).toBeNull();
    expect(drafts.correlate.columns).toBeNull();
  });

  it("gives every row a distinct id", () => {
    const a = initialDrafts();
    const b = initialDrafts();
    const ids = [a.filter.conditions[0].id, b.filter.conditions[0].id, a.sort.columns[0].id];
    expect(new Set(ids).size).toBe(3);
  });
});

describe("buildFilterRequest", () => {
  it("sends numbers as numbers and booleans as booleans", () => {
    const { request, issues } = buildFilterRequest(
      {
        conditions: [
          condition({ column: "revenue", operator: "gte", value: "1e3" }),
          condition({ column: "active", operator: "eq", value: "false" }),
        ],
      },
      COLUMNS,
    );
    expect(issues).toEqual([]);
    expect(request).toEqual({
      operation: "filter",
      conditions: [
        { column: "revenue", operator: "gte", value: 1000 },
        { column: "active", operator: "eq", value: false },
      ],
    });
  });

  it("sends text values unchanged, including surrounding spaces", () => {
    const { request } = buildFilterRequest(
      { conditions: [condition({ column: "region", operator: "contains", value: " North " })] },
      COLUMNS,
    );
    expect(request.conditions[0]).toEqual({ column: "region", operator: "contains", value: " North " });
  });

  it("joins a datetime date and optional time without an offset", () => {
    const dateOnly = buildFilterRequest(
      { conditions: [condition({ column: "order_date", operator: "gt", value: "2024-01-31" })] },
      COLUMNS,
    );
    expect(dateOnly.request.conditions[0].value).toBe("2024-01-31");

    const withTime = buildFilterRequest(
      {
        conditions: [
          condition({ column: "order_date", operator: "lt", value: "2024-01-31", time: "09:30" }),
        ],
      },
      COLUMNS,
    );
    expect(withTime.issues).toEqual([]);
    expect(withTime.request.conditions[0].value).toBe("2024-01-31T09:30");
  });

  it("needs a date when only a time is given", () => {
    const { issues } = buildFilterRequest(
      { conditions: [condition({ column: "order_date", operator: "eq", time: "09:30" })] },
      COLUMNS,
    );
    expect(issues).toEqual(["Condition 1: enter a value."]);
  });

  it("omits the value for is_null / is_not_null even if one was typed earlier", () => {
    const { request, issues } = buildFilterRequest(
      { conditions: [condition({ column: "revenue", operator: "is_null", value: "12" })] },
      COLUMNS,
    );
    expect(issues).toEqual([]);
    expect(request.conditions[0]).toEqual({ column: "revenue", operator: "is_null" });
    expect("value" in request.conditions[0]).toBe(false);
  });

  it("reports each problem once", () => {
    const { issues } = buildFilterRequest(
      {
        conditions: [
          condition({}),
          condition({ column: "revenue", operator: "eq", value: "" }),
          condition({ column: "units", operator: "eq", value: "abc" }),
          condition({ column: "active", operator: "eq", value: "yes" }),
          condition({ column: "notes", operator: "eq", value: "x".repeat(1001) }),
        ],
      },
      COLUMNS,
    );
    expect(issues).toEqual([
      "Condition 1: choose a column.",
      "Condition 2: enter a value.",
      "Condition 3: enter a number.",
      "Condition 4: choose true or false.",
      "Condition 5: use at most 1000 characters.",
    ]);
  });

  it("treats a column missing from the profile as unchosen", () => {
    const { issues } = buildFilterRequest(
      { conditions: [condition({ column: "gone", operator: "eq", value: "1" })] },
      COLUMNS,
    );
    expect(issues).toEqual(["Condition 1: choose a column."]);
  });

  it("requires at least one condition", () => {
    expect(buildFilterRequest({ conditions: [] }, COLUMNS).issues).toEqual([
      "Add at least one condition.",
    ]);
  });
});

describe("buildSortRequest", () => {
  it("builds columns with directions", () => {
    const { request, issues } = buildSortRequest({
      columns: [
        { ...newSortColumn(), column: "revenue", direction: "desc" },
        { ...newSortColumn(), column: "region" },
      ],
    });
    expect(issues).toEqual([]);
    expect(request).toEqual({
      operation: "sort",
      columns: [
        { column: "revenue", direction: "desc" },
        { column: "region", direction: "asc" },
      ],
    });
  });

  it("flags an unchosen column", () => {
    expect(buildSortRequest({ columns: [newSortColumn()] }).issues).toEqual([
      "Sort column 1: choose a column.",
    ]);
  });
});

describe("buildAggregateRequest", () => {
  it("omits blank aliases and trims the others", () => {
    const { request, issues } = buildAggregateRequest(
      {
        groupBy: ["region"],
        aggregations: [
          aggregation({ function: "SUM", column: "revenue", alias: "   " }),
          aggregation({ function: "COUNT", column: "region", alias: "  orders " }),
        ],
      },
      COLUMNS,
    );
    expect(issues).toEqual([]);
    expect(request).toEqual({
      operation: "aggregate",
      group_by: ["region"],
      aggregations: [
        { function: "SUM", column: "revenue" },
        { function: "COUNT", column: "region", alias: "orders" },
      ],
    });
    expect("alias" in request.aggregations[0]).toBe(false);
  });

  it("flags duplicate output names, including the backend's default names", () => {
    const { issues } = buildAggregateRequest(
      {
        groupBy: [],
        aggregations: [
          aggregation({ function: "SUM", column: "revenue" }),
          aggregation({ function: "SUM", column: "revenue" }),
          aggregation({ function: "AVG", column: "units", alias: "sum_revenue" }),
          aggregation({ function: "SUM", column: "revenue", alias: "total" }),
        ],
      },
      COLUMNS,
    );
    expect(issues).toEqual([
      "Aggregation 2: the name 'sum_revenue' is already used.",
      "Aggregation 3: the name 'sum_revenue' is already used.",
    ]);
  });

  it("flags a numeric-only function on a non-numeric column", () => {
    const { issues } = buildAggregateRequest(
      { groupBy: [], aggregations: [aggregation({ function: "AVG", column: "region" })] },
      COLUMNS,
    );
    expect(issues).toEqual(["Aggregation 1: Average needs a numeric column."]);
  });

  it("allows no group-by columns but needs an aggregation with a column", () => {
    expect(buildAggregateRequest({ groupBy: [], aggregations: [newAggregation()] }, COLUMNS).issues).toEqual(
      ["Aggregation 1: choose a column."],
    );
    expect(buildAggregateRequest({ groupBy: [], aggregations: [] }, COLUMNS).issues).toEqual([
      "Add at least one aggregation.",
    ]);
  });

  it("copies group_by rather than sharing the draft array", () => {
    const groupBy = ["region"];
    const { request } = buildAggregateRequest(
      { groupBy, aggregations: [aggregation({ column: "region" })] },
      COLUMNS,
    );
    expect(request.group_by).toEqual(groupBy);
    expect(request.group_by).not.toBe(groupBy);
  });
});

describe("buildDescribeRequest / buildCorrelateRequest", () => {
  it("sends null for all numeric columns and a list for picked ones", () => {
    expect(buildDescribeRequest({ columns: null }, COLUMNS)).toEqual({
      request: { operation: "describe", columns: null },
      issues: [],
    });
    expect(buildCorrelateRequest({ columns: ["revenue", "units"] }, COLUMNS)).toEqual({
      request: { operation: "correlate", columns: ["revenue", "units"] },
      issues: [],
    });
  });

  it("does not send a method for correlate (the backend defaults to pearson)", () => {
    expect("method" in buildCorrelateRequest({ columns: null }, COLUMNS).request).toBe(false);
  });

  it("needs enough picked columns", () => {
    expect(buildDescribeRequest({ columns: [] }, COLUMNS).issues).toEqual([
      "Choose at least one column, or use all numeric columns.",
    ]);
    expect(buildCorrelateRequest({ columns: ["revenue"] }, COLUMNS).issues).toEqual([
      "Choose at least two columns, or use all numeric columns.",
    ]);
  });

  it("explains when the dataset lacks numeric columns", () => {
    const textOnly = [column("region", "categorical")];
    const oneNumeric = [column("region", "categorical"), column("revenue", "numeric")];
    expect(buildDescribeRequest({ columns: null }, textOnly).issues).toEqual([
      "This dataset has no numeric columns to describe.",
    ]);
    expect(buildCorrelateRequest({ columns: null }, oneNumeric).issues).toEqual([
      "Correlation needs at least two numeric columns.",
    ]);
  });
});

describe("buildRequest", () => {
  it("builds the selected operation's draft", () => {
    const drafts = initialDrafts();
    expect(buildRequest("describe", drafts, COLUMNS).request).toEqual({
      operation: "describe",
      columns: null,
    });
    expect(buildRequest("filter", drafts, COLUMNS).request.operation).toBe("filter");
    expect(buildRequest("sort", drafts, COLUMNS).request.operation).toBe("sort");
    expect(buildRequest("aggregate", drafts, COLUMNS).request.operation).toBe("aggregate");
    expect(buildRequest("correlate", drafts, COLUMNS).request.operation).toBe("correlate");
  });
});
