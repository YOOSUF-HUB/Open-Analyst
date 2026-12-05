import { ANALYSIS_OPERATIONS, type AnalysisOperation } from "@/types/analysis";
import { OPERATION_LABELS } from "@/lib/analysis";
import { cn } from "@/lib/utils";

const DESCRIPTIONS: Readonly<Record<AnalysisOperation, string>> = {
  filter: "Keep rows that match conditions",
  sort: "Order rows by columns",
  aggregate: "Summarise values by group",
  describe: "Summary statistics for numeric columns",
  correlate: "Pearson correlation between numeric columns",
};

interface OperationSelectorProps {
  value: AnalysisOperation;
  onChange: (operation: AnalysisOperation) => void;
  disabled?: boolean;
}

export function OperationSelector({ value, onChange, disabled = false }: OperationSelectorProps) {
  return (
    <div role="group" aria-label="Analysis operation" className="grid grid-cols-2 gap-2 sm:grid-cols-5">
      {ANALYSIS_OPERATIONS.map((operation) => {
        const selected = operation === value;
        return (
          <button
            key={operation}
            type="button"
            aria-pressed={selected}
            title={DESCRIPTIONS[operation]}
            disabled={disabled}
            onClick={() => onChange(operation)}
            className={cn(
              "rounded-md border px-3 py-2 text-sm transition-colors disabled:pointer-events-none disabled:opacity-60",
              selected
                ? "border-primary bg-primary/10 font-medium"
                : "border-border hover:border-primary/50 hover:bg-muted/30",
            )}
          >
            {OPERATION_LABELS[operation]}
          </button>
        );
      })}
    </div>
  );
}
