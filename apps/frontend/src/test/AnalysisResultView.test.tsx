import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { EChartsOption } from "echarts";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { AnalysisResultView } from "@/components/analysis/AnalysisResultView";
import { AnalysisStatusBadge } from "@/components/analysis/AnalysisStatusBadge";
import { ResultTable } from "@/components/analysis/ResultTable";
import { formatCell, formatTimestamp } from "@/lib/analysis";
import type { AnalysisRecordResponse, AnalysisResult, ResultValue } from "@/types/analysis";

// jsdom has no canvas: record the option each chart receives instead of drawing it.
const { chartOptions } = vi.hoisted(() => ({ chartOptions: [] as EChartsOption[] }));
vi.mock("echarts-for-react", () => ({
  default: ({ option }: { option: EChartsOption }) => {
    chartOptions.push(option);
    return <div data-testid="echarts" />;
  },
}));

const DATASET_ID = "15642839-a27c-43fc-9c3c-1455266ffb65";
const CREATED = "2026-12-05T13:34:49.359689Z";
const COMPLETED = "2026-12-05T13:34:49.386233Z";

function result(overrides: Partial<AnalysisResult>): AnalysisResult {
  return {
    operation: "filter",
    columns: [],
    rows: [],
    row_count: 0,
    truncated: false,
    truncation_reason: null,
    result_limit: 10000,
    execution_ms: 12.4,
    ...overrides,
  };
}

function record(
  resultValue: AnalysisResult | null,
  overrides: Partial<AnalysisRecordResponse> = {},
): AnalysisRecordResponse {
  const operation = resultValue?.operation ?? "filter";
  return {
    record_id: "aeeab835-2462-4372-a13e-b78bc1858926",
    dataset_id: DATASET_ID,
    operation,
    parameters: { operation },
    status: "completed",
    result: resultValue,
    error_message: null,
    created_at: CREATED,
    updated_at: COMPLETED,
    completed_at: COMPLETED,
    ...overrides,
  };
}

// Results as returned by the M5 API for a 4-row sales CSV.
const FILTER_RESULT = result({
  columns: ["order_id", "region", "revenue", "active", "order_date"],
  rows: [
    [1, "North", 1234.5, true, "2024-01-05T00:00:00"],
    [3, null, 20.0, false, "2024-02-11T00:00:00"],
  ],
  row_count: 2,
});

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

const AGGREGATE_PARAMETERS = {
  operation: "aggregate",
  group_by: ["region"],
  aggregations: [{ function: "SUM", column: "revenue", alias: "total" }],
};

const DESCRIBE_RESULT = result({
  operation: "describe",
  columns: ["column", "count", "mean", "median", "std", "min", "max", "q1", "q3"],
  rows: [["revenue", 4, 25.1875, 20.25, 12.69, 10.0, 40.5, 18.0, 27.4375]],
  row_count: 1,
  result_limit: null,
});

const CORRELATE_RESULT = result({
  operation: "correlate",
  columns: ["column", "revenue", "units", "flat"],
  rows: [
    ["revenue", 1.0, 0.999854101183224, null],
    ["units", 0.999854101183224, 1.0, null],
    ["flat", null, null, null],
  ],
  row_count: 3,
  result_limit: null,
});

function numberedRows(count: number): ResultValue[][] {
  return Array.from({ length: count }, (_, i) => [i + 1, `row ${i + 1}`]);
}

const table = () => screen.getByRole("table", { name: "Result table" });
const headerTexts = () =>
  within(table())
    .getAllByRole("columnheader")
    .map((cell) => cell.textContent);
const bodyRowCount = () => within(table()).getAllByRole("row").length - 1;

beforeEach(() => {
  chartOptions.length = 0;
});

// ---------------------------------------------------------------------------

describe("AnalysisResultView header", () => {
  it("shows the operation, status, local timestamps, execution time and row count", () => {
    render(<AnalysisResultView record={record(AGGREGATE_RESULT, { parameters: AGGREGATE_PARAMETERS })} />);
    const view = screen.getByRole("region", { name: "Analysis result" });
    expect(within(view).getByRole("heading", { name: "Aggregate" })).toBeInTheDocument();
    expect(within(view).getByText("Completed")).toBeInTheDocument();
    expect(within(view).getByText("Started:").nextSibling).toHaveTextContent(formatTimestamp(CREATED));
    expect(within(view).getByText("Completed:").nextSibling).toHaveTextContent(
      formatTimestamp(COMPLETED),
    );
    expect(within(view).getByText("12 ms")).toBeInTheDocument();
    expect(within(view).getByText("Rows:").nextSibling).toHaveTextContent("3");
  });
});

describe("result tables", () => {
  it("renders filter rows positionally with nulls, booleans and numbers formatted", () => {
    render(<AnalysisResultView record={record(FILTER_RESULT)} />);
    expect(headerTexts()).toEqual(["order_id", "region", "revenue", "active", "order_date"]);
    expect(bodyRowCount()).toBe(2);
    const cells = within(within(table()).getAllByRole("row")[2]).getAllByRole("cell");
    expect(cells.map((cell) => cell.textContent)).toEqual([
      "3",
      "null",
      formatCell(20),
      "false",
      "2024-02-11T00:00:00",
    ]);
    expect(cells[1]).toHaveClass("italic");
    expect(screen.getByText(formatCell(1234.5))).toHaveClass("text-right");
    expect(screen.queryByTestId("echarts")).not.toBeInTheDocument();
  });

  it("shows readable describe headers and labels each row by its column", () => {
    render(<AnalysisResultView record={record(DESCRIBE_RESULT)} />);
    expect(headerTexts()).toEqual(["Column", "Count", "Mean", "Median", "Std dev", "Min", "Max", "Q1", "Q3"]);
    expect(within(table()).getByRole("rowheader", { name: "revenue" })).toBeInTheDocument();
    expect(screen.getByText(formatCell(25.1875))).toBeInTheDocument();
    expect(screen.queryByTestId("echarts")).not.toBeInTheDocument();
  });

  it("renders duplicate result column names without key warnings", () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <ResultTable
        result={result({
          operation: "aggregate",
          columns: ["n", "n"],
          rows: [
            [1, 2],
            [1, 2],
          ],
          row_count: 2,
        })}
      />,
    );
    expect(headerTexts()).toEqual(["n", "n"]);
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });

  it("shows an empty message instead of a table", () => {
    const { rerender } = render(<AnalysisResultView record={record(result({ columns: ["a"] }))} />);
    expect(screen.getByText("No rows matched.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();

    rerender(
      <AnalysisResultView
        record={record(result({ operation: "aggregate", columns: ["region", "total"] }), {
          parameters: AGGREGATE_PARAMETERS,
        })}
      />,
    );
    expect(screen.getByText("No results.")).toBeInTheDocument();
    expect(screen.queryByTestId("echarts")).not.toBeInTheDocument();
  });
});

describe("ResultTable paging", () => {
  it("shows 100 rows per page and pages through the returned rows", async () => {
    const user = userEvent.setup();
    render(<ResultTable result={result({ columns: ["id", "label"], rows: numberedRows(250), row_count: 250 })} />);
    const previous = screen.getByRole("button", { name: "Previous" });
    const next = screen.getByRole("button", { name: "Next" });

    expect(bodyRowCount()).toBe(100);
    expect(screen.getByText("Rows 1–100 of 250")).toBeInTheDocument();
    expect(previous).toBeDisabled();

    await user.click(next);
    expect(screen.getByText("Rows 101–200 of 250")).toBeInTheDocument();
    expect(screen.getByText("row 101")).toBeInTheDocument();

    await user.click(next);
    expect(screen.getByText("Rows 201–250 of 250")).toBeInTheDocument();
    expect(bodyRowCount()).toBe(50);
    expect(next).toBeDisabled();

    await user.click(previous);
    expect(screen.getByText("Rows 101–200 of 250")).toBeInTheDocument();
  });

  it("starts a new result on its first page", async () => {
    const user = userEvent.setup();
    const first = result({ columns: ["id", "label"], rows: numberedRows(250), row_count: 250 });
    const { rerender } = render(<ResultTable result={first} />);
    await user.click(screen.getByRole("button", { name: "Next" }));

    rerender(<ResultTable result={{ ...first, rows: numberedRows(150), row_count: 150 }} />);
    expect(screen.getByText("Rows 1–100 of 150")).toBeInTheDocument();
  });

  it("has no pager for 100 rows or fewer", () => {
    render(<ResultTable result={result({ columns: ["id", "label"], rows: numberedRows(100), row_count: 100 })} />);
    expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();
  });
});

describe("charts", () => {
  it("draws an aggregate bar chart from the backend values for one group-by column", () => {
    render(<AnalysisResultView record={record(AGGREGATE_RESULT, { parameters: AGGREGATE_PARAMETERS })} />);
    expect(screen.getByRole("region", { name: "Aggregate chart" })).toBeInTheDocument();
    expect(chartOptions).toHaveLength(1);
    expect(chartOptions[0].series).toEqual([
      { type: "bar", name: "total", data: [40.25, 40.5, 20.0] },
    ]);
    expect(table()).toBeInTheDocument();
  });

  it("shows only the table for aggregates without exactly one group-by column", () => {
    const twoGroups = result({
      operation: "aggregate",
      columns: ["region", "product", "total"],
      rows: [["East", "A", 1]],
      row_count: 1,
    });
    render(
      <AnalysisResultView
        record={record(twoGroups, { parameters: { ...AGGREGATE_PARAMETERS, group_by: ["region", "product"] } })}
      />,
    );
    expect(screen.queryByRole("region", { name: "Aggregate chart" })).not.toBeInTheDocument();
    expect(table()).toBeInTheDocument();
  });

  it("draws a correlation heatmap with backend values unchanged, plus the table", () => {
    render(<AnalysisResultView record={record(CORRELATE_RESULT)} />);
    expect(screen.getByRole("region", { name: "Correlation heatmap" })).toBeInTheDocument();
    const series = chartOptions[0].series as { data: unknown[] }[];
    expect(series[0].data).toContainEqual([1, 0, 0.999854101183224]);
    expect(series[0].data).toContainEqual([2, 0, "-"]);

    expect(headerTexts()).toEqual(["Column", "revenue", "units", "flat"]);
    expect(within(table()).getAllByRole("rowheader").map((cell) => cell.textContent)).toEqual([
      "revenue",
      "units",
      "flat",
    ]);
  });

  it("shows only the table above 30 correlation columns", () => {
    const names = Array.from({ length: 31 }, (_, i) => `c${i}`);
    const big = result({
      operation: "correlate",
      columns: ["column", ...names],
      rows: names.map((name) => [name, ...names.map(() => 0.5)]),
      row_count: names.length,
      result_limit: null,
    });
    render(<AnalysisResultView record={record(big)} />);
    expect(screen.queryByTestId("echarts")).not.toBeInTheDocument();
    expect(screen.getByText(/heatmap is shown for up to 30 columns/)).toBeInTheDocument();
    expect(table()).toBeInTheDocument();
  });
});

describe("truncation", () => {
  it("explains a row-limit truncation", () => {
    render(
      <AnalysisResultView
        record={record({ ...FILTER_RESULT, truncated: true, truncation_reason: "row_limit", result_limit: 2 })}
      />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Showing the first 2 rows — results are limited to 2 rows. Add filters to narrow it.",
    );
  });

  it("explains a byte-limit truncation", () => {
    render(
      <AnalysisResultView record={record({ ...FILTER_RESULT, truncated: true, truncation_reason: "byte_limit" })} />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Showing 2 rows — the result was trimmed to stay within the size limit.",
    );
  });

  it("shows no notice for a complete result", () => {
    render(<AnalysisResultView record={record(FILTER_RESULT)} />);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});

describe("record states", () => {
  afterEach(() => {
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows the error message of a failed record", () => {
    render(
      <AnalysisResultView
        record={record(null, {
          operation: "describe",
          status: "failed",
          completed_at: null,
          error_message: "The dataset's stored file could not be found.",
        })}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("The dataset's stored file could not be found.");
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.queryByText("Completed:")).not.toBeInTheDocument();
  });

  it("falls back to a generic message when a failed record has none", () => {
    render(<AnalysisResultView record={record(null, { status: "failed", completed_at: null })} />);
    expect(screen.getByRole("alert")).toHaveTextContent("The analysis failed.");
  });

  it("explains that a running record has no result yet", () => {
    render(<AnalysisResultView record={record(null, { status: "running", completed_at: null })} />);
    expect(screen.getByText("Running")).toBeInTheDocument();
    expect(screen.getByText(/has not finished/)).toBeInTheDocument();
    expect(screen.queryByText("Execution time:")).not.toBeInTheDocument();
  });

  it("handles a completed record without a stored result", () => {
    render(<AnalysisResultView record={record(null)} />);
    expect(screen.getByText("No result was stored for this analysis.")).toBeInTheDocument();
  });
});

describe("AnalysisStatusBadge", () => {
  it.each([
    ["completed", "Completed"],
    ["failed", "Failed"],
    ["running", "Running"],
    ["pending", "Pending"],
  ] as const)("labels %s as %s", (status, label) => {
    render(<AnalysisStatusBadge status={status} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });
});
