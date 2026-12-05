import { AlertCircle, Clock } from "lucide-react";
import {
  MAX_HEATMAP_COLUMNS,
  OPERATION_LABELS,
  aggregateChartSpec,
  formatDuration,
  formatTimestamp,
  groupByFromParameters,
  isHeatmapRenderable,
} from "@/lib/analysis";
import type { AnalysisRecordResponse, AnalysisResult } from "@/types/analysis";
import { AggregateBarChart } from "./AggregateBarChart";
import { AnalysisStatusBadge } from "./AnalysisStatusBadge";
import { CorrelationHeatmap } from "./CorrelationHeatmap";
import { ResultTable } from "./ResultTable";
import { TruncationNotice } from "./TruncationNotice";

interface AnalysisResultViewProps {
  record: AnalysisRecordResponse;
}

/** One analysis record: status, timing, failure message or result. */
export function AnalysisResultView({ record }: AnalysisResultViewProps) {
  const { result } = record;
  return (
    <section aria-label="Analysis result" className="space-y-4">
      <header className="space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-base font-semibold">{OPERATION_LABELS[record.operation]}</h3>
          <AnalysisStatusBadge status={record.status} />
        </div>
        <dl className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted-foreground">
          <Meta label="Started" value={formatTimestamp(record.created_at)} />
          {record.completed_at !== null && (
            <Meta label="Completed" value={formatTimestamp(record.completed_at)} />
          )}
          {result !== null && (
            <>
              <Meta label="Execution time" value={formatDuration(result.execution_ms)} />
              <Meta label="Rows" value={result.row_count.toLocaleString()} />
            </>
          )}
        </dl>
      </header>

      <RecordBody record={record} />
    </section>
  );
}

function Meta({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-1">
      <dt>{label}:</dt>
      <dd className="text-foreground">{value}</dd>
    </div>
  );
}

function RecordBody({ record }: AnalysisResultViewProps) {
  if (record.status === "failed") {
    return (
      <div
        role="alert"
        className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive"
      >
        <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
        <p>{record.error_message ?? "The analysis failed."}</p>
      </div>
    );
  }
  if (record.status !== "completed") {
    // No polling (decision D2): the record is still running elsewhere or was interrupted.
    return (
      <div className="flex items-start gap-2 rounded-md border px-3 py-2 text-sm text-muted-foreground">
        <Clock className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
        <p>
          This analysis has not finished, so its result is not available yet. Refresh the history
          to check again.
        </p>
      </div>
    );
  }
  if (record.result === null) {
    return <p className="text-sm text-muted-foreground">No result was stored for this analysis.</p>;
  }
  return (
    <div className="space-y-4">
      <TruncationNotice result={record.result} />
      <ResultChart result={record.result} parameters={record.parameters} />
      <ResultTable result={record.result} />
    </div>
  );
}

function ResultChart({
  result,
  parameters,
}: {
  result: AnalysisResult;
  parameters: Record<string, unknown>;
}) {
  if (result.operation === "aggregate") {
    const spec = aggregateChartSpec(result, groupByFromParameters(parameters));
    return spec ? <AggregateBarChart result={result} spec={spec} /> : null;
  }
  if (result.operation === "correlate") {
    if (isHeatmapRenderable(result)) return <CorrelationHeatmap result={result} />;
    if (result.columns.length - 1 > MAX_HEATMAP_COLUMNS) {
      return (
        <p className="text-xs text-muted-foreground">
          The heatmap is shown for up to {MAX_HEATMAP_COLUMNS} columns; see the table below.
        </p>
      );
    }
  }
  return null;
}
