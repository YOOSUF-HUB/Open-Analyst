import { useState } from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi } from "vitest";
import { OperationSelector } from "@/components/analysis/OperationSelector";
import { AggregateForm } from "@/components/analysis/forms/AggregateForm";
import { CorrelateForm } from "@/components/analysis/forms/CorrelateForm";
import { DescribeForm } from "@/components/analysis/forms/DescribeForm";
import { FilterForm } from "@/components/analysis/forms/FilterForm";
import { SortForm } from "@/components/analysis/forms/SortForm";
import {
  buildRequest,
  initialDrafts,
  type AnalysisDrafts,
} from "@/components/analysis/forms/drafts";
import type { AnalysisOperation, AnalysisRequest } from "@/types/analysis";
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
  column("product", "categorical"),
  column("notes", "text"),
  column("active", "boolean"),
  column("order_date", "datetime"),
  column("revenue", "numeric"),
  column("units", "numeric"),
];

/**
 * The forms wired the way the workspace (M6.6) will use them: one draft per
 * operation, and Run enabled only when the built request has no issues.
 */
function Harness({
  columns = COLUMNS,
  initial = "filter",
  onRun,
  disabled = false,
}: {
  columns?: ColumnProfile[];
  initial?: AnalysisOperation;
  onRun: (request: AnalysisRequest) => void;
  disabled?: boolean;
}) {
  const [operation, setOperation] = useState<AnalysisOperation>(initial);
  const [drafts, setDrafts] = useState<AnalysisDrafts>(initialDrafts);
  const set = <K extends AnalysisOperation>(key: K) => (draft: AnalysisDrafts[K]) =>
    setDrafts((previous) => ({ ...previous, [key]: draft }));
  const { request, issues } = buildRequest(operation, drafts, columns);
  const props = { columns, disabled };

  return (
    <div>
      <OperationSelector value={operation} onChange={setOperation} disabled={disabled} />
      {operation === "filter" && <FilterForm {...props} draft={drafts.filter} onChange={set("filter")} />}
      {operation === "sort" && <SortForm {...props} draft={drafts.sort} onChange={set("sort")} />}
      {operation === "aggregate" && (
        <AggregateForm {...props} draft={drafts.aggregate} onChange={set("aggregate")} />
      )}
      {operation === "describe" && (
        <DescribeForm {...props} draft={drafts.describe} onChange={set("describe")} />
      )}
      {operation === "correlate" && (
        <CorrelateForm {...props} draft={drafts.correlate} onChange={set("correlate")} />
      )}
      <ul aria-label="Issues">
        {issues.map((issue) => (
          <li key={issue}>{issue}</li>
        ))}
      </ul>
      <button type="button" disabled={issues.length > 0} onClick={() => onRun(request)}>
        Run analysis
      </button>
    </div>
  );
}

function setup(props: Partial<Parameters<typeof Harness>[0]> = {}) {
  const onRun = vi.fn<(request: AnalysisRequest) => void>();
  const user = userEvent.setup();
  render(<Harness onRun={onRun} {...props} />);
  return { user, onRun };
}

const runButton = () => screen.getByRole("button", { name: "Run analysis" });
const optionTexts = (select: HTMLElement) =>
  within(select)
    .getAllByRole("option")
    .map((option) => option.textContent);

// ---------------------------------------------------------------------------

describe("OperationSelector", () => {
  it("shows the five operations and marks the selected one", () => {
    setup();
    const group = screen.getByRole("group", { name: "Analysis operation" });
    const buttons = within(group).getAllByRole("button");
    expect(buttons.map((button) => button.textContent)).toEqual([
      "Filter",
      "Sort",
      "Aggregate",
      "Describe",
      "Correlate",
    ]);
    expect(screen.getByRole("button", { name: "Filter" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Sort" })).toHaveAttribute("aria-pressed", "false");
  });

  it("renders each operation's form", async () => {
    const { user } = setup();
    expect(screen.getByRole("group", { name: "Conditions" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Sort" }));
    expect(screen.getByRole("group", { name: "Sort by" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Aggregate" }));
    expect(screen.getByRole("group", { name: "Aggregations" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Group by" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Describe" }));
    expect(screen.getByRole("radio", { name: "All numeric columns (2)" })).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Correlate" }));
    expect(screen.getByText(/Pearson correlation between each pair/)).toBeInTheDocument();
  });

  it("keeps each operation's input when switching away and back", async () => {
    const { user } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "region");
    await user.type(screen.getByLabelText("Condition 1 value"), "North");
    await user.click(screen.getByRole("button", { name: "Sort" }));
    await user.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByLabelText("Condition 1 column")).toHaveValue("region");
    expect(screen.getByLabelText("Condition 1 value")).toHaveValue("North");
  });

  it("disables every control while a request is running", () => {
    setup({ disabled: true });
    expect(screen.getByRole("button", { name: "Sort" })).toBeDisabled();
    expect(screen.getByLabelText("Condition 1 column")).toBeDisabled();
    expect(screen.getByRole("button", { name: /add condition/i })).toBeDisabled();
  });
});

describe("FilterForm", () => {
  it("offers only the operators the column's type allows", async () => {
    const { user } = setup();
    const operator = screen.getByLabelText("Condition 1 operator");
    expect(operator).toBeDisabled();

    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "revenue");
    expect(optionTexts(operator)).toEqual([
      "equals",
      "does not equal",
      "greater than",
      "greater than or equal to",
      "less than",
      "less than or equal to",
      "is empty",
      "is not empty",
    ]);

    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "notes");
    expect(optionTexts(operator)).toEqual(["equals", "does not equal", "contains", "is empty", "is not empty"]);

    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "active");
    expect(optionTexts(operator)).toEqual(["equals", "does not equal", "is empty", "is not empty"]);
  });

  it("resets an operator the new column does not allow, and clears its value", async () => {
    const { user } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "revenue");
    await user.selectOptions(screen.getByLabelText("Condition 1 operator"), "gt");
    await user.type(screen.getByLabelText("Condition 1 value"), "5");

    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "region");
    expect(screen.getByLabelText("Condition 1 operator")).toHaveValue("eq");
    expect(screen.getByLabelText("Condition 1 value")).toHaveValue("");
  });

  it("keeps a still-valid operator and value when switching between columns of the same type", async () => {
    const { user } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "revenue");
    await user.selectOptions(screen.getByLabelText("Condition 1 operator"), "lte");
    await user.type(screen.getByLabelText("Condition 1 value"), "7");
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "units");
    expect(screen.getByLabelText("Condition 1 operator")).toHaveValue("lte");
    expect(screen.getByLabelText("Condition 1 value")).toHaveValue(7);
  });

  it("uses an input that matches the column type", async () => {
    const { user } = setup();
    const columnSelect = screen.getByLabelText("Condition 1 column");
    expect(screen.queryByLabelText("Condition 1 value")).not.toBeInTheDocument();

    await user.selectOptions(columnSelect, "revenue");
    expect(screen.getByLabelText("Condition 1 value")).toHaveAttribute("type", "number");

    await user.selectOptions(columnSelect, "active");
    expect(screen.getByLabelText("Condition 1 value").tagName).toBe("SELECT");

    await user.selectOptions(columnSelect, "order_date");
    expect(screen.getByLabelText("Condition 1 value")).toHaveAttribute("type", "date");
    expect(screen.getByLabelText("Condition 1 time (optional)")).toHaveAttribute("type", "time");

    await user.selectOptions(columnSelect, "notes");
    const text = screen.getByLabelText("Condition 1 value");
    expect(text).toHaveAttribute("type", "text");
    expect(text).toHaveAttribute("maxlength", "1000");
  });

  it("hides the value input for 'is empty' and sends no value", async () => {
    const { user, onRun } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "revenue");
    await user.type(screen.getByLabelText("Condition 1 value"), "3");
    await user.selectOptions(screen.getByLabelText("Condition 1 operator"), "is_null");
    expect(screen.queryByLabelText("Condition 1 value")).not.toBeInTheDocument();

    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({
      operation: "filter",
      conditions: [{ column: "revenue", operator: "is_null" }],
    });
  });

  it("sends a number for numeric columns and a boolean for boolean columns", async () => {
    const { user, onRun } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "revenue");
    await user.selectOptions(screen.getByLabelText("Condition 1 operator"), "gte");
    await user.type(screen.getByLabelText("Condition 1 value"), "1500.5");

    await user.click(screen.getByRole("button", { name: "Add condition" }));
    await user.selectOptions(screen.getByLabelText("Condition 2 column"), "active");
    await user.selectOptions(screen.getByLabelText("Condition 2 value"), "true");

    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({
      operation: "filter",
      conditions: [
        { column: "revenue", operator: "gte", value: 1500.5 },
        { column: "active", operator: "eq", value: true },
      ],
    });
  });

  it("sends a datetime value without a time-zone offset", async () => {
    const { user, onRun } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "order_date");
    await user.selectOptions(screen.getByLabelText("Condition 1 operator"), "gt");
    await user.type(screen.getByLabelText("Condition 1 value"), "2024-01-31");
    await user.type(screen.getByLabelText("Condition 1 time (optional)"), "09:30");
    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({
      operation: "filter",
      conditions: [{ column: "order_date", operator: "gt", value: "2024-01-31T09:30" }],
    });
  });

  it("keeps Run disabled until every condition is complete", async () => {
    const { user } = setup();
    expect(runButton()).toBeDisabled();
    expect(screen.getByText("Condition 1: choose a column.")).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "region");
    expect(runButton()).toBeDisabled();
    expect(screen.getByText("Condition 1: enter a value.")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Condition 1 value"), "North");
    expect(runButton()).toBeEnabled();
  });

  it("adds up to 20 conditions and removes them, but never the last one", async () => {
    const { user } = setup();
    const add = screen.getByRole("button", { name: "Add condition" });
    expect(screen.getByRole("button", { name: "Remove condition 1" })).toBeDisabled();

    for (let i = 1; i < 20; i += 1) await user.click(add);
    expect(screen.getAllByLabelText(/^Condition \d+ column$/)).toHaveLength(20);
    expect(add).toBeDisabled();
    expect(screen.getByText("At most 20 conditions.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Remove condition 20" }));
    expect(screen.getAllByLabelText(/^Condition \d+ column$/)).toHaveLength(19);
    expect(add).toBeEnabled();
  });

  it("removes the right row", async () => {
    const { user } = setup();
    await user.selectOptions(screen.getByLabelText("Condition 1 column"), "region");
    await user.click(screen.getByRole("button", { name: "Add condition" }));
    await user.selectOptions(screen.getByLabelText("Condition 2 column"), "notes");
    await user.click(screen.getByRole("button", { name: "Remove condition 1" }));
    expect(screen.getByLabelText("Condition 1 column")).toHaveValue("notes");
    expect(screen.queryByLabelText("Condition 2 column")).not.toBeInTheDocument();
  });
});

describe("SortForm", () => {
  it("builds columns in order with their directions", async () => {
    const { user, onRun } = setup({ initial: "sort" });
    expect(runButton()).toBeDisabled();
    await user.selectOptions(screen.getByLabelText("Sort column 1"), "revenue");
    await user.selectOptions(screen.getByLabelText("Sort column 1 direction"), "desc");
    await user.click(screen.getByRole("button", { name: "Add sort column" }));
    await user.selectOptions(screen.getByLabelText("Sort column 2"), "region");

    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({
      operation: "sort",
      columns: [
        { column: "revenue", direction: "desc" },
        { column: "region", direction: "asc" },
      ],
    });
  });

  it("adds up to 10 sort columns and removes them", async () => {
    const { user } = setup({ initial: "sort" });
    const add = screen.getByRole("button", { name: "Add sort column" });
    for (let i = 1; i < 10; i += 1) await user.click(add);
    expect(add).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Remove sort column 3" }));
    expect(screen.getAllByLabelText(/^Sort column \d+$/)).toHaveLength(9);
  });
});

describe("AggregateForm", () => {
  it("offers only numeric columns for numeric-only functions", async () => {
    const { user } = setup({ initial: "aggregate" });
    const columnSelect = screen.getByLabelText("Aggregation 1 column");
    expect(optionTexts(columnSelect)).toHaveLength(COLUMNS.length + 1);

    await user.selectOptions(screen.getByLabelText("Aggregation 1 function"), "SUM");
    expect(optionTexts(columnSelect)).toEqual(["Choose a column…", "revenue", "units"]);
  });

  it("clears a column the new function cannot use, and keeps one it can", async () => {
    const { user } = setup({ initial: "aggregate" });
    const fn = screen.getByLabelText("Aggregation 1 function");
    const columnSelect = screen.getByLabelText("Aggregation 1 column");

    await user.selectOptions(columnSelect, "region");
    await user.selectOptions(fn, "AVG");
    expect(columnSelect).toHaveValue("");

    await user.selectOptions(columnSelect, "units");
    await user.selectOptions(fn, "MAX");
    expect(columnSelect).toHaveValue("units");
  });

  it("shows the backend's default name and omits a blank one", async () => {
    const { user, onRun } = setup({ initial: "aggregate" });
    await user.click(screen.getByRole("checkbox", { name: "region" }));
    await user.selectOptions(screen.getByLabelText("Aggregation 1 function"), "SUM");
    await user.selectOptions(screen.getByLabelText("Aggregation 1 column"), "revenue");
    expect(screen.getByLabelText("Aggregation 1 result name (optional)")).toHaveAttribute(
      "placeholder",
      "sum_revenue",
    );

    await user.click(screen.getByRole("button", { name: "Add aggregation" }));
    await user.selectOptions(screen.getByLabelText("Aggregation 2 column"), "region");
    await user.type(screen.getByLabelText("Aggregation 2 result name (optional)"), "orders");

    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({
      operation: "aggregate",
      group_by: ["region"],
      aggregations: [
        { function: "SUM", column: "revenue" },
        { function: "COUNT", column: "region", alias: "orders" },
      ],
    });
  });

  it("caps group-by at 5 columns and keeps the profile order", async () => {
    const { user, onRun } = setup({ initial: "aggregate" });
    for (const name of ["units", "region", "notes", "active", "product"]) {
      await user.click(screen.getByRole("checkbox", { name }));
    }
    expect(screen.getByText("5 of at most 5 selected")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "order_date" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "units" })).toBeEnabled();

    await user.selectOptions(screen.getByLabelText("Aggregation 1 column"), "revenue");
    await user.click(runButton());
    expect(onRun.mock.calls[0][0]).toMatchObject({
      group_by: ["region", "product", "notes", "active", "units"],
    });
  });

  it("blocks two aggregations with the same result name", async () => {
    const { user } = setup({ initial: "aggregate" });
    await user.selectOptions(screen.getByLabelText("Aggregation 1 column"), "region");
    await user.click(screen.getByRole("button", { name: "Add aggregation" }));
    await user.selectOptions(screen.getByLabelText("Aggregation 2 column"), "region");
    expect(screen.getByText("Aggregation 2: the name 'count_region' is already used.")).toBeInTheDocument();
    expect(runButton()).toBeDisabled();

    await user.type(screen.getByLabelText("Aggregation 2 result name (optional)"), "regions");
    expect(runButton()).toBeEnabled();
  });
});

describe("DescribeForm", () => {
  it("sends columns: null for all numeric columns", async () => {
    const { user, onRun } = setup({ initial: "describe" });
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({ operation: "describe", columns: null });
  });

  it("sends the picked numeric columns", async () => {
    const { user, onRun } = setup({ initial: "describe" });
    await user.click(screen.getByRole("radio", { name: "Choose columns" }));
    expect(screen.getAllByRole("checkbox").map((box) => box.closest("label")?.textContent)).toEqual([
      "revenue",
      "units",
    ]);
    expect(runButton()).toBeDisabled();

    await user.click(screen.getByRole("checkbox", { name: "units" }));
    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({ operation: "describe", columns: ["units"] });
  });

  it("explains and blocks Run when there are no numeric columns", () => {
    setup({ initial: "describe", columns: [column("region", "categorical")] });
    expect(screen.getAllByText("This dataset has no numeric columns to describe.")).not.toHaveLength(0);
    expect(screen.queryByRole("radio")).not.toBeInTheDocument();
    expect(runButton()).toBeDisabled();
  });
});

describe("CorrelateForm", () => {
  it("needs at least two picked columns", async () => {
    const { user, onRun } = setup({ initial: "correlate" });
    await user.click(screen.getByRole("radio", { name: "Choose columns" }));
    await user.click(screen.getByRole("checkbox", { name: "revenue" }));
    expect(runButton()).toBeDisabled();
    expect(
      screen.getByText("Choose at least two columns, or use all numeric columns."),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "units" }));
    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({ operation: "correlate", columns: ["revenue", "units"] });
  });

  it("sends columns: null for all numeric columns, without a method", async () => {
    const { user, onRun } = setup({ initial: "correlate" });
    await user.click(runButton());
    expect(onRun).toHaveBeenCalledWith({ operation: "correlate", columns: null });
  });

  it("explains and blocks Run with fewer than two numeric columns", () => {
    setup({
      initial: "correlate",
      columns: [column("region", "categorical"), column("revenue", "numeric")],
    });
    expect(screen.getAllByText("Correlation needs at least two numeric columns.")).not.toHaveLength(0);
    expect(runButton()).toBeDisabled();
  });
});
