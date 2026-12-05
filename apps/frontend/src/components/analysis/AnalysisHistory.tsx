import { useEffect, useState } from "react";
import { AlertCircle, Loader2, RefreshCw, Trash2 } from "lucide-react";
import { deleteAnalysis, listAnalyses } from "@/services/api";
import { OPERATION_LABELS, describeAnalysisError, formatTimestamp } from "@/lib/analysis";
import { cn } from "@/lib/utils";
import type { AnalysisListResponse } from "@/types/analysis";
import { AnalysisStatusBadge } from "./AnalysisStatusBadge";

export const HISTORY_PAGE_SIZE = 10;
/** How long the "Confirm delete" button stays armed. */
export const DELETE_CONFIRM_MS = 3000;

const SMALL_BUTTON_CLASS =
  "inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs hover:bg-muted/40 disabled:pointer-events-none disabled:opacity-50";

interface AnalysisHistoryProps {
  datasetId: string;
  /** Change it to show the newest entries again (back to page 1, reloaded). */
  refreshKey: number;
  selectedRecordId: string | null;
  onSelect: (recordId: string) => void;
  /** A record was deleted here, or found to be already gone. */
  onDeleted: (recordId: string) => void;
  /** Listing returned 404 without a record: the dataset itself is gone. */
  onDatasetNotFound?: () => void;
}

type LoadState =
  | { status: "loading"; page: AnalysisListResponse | null }
  | { status: "loaded"; page: AnalysisListResponse }
  | { status: "error"; message: string; page: AnalysisListResponse | null };

/** Paged list of a dataset's analyses (summaries only), with select and delete. */
export function AnalysisHistory({
  datasetId,
  refreshKey,
  selectedRecordId,
  onSelect,
  onDeleted,
  onDatasetNotFound,
}: AnalysisHistoryProps) {
  const [offset, setOffset] = useState(0);
  const [reloadToken, setReloadToken] = useState(0);
  const [load, setLoad] = useState<LoadState>({ status: "loading", page: null });
  const [confirmingId, setConfirmingId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // A new dataset or refresh key starts again from the newest entries.
  const [seen, setSeen] = useState({ datasetId, refreshKey });
  if (seen.datasetId !== datasetId || seen.refreshKey !== refreshKey) {
    setSeen({ datasetId, refreshKey });
    setOffset(0);
    setReloadToken((token) => token + 1);
  }

  const reload = () => setReloadToken((token) => token + 1);

  useEffect(() => {
    let cancelled = false;
    setLoad((previous) => ({ status: "loading", page: previous.page }));
    listAnalyses(datasetId, { limit: HISTORY_PAGE_SIZE, offset })
      .then((page) => {
        if (cancelled) return;
        // The page emptied (e.g. its last entry was deleted): show the last non-empty page.
        if (page.records.length === 0 && offset > 0) {
          const lastPageOffset =
            page.total > 0 ? Math.floor((page.total - 1) / HISTORY_PAGE_SIZE) * HISTORY_PAGE_SIZE : 0;
          setOffset(Math.min(lastPageOffset, offset - HISTORY_PAGE_SIZE));
          return;
        }
        setLoad({ status: "loaded", page });
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const info = describeAnalysisError(error, "history");
        setLoad((previous) => ({ status: "error", message: info.message, page: previous.page }));
        if (info.kind === "dataset_not_found") onDatasetNotFound?.();
      });
    return () => {
      cancelled = true;
    };
    // onDatasetNotFound is deliberately not a dependency: a parent's inline
    // callback would otherwise refetch the page on every parent render.
  }, [datasetId, offset, reloadToken]);

  // An armed delete button disarms itself after a few seconds.
  useEffect(() => {
    if (confirmingId === null) return;
    const timer = setTimeout(() => setConfirmingId(null), DELETE_CONFIRM_MS);
    return () => clearTimeout(timer);
  }, [confirmingId]);

  const remove = async (recordId: string) => {
    setConfirmingId(null);
    setDeletingId(recordId);
    setNotice(null);
    try {
      await deleteAnalysis(recordId);
      onDeleted(recordId);
      reload();
    } catch (error: unknown) {
      const info = describeAnalysisError(error, "delete");
      setNotice(info.message);
      if (info.kind === "analysis_not_found") {
        onDeleted(recordId);
        reload();
      }
    } finally {
      setDeletingId(null);
    }
  };

  const page = load.page;
  const records = page?.records ?? [];
  const loading = load.status === "loading";
  const busy = loading || deletingId !== null;

  return (
    <section aria-label="Analysis history" className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">History</h3>
        <button
          type="button"
          aria-label="Refresh history"
          title="Refresh history"
          className={SMALL_BUTTON_CLASS}
          disabled={busy}
          onClick={() => {
            setNotice(null);
            reload();
          }}
        >
          <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
        </button>
      </div>

      {notice && (
        <p role="alert" className="text-xs text-destructive">
          {notice}
        </p>
      )}

      {load.status === "error" && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive"
        >
          <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <div className="flex-1 space-y-2">
            <p>{load.message}</p>
            <button type="button" className={SMALL_BUTTON_CLASS} onClick={reload}>
              Retry
            </button>
          </div>
        </div>
      )}

      {page === null && loading && (
        <p className="flex items-center gap-2 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
          Loading history…
        </p>
      )}

      {page !== null && records.length === 0 && load.status !== "error" && (
        <p className="py-4 text-center text-xs text-muted-foreground">
          No analyses yet — run one to see it here.
        </p>
      )}

      {records.length > 0 && (
        <ul className="space-y-1.5" aria-busy={loading}>
          {records.map((summary) => {
            const selected = summary.record_id === selectedRecordId;
            const confirming = summary.record_id === confirmingId;
            const deleting = summary.record_id === deletingId;
            const label = OPERATION_LABELS[summary.operation];
            return (
              <li
                key={summary.record_id}
                className={cn(
                  "flex items-start gap-2 rounded-md border px-2.5 py-2",
                  selected ? "border-primary bg-primary/5" : "hover:bg-muted/30",
                )}
              >
                <button
                  type="button"
                  aria-current={selected ? "true" : undefined}
                  className="min-w-0 flex-1 space-y-1 text-left"
                  onClick={() => onSelect(summary.record_id)}
                >
                  <span className="flex items-center gap-2">
                    <span className="text-sm font-medium">{label}</span>
                    <AnalysisStatusBadge status={summary.status} />
                  </span>
                  <span className="block text-xs text-muted-foreground">
                    {formatTimestamp(summary.created_at)}
                  </span>
                  {summary.status === "failed" && summary.error_message && (
                    <span
                      className="line-clamp-2 block text-xs text-destructive"
                      title={summary.error_message}
                    >
                      {summary.error_message}
                    </span>
                  )}
                </button>
                <button
                  type="button"
                  aria-label={
                    confirming
                      ? `Confirm delete ${label} analysis`
                      : `Delete ${label} analysis`
                  }
                  className={cn(
                    SMALL_BUTTON_CLASS,
                    confirming && "border-destructive text-destructive",
                  )}
                  disabled={deletingId !== null}
                  onClick={() =>
                    confirming ? void remove(summary.record_id) : setConfirmingId(summary.record_id)
                  }
                >
                  {deleting ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                  ) : confirming ? (
                    "Confirm?"
                  ) : (
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  )}
                </button>
              </li>
            );
          })}
        </ul>
      )}

      {page !== null && page.total > HISTORY_PAGE_SIZE && (
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span>
            {(page.offset + 1).toLocaleString()}–
            {(page.offset + page.records.length).toLocaleString()} of {page.total.toLocaleString()}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              className={SMALL_BUTTON_CLASS}
              disabled={busy || offset === 0}
              onClick={() => setOffset(Math.max(0, offset - HISTORY_PAGE_SIZE))}
            >
              Previous
            </button>
            <button
              type="button"
              className={SMALL_BUTTON_CLASS}
              disabled={busy || page.offset + page.records.length >= page.total}
              onClick={() => setOffset(offset + HISTORY_PAGE_SIZE)}
            >
              Next
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
