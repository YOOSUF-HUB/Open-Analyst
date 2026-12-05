import { Plus, X } from "lucide-react";
import { REQUEST_LIMITS } from "@/lib/analysis";
import type { SortDirection } from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";
import { newSortColumn, type SortColumnDraft, type SortDraft } from "./drafts";
import { ADD_BUTTON_CLASS, FIELD_CLASS, HINT_CLASS, REMOVE_BUTTON_CLASS } from "./fieldStyles";

interface SortFormProps {
  columns: readonly ColumnProfile[];
  draft: SortDraft;
  onChange: (draft: SortDraft) => void;
  disabled?: boolean;
}

export function SortForm({ columns, draft, onChange, disabled = false }: SortFormProps) {
  const rows = draft.columns;

  const update = (id: number, patch: Partial<SortColumnDraft>) =>
    onChange({ columns: rows.map((row) => (row.id === id ? { ...row, ...patch } : row)) });

  const atMax = rows.length >= REQUEST_LIMITS.sortColumns;

  return (
    <fieldset className="space-y-3" disabled={disabled}>
      <legend className="text-sm font-medium">Sort by</legend>
      <p className={HINT_CLASS}>Later columns break ties in earlier ones.</p>

      <ol className="space-y-2">
        {rows.map((row, index) => {
          const label = `Sort column ${index + 1}`;
          return (
            <li key={row.id} className="flex flex-wrap items-center gap-2">
              <select
                aria-label={label}
                className={`${FIELD_CLASS} min-w-40 flex-1`}
                value={row.column}
                onChange={(event) => update(row.id, { column: event.target.value })}
              >
                <option value="">Choose a column…</option>
                {columns.map((column) => (
                  <option key={column.name} value={column.name}>
                    {column.name}
                  </option>
                ))}
              </select>

              <select
                aria-label={`${label} direction`}
                className={`${FIELD_CLASS} w-36`}
                value={row.direction}
                onChange={(event) =>
                  update(row.id, { direction: event.target.value as SortDirection })
                }
              >
                <option value="asc">Ascending</option>
                <option value="desc">Descending</option>
              </select>

              <button
                type="button"
                aria-label={`Remove ${label.toLowerCase()}`}
                className={REMOVE_BUTTON_CLASS}
                disabled={rows.length === 1}
                onClick={() => onChange({ columns: rows.filter((item) => item.id !== row.id) })}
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
        onClick={() => onChange({ columns: [...rows, newSortColumn()] })}
      >
        <Plus className="h-4 w-4" aria-hidden="true" />
        Add sort column
      </button>
      {atMax && <p className={HINT_CLASS}>At most {REQUEST_LIMITS.sortColumns} sort columns.</p>}
    </fieldset>
  );
}
