import { Plus, X } from "lucide-react";
import {
  AGGREGATION_FUNCTIONS,
  FUNCTION_LABELS,
  REQUEST_LIMITS,
  columnsForFunction,
  defaultAlias,
  isFunctionAllowed,
} from "@/lib/analysis";
import type { AggregationFunction } from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";
import { ColumnChecklist } from "./ColumnChecklist";
import { columnType, newAggregation, type AggregateDraft, type AggregationDraft } from "./drafts";
import { ADD_BUTTON_CLASS, FIELD_CLASS, HINT_CLASS, REMOVE_BUTTON_CLASS } from "./fieldStyles";

/** Backend identifier limit (MAX_IDENTIFIER_LENGTH). */
const MAX_ALIAS_LENGTH = 255;

interface AggregateFormProps {
  columns: readonly ColumnProfile[];
  draft: AggregateDraft;
  onChange: (draft: AggregateDraft) => void;
  disabled?: boolean;
}

export function AggregateForm({ columns, draft, onChange, disabled = false }: AggregateFormProps) {
  const { groupBy, aggregations } = draft;

  const update = (id: number, patch: Partial<AggregationDraft>) =>
    onChange({
      groupBy,
      aggregations: aggregations.map((row) => (row.id === id ? { ...row, ...patch } : row)),
    });

  const changeFunction = (row: AggregationDraft, fn: AggregationFunction) => {
    const type = columnType(columns, row.column);
    // SUM/AVG/MEDIAN/STDDEV only take numeric columns: drop a column that no longer fits.
    const keepColumn = type !== undefined && isFunctionAllowed(fn, type);
    update(row.id, { function: fn, column: keepColumn ? row.column : "" });
  };

  const atMax = aggregations.length >= REQUEST_LIMITS.aggregations;

  return (
    <div className="space-y-5">
      <ColumnChecklist
        legend="Group by"
        hint="Optional. Leave empty for one total row."
        options={columns.map((column) => column.name)}
        selected={groupBy}
        onChange={(selected) => onChange({ groupBy: selected ?? [], aggregations })}
        max={REQUEST_LIMITS.groupByColumns}
        disabled={disabled}
      />

      <fieldset className="space-y-3" disabled={disabled}>
        <legend className="text-sm font-medium">Aggregations</legend>
        <ol className="space-y-2">
          {aggregations.map((row, index) => {
            const label = `Aggregation ${index + 1}`;
            return (
              <li key={row.id} className="flex flex-wrap items-center gap-2">
                <select
                  aria-label={`${label} function`}
                  className={`${FIELD_CLASS} w-44`}
                  value={row.function}
                  onChange={(event) =>
                    changeFunction(row, event.target.value as AggregationFunction)
                  }
                >
                  {AGGREGATION_FUNCTIONS.map((fn) => (
                    <option key={fn} value={fn}>
                      {FUNCTION_LABELS[fn]}
                    </option>
                  ))}
                </select>

                <select
                  aria-label={`${label} column`}
                  className={`${FIELD_CLASS} min-w-40 flex-1`}
                  value={row.column}
                  onChange={(event) => update(row.id, { column: event.target.value })}
                >
                  <option value="">Choose a column…</option>
                  {columnsForFunction(row.function, columns).map((column) => (
                    <option key={column.name} value={column.name}>
                      {column.name}
                    </option>
                  ))}
                </select>

                <input
                  type="text"
                  aria-label={`${label} result name (optional)`}
                  maxLength={MAX_ALIAS_LENGTH}
                  placeholder={row.column ? defaultAlias(row.function, row.column) : "Result name"}
                  className={`${FIELD_CLASS} w-44`}
                  value={row.alias}
                  onChange={(event) => update(row.id, { alias: event.target.value })}
                />

                <button
                  type="button"
                  aria-label={`Remove ${label.toLowerCase()}`}
                  className={REMOVE_BUTTON_CLASS}
                  disabled={aggregations.length === 1}
                  onClick={() =>
                    onChange({ groupBy, aggregations: aggregations.filter((item) => item.id !== row.id) })
                  }
                >
                  <X className="h-4 w-4" aria-hidden="true" />
                </button>
              </li>
            );
          })}
        </ol>

        <button
          type="button"
          className={ADD_BUTTON_CLASS}
          disabled={atMax}
          onClick={() => onChange({ groupBy, aggregations: [...aggregations, newAggregation()] })}
        >
          <Plus className="h-4 w-4" aria-hidden="true" />
          Add aggregation
        </button>
        {atMax && (
          <p className={HINT_CLASS}>At most {REQUEST_LIMITS.aggregations} aggregations.</p>
        )}
      </fieldset>
    </div>
  );
}
