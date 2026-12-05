import { Plus, X } from "lucide-react";
import {
  OPERATOR_LABELS,
  REQUEST_LIMITS,
  operatorNeedsValue,
  operatorsForType,
  type LogicalType,
} from "@/lib/analysis";
import type { FilterOperator } from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";
import {
  columnType,
  newFilterCondition,
  type FilterConditionDraft,
  type FilterDraft,
} from "./drafts";
import { ADD_BUTTON_CLASS, FIELD_CLASS, HINT_CLASS, REMOVE_BUTTON_CLASS } from "./fieldStyles";

interface FilterFormProps {
  columns: readonly ColumnProfile[];
  draft: FilterDraft;
  onChange: (draft: FilterDraft) => void;
  disabled?: boolean;
}

export function FilterForm({ columns, draft, onChange, disabled = false }: FilterFormProps) {
  const { conditions } = draft;

  const update = (id: number, patch: Partial<FilterConditionDraft>) =>
    onChange({
      conditions: conditions.map((condition) =>
        condition.id === id ? { ...condition, ...patch } : condition,
      ),
    });

  const changeColumn = (condition: FilterConditionDraft, column: string) => {
    const previousType = columnType(columns, condition.column);
    const type = columnType(columns, column);
    const allowed = type ? operatorsForType(type) : [];
    const operator = allowed.includes(condition.operator) ? condition.operator : (allowed[0] ?? "eq");
    // A value typed for another column type would not parse; start again.
    const keepValue = previousType === type;
    update(condition.id, {
      column,
      operator,
      value: keepValue ? condition.value : "",
      time: keepValue ? condition.time : "",
    });
  };

  const atMax = conditions.length >= REQUEST_LIMITS.filterConditions;

  return (
    <fieldset className="space-y-3" disabled={disabled}>
      <legend className="text-sm font-medium">Conditions</legend>
      <p className={HINT_CLASS}>Rows must match all conditions.</p>

      <ol className="space-y-2">
        {conditions.map((condition, index) => {
          const label = `Condition ${index + 1}`;
          const type = columnType(columns, condition.column);
          return (
            <li key={condition.id} className="flex flex-wrap items-center gap-2">
              <select
                aria-label={`${label} column`}
                className={`${FIELD_CLASS} min-w-40 flex-1`}
                value={condition.column}
                onChange={(event) => changeColumn(condition, event.target.value)}
              >
                <option value="">Choose a column…</option>
                {columns.map((column) => (
                  <option key={column.name} value={column.name}>
                    {column.name} ({column.logical_type})
                  </option>
                ))}
              </select>

              <select
                aria-label={`${label} operator`}
                className={`${FIELD_CLASS} w-48`}
                value={condition.operator}
                disabled={!type}
                onChange={(event) =>
                  update(condition.id, { operator: event.target.value as FilterOperator })
                }
              >
                {(type ? operatorsForType(type) : [condition.operator]).map((operator) => (
                  <option key={operator} value={operator}>
                    {OPERATOR_LABELS[operator]}
                  </option>
                ))}
              </select>

              {type && operatorNeedsValue(condition.operator) && (
                <ValueInput
                  label={label}
                  type={type}
                  condition={condition}
                  onChange={(patch) => update(condition.id, patch)}
                />
              )}

              <button
                type="button"
                aria-label={`Remove ${label.toLowerCase()}`}
                className={REMOVE_BUTTON_CLASS}
                disabled={conditions.length === 1}
                onClick={() =>
                  onChange({ conditions: conditions.filter((item) => item.id !== condition.id) })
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
        onClick={() => onChange({ conditions: [...conditions, newFilterCondition()] })}
      >
        <Plus className="h-4 w-4" aria-hidden="true" />
        Add condition
      </button>
      {atMax && (
        <p className={HINT_CLASS}>At most {REQUEST_LIMITS.filterConditions} conditions.</p>
      )}
    </fieldset>
  );
}

interface ValueInputProps {
  label: string;
  type: LogicalType;
  condition: FilterConditionDraft;
  onChange: (patch: Partial<FilterConditionDraft>) => void;
}

/** The value control for a column's logical type. */
function ValueInput({ label, type, condition, onChange }: ValueInputProps) {
  const valueLabel = `${label} value`;
  switch (type) {
    case "numeric":
      return (
        <input
          type="number"
          step="any"
          inputMode="decimal"
          aria-label={valueLabel}
          placeholder="Number"
          className={`${FIELD_CLASS} w-40`}
          value={condition.value}
          onChange={(event) => onChange({ value: event.target.value })}
        />
      );
    case "boolean":
      return (
        <select
          aria-label={valueLabel}
          className={`${FIELD_CLASS} w-32`}
          value={condition.value}
          onChange={(event) => onChange({ value: event.target.value })}
        >
          <option value="">Choose…</option>
          <option value="true">true</option>
          <option value="false">false</option>
        </select>
      );
    case "datetime":
      // Local date and time without an offset — the backend rejects offsets.
      return (
        <>
          <input
            type="date"
            aria-label={valueLabel}
            className={`${FIELD_CLASS} w-40`}
            value={condition.value}
            onChange={(event) => onChange({ value: event.target.value })}
          />
          <input
            type="time"
            aria-label={`${label} time (optional)`}
            className={`${FIELD_CLASS} w-32`}
            value={condition.time}
            onChange={(event) => onChange({ time: event.target.value })}
          />
        </>
      );
    case "categorical":
    case "text":
      return (
        <input
          type="text"
          aria-label={valueLabel}
          placeholder="Value"
          maxLength={REQUEST_LIMITS.filterStringLength}
          className={`${FIELD_CLASS} min-w-40 flex-1`}
          value={condition.value}
          onChange={(event) => onChange({ value: event.target.value })}
        />
      );
  }
}
