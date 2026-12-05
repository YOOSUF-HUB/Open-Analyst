import { useEffect, useRef, useState } from "react";
import { AlertCircle, Loader2, Play } from "lucide-react";
import { getAnalysis, submitAnalysis } from "@/services/api";
import { describeAnalysisError, type AnalysisErrorInfo } from "@/lib/analysis";
import type { AnalysisOperation, AnalysisRecordResponse } from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";
import { AnalysisHistory } from "./AnalysisHistory";
import { AnalysisResultView } from "./AnalysisResultView";
import { OperationSelector } from "./OperationSelector";
import { AggregateForm } from "./forms/AggregateForm";
import { CorrelateForm } from "./forms/CorrelateForm";
import { DescribeForm } from "./forms/DescribeForm";
import { FilterForm } from "./forms/FilterForm";
import { SortForm } from "./forms/SortForm";
import { buildRequest, initialDrafts, type AnalysisDrafts } from "./forms/drafts";

interface AnalysisWorkspaceProps {
  datasetId: string;
  columns: readonly ColumnProfile[];
  /** The dataset was deleted elsewhere: leave the workspace (back to upload). */
  onDatasetGone: () => void;
}

type SubmitState =
  | { status: "idle" }
  | { status: "submitting" }
  | { status: "error"; info: AnalysisErrorInfo };

type SelectedState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "loaded"; record: AnalysisRecordResponse }
  | { status: "error"; message: string };

const CARD_CLASS = "rounded-lg border bg-card p-5";

/** Builder, result and history for one dataset (Phase 2, M6.6). */
export function AnalysisWorkspace({ datasetId, columns, onDatasetGone }: AnalysisWorkspaceProps) {
  const [operation, setOperation] = useState<AnalysisOperation>("filter");
  const [drafts, setDrafts] = useState<AnalysisDrafts>(initialDrafts);
  const [submit, setSubmit] = useState<SubmitState>({ status: "idle" });
  const [retryBlockedSeconds, setRetryBlockedSeconds] = useState<number | null>(null);
  const [selectedRecordId, setSelectedRecordId] = useState<string | null>(null);
  const [selected, setSelected] = useState<SelectedState>({ status: "idle" });
  const [historyKey, setHistoryKey] = useState(0);
  const [datasetGone, setDatasetGone] = useState(false);

  // Only the most recent submit/selection may update the result panel.
  const latestRequest = useRef(0);

  // After a 503, Run stays disabled for the server's Retry-After period.
  useEffect(() => {
    if (retryBlockedSeconds === null) return;
    const timer = setTimeout(() => setRetryBlockedSeconds(null), retryBlockedSeconds * 1000);
    return () => clearTimeout(timer);
  }, [retryBlockedSeconds]);

  const refreshHistory = () => setHistoryKey((key) => key + 1);

  const loadRecord = async (recordId: string) => {
    const requestId = ++latestRequest.current;
    setSelectedRecordId(recordId);
    setSelected({ status: "loading" });
    try {
      const record = await getAnalysis(recordId);
      if (requestId === latestRequest.current) setSelected({ status: "loaded", record });
    } catch (error: unknown) {
      if (requestId !== latestRequest.current) return;
      const info = describeAnalysisError(error, "load");
      setSelected({ status: "error", message: info.message });
      if (info.kind === "analysis_not_found") setSelectedRecordId(null);
      if (info.refreshHistory) refreshHistory();
    }
  };

  const built = buildRequest(operation, drafts, columns);
  const submitting = submit.status === "submitting";
  const canRun = built.issues.length === 0 && !submitting && retryBlockedSeconds === null;

  const run = async () => {
    if (!canRun) return;
    const requestId = ++latestRequest.current;
    setSubmit({ status: "submitting" });
    try {
      const record = await submitAnalysis(datasetId, built.request);
      setSubmit({ status: "idle" });
      if (requestId === latestRequest.current) {
        setSelectedRecordId(record.record_id);
        setSelected({ status: "loaded", record });
      }
      refreshHistory();
    } catch (error: unknown) {
      const info = describeAnalysisError(error, "submit");
      if (info.kind === "dataset_not_found") {
        setSubmit({ status: "idle" });
        setDatasetGone(true);
        return;
      }
      setSubmit({ status: "error", info });
      if (info.kind === "busy" && info.retryAfterSeconds !== undefined && info.retryAfterSeconds > 0) {
        setRetryBlockedSeconds(info.retryAfterSeconds);
      }
      if (info.refreshHistory) refreshHistory();
      // A failed or timed-out run left a `failed` record: show it like any other.
      // (A 409 also names its record, but that record has been deleted.)
      const recordKept = info.kind === "record_failed" || info.kind === "timeout";
      if (recordKept && info.recordId && requestId === latestRequest.current) {
        void loadRecord(info.recordId);
      }
    }
  };

  const handleDeleted = (recordId: string) => {
    if (recordId !== selectedRecordId) return;
    latestRequest.current += 1;
    setSelectedRecordId(null);
    setSelected({ status: "idle" });
  };

  if (datasetGone) {
    return (
      <div role="alert" className={`${CARD_CLASS} flex flex-col items-start gap-3 text-sm`}>
        <p className="flex items-center gap-2 text-destructive">
          <AlertCircle className="h-4 w-4" aria-hidden="true" />
          This dataset no longer exists.
        </p>
        <button
          type="button"
          onClick={onDatasetGone}
          className="rounded-md border px-3 py-1.5 text-sm hover:bg-muted/40"
        >
          Upload a dataset
        </button>
      </div>
    );
  }

  const setDraft =
    <K extends AnalysisOperation>(key: K) =>
    (draft: AnalysisDrafts[K]) =>
      setDrafts((previous) => ({ ...previous, [key]: draft }));
  const formProps = { columns, disabled: submitting };

  return (
    <div className="grid gap-6 lg:grid-cols-3">
      <div className={`${CARD_CLASS} lg:col-span-1 lg:self-start`}>
        <AnalysisHistory
          datasetId={datasetId}
          refreshKey={historyKey}
          selectedRecordId={selectedRecordId}
          onSelect={(recordId) => void loadRecord(recordId)}
          onDeleted={handleDeleted}
          onDatasetNotFound={() => setDatasetGone(true)}
        />
      </div>

      <div className="space-y-6 lg:col-span-2">
        <section aria-label="Analysis builder" className={`${CARD_CLASS} space-y-5`}>
          <OperationSelector value={operation} onChange={setOperation} disabled={submitting} />

          {operation === "filter" && (
            <FilterForm {...formProps} draft={drafts.filter} onChange={setDraft("filter")} />
          )}
          {operation === "sort" && (
            <SortForm {...formProps} draft={drafts.sort} onChange={setDraft("sort")} />
          )}
          {operation === "aggregate" && (
            <AggregateForm {...formProps} draft={drafts.aggregate} onChange={setDraft("aggregate")} />
          )}
          {operation === "describe" && (
            <DescribeForm {...formProps} draft={drafts.describe} onChange={setDraft("describe")} />
          )}
          {operation === "correlate" && (
            <CorrelateForm {...formProps} draft={drafts.correlate} onChange={setDraft("correlate")} />
          )}

          {built.issues.length > 0 && (
            <ul aria-label="Before running" className="list-inside list-disc text-xs text-muted-foreground">
              {built.issues.map((issue) => (
                <li key={issue}>{issue}</li>
              ))}
            </ul>
          )}

          {submit.status === "error" && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <p>{submit.info.message}</p>
            </div>
          )}

          <button
            type="button"
            disabled={!canRun}
            onClick={() => void run()}
            className="inline-flex items-center gap-2 rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:pointer-events-none disabled:opacity-50"
          >
            {submitting ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Play className="h-4 w-4" aria-hidden="true" />
            )}
            {submitting ? "Running…" : "Run analysis"}
          </button>
        </section>

        <div className={CARD_CLASS}>
          <ResultPanel selected={selected} />
        </div>
      </div>
    </div>
  );
}

function ResultPanel({ selected }: { selected: SelectedState }) {
  switch (selected.status) {
    case "idle":
      return (
        <p className="py-8 text-center text-sm text-muted-foreground">
          Run an analysis, or choose one from the history, to see its result here.
        </p>
      );
    case "loading":
      return (
        <p className="flex items-center justify-center gap-2 py-8 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          Loading analysis…
        </p>
      );
    case "error":
      return (
        <p role="alert" className="flex items-center gap-2 text-sm text-destructive">
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          {selected.message}
        </p>
      );
    case "loaded":
      return <AnalysisResultView record={selected.record} />;
  }
}
