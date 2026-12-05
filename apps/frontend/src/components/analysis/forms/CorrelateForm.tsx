import { numericColumns } from "@/lib/analysis";
import type { ColumnProfile } from "@/types/dataset";
import { ColumnChecklist } from "./ColumnChecklist";
import type { ColumnsDraft } from "./drafts";
import { HINT_CLASS } from "./fieldStyles";

interface CorrelateFormProps {
  columns: readonly ColumnProfile[];
  draft: ColumnsDraft;
  onChange: (draft: ColumnsDraft) => void;
  disabled?: boolean;
}

export function CorrelateForm({ columns, draft, onChange, disabled = false }: CorrelateFormProps) {
  const options = numericColumns(columns);
  if (options.length < 2) {
    return <p className={HINT_CLASS}>Correlation needs at least two numeric columns.</p>;
  }
  return (
    <ColumnChecklist
      legend="Columns"
      hint="Pearson correlation between each pair of columns. Choose at least two."
      options={options}
      selected={draft.columns}
      onChange={(selected) => onChange({ columns: selected })}
      allLabel={`All numeric columns (${options.length})`}
      disabled={disabled}
    />
  );
}
