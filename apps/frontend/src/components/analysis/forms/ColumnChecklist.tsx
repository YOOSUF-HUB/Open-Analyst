import { useId } from "react";
import { HINT_CLASS } from "./fieldStyles";

interface ColumnChecklistProps {
  legend: string;
  /** Column names that can be picked, in display order. */
  options: readonly string[];
  /** Picked columns; `null` means the "all" choice (only with `allLabel`). */
  selected: readonly string[] | null;
  onChange: (selected: string[] | null) => void;
  /** Adds an "all" / "choose" pair of radios; "all" sets `selected` to null. */
  allLabel?: string;
  /** Most columns that may be picked; further boxes are disabled. */
  max?: number;
  hint?: string;
  disabled?: boolean;
}

/** Shared column picker for describe, correlate and aggregate group-by. */
export function ColumnChecklist({
  legend,
  options,
  selected,
  onChange,
  allLabel,
  max,
  hint,
  disabled = false,
}: ColumnChecklistProps) {
  const groupName = useId();
  const allChosen = allLabel !== undefined && selected === null;
  const picked = selected ?? [];
  const atMax = max !== undefined && picked.length >= max;

  const toggle = (name: string, checked: boolean) => {
    const next = new Set(picked);
    if (checked) next.add(name);
    else next.delete(name);
    // Keep the profile's column order, whatever order boxes were clicked in.
    onChange(options.filter((option) => next.has(option)));
  };

  return (
    <fieldset className="space-y-2" disabled={disabled}>
      <legend className="text-sm font-medium">{legend}</legend>
      {hint && <p className={HINT_CLASS}>{hint}</p>}

      {allLabel !== undefined && (
        <div className="flex flex-wrap gap-4 text-sm">
          <label className="inline-flex items-center gap-2">
            <input
              type="radio"
              name={groupName}
              checked={allChosen}
              onChange={() => onChange(null)}
            />
            {allLabel}
          </label>
          <label className="inline-flex items-center gap-2">
            <input
              type="radio"
              name={groupName}
              checked={!allChosen}
              onChange={() => onChange([])}
            />
            Choose columns
          </label>
        </div>
      )}

      {!allChosen &&
        (options.length === 0 ? (
          <p className={HINT_CLASS}>No columns available.</p>
        ) : (
          <div className="grid max-h-48 grid-cols-1 gap-1 overflow-y-auto rounded-md border p-2 sm:grid-cols-2">
            {options.map((name) => {
              const checked = picked.includes(name);
              return (
                <label key={name} className="inline-flex min-w-0 items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={!checked && atMax}
                    onChange={(event) => toggle(name, event.target.checked)}
                  />
                  <span className="truncate" title={name}>
                    {name}
                  </span>
                </label>
              );
            })}
          </div>
        ))}

      {!allChosen && max !== undefined && (
        <p className={HINT_CLASS} aria-live="polite">
          {picked.length} of at most {max} selected
        </p>
      )}
    </fieldset>
  );
}
