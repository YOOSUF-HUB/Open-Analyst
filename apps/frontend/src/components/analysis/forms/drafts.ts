/**
 * Form drafts for the analysis builder (Phase 2, M6.3).
 *
 * A draft is what the form inputs hold (strings, row ids); `buildRequest`
 * turns it into the typed request the backend expects plus a list of
 * issues.  Drafts are plain data so the parent can keep one per operation
 * and switching operations does not lose input.
 *
 * Issues cover completeness and the backend rules that a form can know
 * about (value types, duplicate output names); everything else is left to
 * the backend, which remains the authority.
 */

import {
  FUNCTION_LABELS,
  defaultAlias,
  getRequestIssues,
  isFunctionAllowed,
  numericColumns,
  operatorNeedsValue,
  parseFilterValue,
  type LogicalType,
} from "@/lib/analysis";
import type {
  AggregateRequest,
  AggregationFunction,
  AggregationSpec,
  AnalysisOperation,
  AnalysisRequest,
  CorrelateRequest,
  DescribeRequest,
  FilterCondition,
  FilterOperator,
  FilterRequest,
  SortDirection,
  SortRequest,
} from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";

// ---------------------------------------------------------------------------
// Draft shapes
// ---------------------------------------------------------------------------

let rowSequence = 0;

/** Stable React key for a repeatable form row. */
export function newRowId(): number {
  rowSequence += 1;
  return rowSequence;
}

export interface FilterConditionDraft {
  id: number;
  column: string;
  operator: FilterOperator;
  /** Raw input: a number/text string, "true"/"false", or a date (YYYY-MM-DD). */
  value: string;
  /** Optional time for datetime columns (HH:MM or HH:MM:SS). */
  time: string;
}

export interface FilterDraft {
  conditions: FilterConditionDraft[];
}

export interface SortColumnDraft {
  id: number;
  column: string;
  direction: SortDirection;
}

export interface SortDraft {
  columns: SortColumnDraft[];
}

export interface AggregationDraft {
  id: number;
  function: AggregationFunction;
  column: string;
  /** Blank = use the backend's default name. */
  alias: string;
}

export interface AggregateDraft {
  groupBy: string[];
  aggregations: AggregationDraft[];
}

/** Describe / correlate: `null` = all numeric columns. */
export interface ColumnsDraft {
  columns: string[] | null;
}

export interface AnalysisDrafts {
  filter: FilterDraft;
  sort: SortDraft;
  aggregate: AggregateDraft;
  describe: ColumnsDraft;
  correlate: ColumnsDraft;
}

export function newFilterCondition(): FilterConditionDraft {
  return { id: newRowId(), column: "", operator: "eq", value: "", time: "" };
}

export function newSortColumn(): SortColumnDraft {
  return { id: newRowId(), column: "", direction: "asc" };
}

export function newAggregation(): AggregationDraft {
  return { id: newRowId(), function: "COUNT", column: "", alias: "" };
}

export function initialDrafts(): AnalysisDrafts {
  return {
    filter: { conditions: [newFilterCondition()] },
    sort: { columns: [newSortColumn()] },
    aggregate: { groupBy: [], aggregations: [newAggregation()] },
    describe: { columns: null },
    correlate: { columns: null },
  };
}

// ---------------------------------------------------------------------------
// Draft → request
// ---------------------------------------------------------------------------

export interface BuiltRequest<R extends AnalysisRequest = AnalysisRequest> {
  request: R;
  /** Empty when the request can be submitted. */
  issues: string[];
}

export function columnType(
  columns: readonly ColumnProfile[],
  name: string,
): LogicalType | undefined {
  return columns.find((column) => column.name === name)?.logical_type;
}

function unique(messages: string[]): string[] {
  return [...new Set(messages)];
}

function lowerFirst(text: string): string {
  return text.charAt(0).toLowerCase() + text.slice(1);
}

/** The filter input text for a condition (date and optional time joined). */
function rawFilterValue(condition: FilterConditionDraft, type: LogicalType): string {
  if (type !== "datetime" || condition.value === "" || condition.time === "") {
    return condition.value;
  }
  return `${condition.value}T${condition.time}`;
}

export function buildFilterRequest(
  draft: FilterDraft,
  columns: readonly ColumnProfile[],
): BuiltRequest<FilterRequest> {
  const valueIssues: string[] = [];
  const conditions = draft.conditions.map((condition, index): FilterCondition => {
    const type = columnType(columns, condition.column);
    if (!type) return { column: "", operator: condition.operator };
    if (!operatorNeedsValue(condition.operator)) {
      // The backend rejects a value for is_null / is_not_null.
      return { column: condition.column, operator: condition.operator };
    }
    const raw = rawFilterValue(condition, type);
    const parsed = parseFilterValue(raw, type);
    if (!parsed.ok) {
      valueIssues.push(`Condition ${index + 1}: ${lowerFirst(parsed.message)}`);
      return { column: condition.column, operator: condition.operator, value: raw };
    }
    return { column: condition.column, operator: condition.operator, value: parsed.value };
  });
  const request: FilterRequest = { operation: "filter", conditions };
  return { request, issues: unique([...getRequestIssues(request), ...valueIssues]) };
}

export function buildSortRequest(draft: SortDraft): BuiltRequest<SortRequest> {
  const request: SortRequest = {
    operation: "sort",
    columns: draft.columns.map(({ column, direction }) => ({ column, direction })),
  };
  return { request, issues: getRequestIssues(request) };
}

export function buildAggregateRequest(
  draft: AggregateDraft,
  columns: readonly ColumnProfile[],
): BuiltRequest<AggregateRequest> {
  const extraIssues: string[] = [];
  const seenNames = new Set<string>();
  const aggregations = draft.aggregations.map((row, index): AggregationSpec => {
    const alias = row.alias.trim();
    const spec: AggregationSpec = { function: row.function, column: row.column };
    if (alias !== "") spec.alias = alias;

    const type = columnType(columns, row.column);
    if (!row.column || !type) return spec;
    if (!isFunctionAllowed(row.function, type)) {
      extraIssues.push(
        `Aggregation ${index + 1}: ${FUNCTION_LABELS[row.function]} needs a numeric column.`,
      );
    }
    // The backend rejects two aggregations with the same output name.
    const name = alias !== "" ? alias : defaultAlias(row.function, row.column);
    if (seenNames.has(name)) {
      extraIssues.push(`Aggregation ${index + 1}: the name '${name}' is already used.`);
    }
    seenNames.add(name);
    return spec;
  });
  const request: AggregateRequest = {
    operation: "aggregate",
    group_by: [...draft.groupBy],
    aggregations,
  };
  return { request, issues: unique([...getRequestIssues(request), ...extraIssues]) };
}

export function buildDescribeRequest(
  draft: ColumnsDraft,
  columns: readonly ColumnProfile[],
): BuiltRequest<DescribeRequest> {
  const request: DescribeRequest = {
    operation: "describe",
    columns: draft.columns === null ? null : [...draft.columns],
  };
  if (numericColumns(columns).length === 0) {
    return { request, issues: ["This dataset has no numeric columns to describe."] };
  }
  return { request, issues: getRequestIssues(request) };
}

export function buildCorrelateRequest(
  draft: ColumnsDraft,
  columns: readonly ColumnProfile[],
): BuiltRequest<CorrelateRequest> {
  const request: CorrelateRequest = {
    operation: "correlate",
    columns: draft.columns === null ? null : [...draft.columns],
  };
  if (numericColumns(columns).length < 2) {
    return { request, issues: ["Correlation needs at least two numeric columns."] };
  }
  return { request, issues: getRequestIssues(request) };
}

/** The request (and its issues) for the selected operation's draft. */
export function buildRequest(
  operation: AnalysisOperation,
  drafts: AnalysisDrafts,
  columns: readonly ColumnProfile[],
): BuiltRequest {
  switch (operation) {
    case "filter":
      return buildFilterRequest(drafts.filter, columns);
    case "sort":
      return buildSortRequest(drafts.sort);
    case "aggregate":
      return buildAggregateRequest(drafts.aggregate, columns);
    case "describe":
      return buildDescribeRequest(drafts.describe, columns);
    case "correlate":
      return buildCorrelateRequest(drafts.correlate, columns);
  }
}
