import { numericColumns } from "@/lib/analysis";
import type { ColumnProfile } from "@/types/dataset";
import { ColumnChecklist } from "./ColumnChecklist";
import type { ColumnsDraft } from "./drafts";
import { HINT_CLASS } from "./fieldStyles";

interface DescribeFormProps {
  columns: readonly ColumnProfile[];
  draft: ColumnsDraft;
  onChange: (draft: ColumnsDraft) => void;
  disabled?: boolean;
}

export function DescribeForm({ columns, draft, onChange, disabled = false }: DescribeFormProps) {
  const options = numericColumns(columns);
  if (options.length === 0) {
    return <p className={HINT_CLASS}>This dataset has no numeric columns to describe.</p>;
  }
  return (
    <ColumnChecklist
      legend="Columns"
      hint="Count, mean, median, standard deviation, min, max and quartiles for each column."
      options={options}
      selected={draft.columns}
      onChange={(selected) => onChange({ columns: selected })}
      allLabel={`All numeric columns (${options.length})`}
      disabled={disabled}
    />
  );
}
