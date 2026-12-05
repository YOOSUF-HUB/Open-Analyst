import { useState } from "react";
import { formatCell, resultColumnLabel } from "@/lib/analysis";
import { cn } from "@/lib/utils";
import type { AnalysisResult, ResultValue } from "@/types/analysis";

export const RESULT_PAGE_SIZE = 100;

const PAGER_BUTTON_CLASS =
  "rounded-md border px-2.5 py-1 text-xs hover:bg-muted/40 disabled:pointer-events-none disabled:opacity-50";

interface ResultTableProps {
  result: AnalysisResult;
  pageSize?: number;
}

/**
 * Positional table for every operation.  Rows and cells are keyed by index
 * because aggregate output names may repeat.  Paging only slices the rows the
 * backend already returned.
 */
export function ResultTable({ result, pageSize = RESULT_PAGE_SIZE }: ResultTableProps) {
  // The page belongs to one result: a new result starts on its first page.
  const [paging, setPaging] = useState({ result, page: 0 });
  const page = paging.result === result ? paging.page : 0;
  const setPage = (next: number) => setPaging({ result, page: next });

  const { rows, columns, operation } = result;
  if (rows.length === 0) {
    return (
      <p className="py-8 text-center text-sm text-muted-foreground">
        {operation === "filter" ? "No rows matched." : "No results."}
      </p>
    );
  }

  const pageCount = Math.ceil(rows.length / pageSize);
  const start = page * pageSize;
  const visible = rows.slice(start, start + pageSize);
  // Describe and correlate rows are labelled by their first cell (a column name).
  const rowHeaderColumn = operation === "correlate" || operation === "describe";

  return (
    <div className="space-y-2">
      <div className="max-h-[28rem] overflow-auto rounded-lg border">
        <table className="w-full text-xs" aria-label="Result table">
          <thead className="sticky top-0 z-10 bg-muted/80 backdrop-blur-sm">
            <tr className="border-b">
              {columns.map((name, index) => {
                const label = resultColumnLabel(operation, name, index);
                return (
                  <th
                    key={index}
                    scope="col"
                    title={name}
                    className="whitespace-nowrap px-3 py-2 text-left font-mono font-medium text-muted-foreground"
                  >
                    {label === "" ? <span className="sr-only">Column</span> : label}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {visible.map((row, rowIndex) => (
              <tr key={start + rowIndex} className="border-b last:border-0 hover:bg-muted/20">
                {row.map((value, index) =>
                  rowHeaderColumn && index === 0 ? (
                    <th key={index} scope="row" className="whitespace-nowrap px-3 py-1.5 text-left font-mono font-medium">
                      {formatCell(value)}
                    </th>
                  ) : (
                    <Cell key={index} value={value} />
                  ),
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {pageCount > 1 && (
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span>
            Rows {(start + 1).toLocaleString()}–{(start + visible.length).toLocaleString()} of{" "}
            {rows.length.toLocaleString()}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              className={PAGER_BUTTON_CLASS}
              disabled={page === 0}
              onClick={() => setPage(page - 1)}
            >
              Previous
            </button>
            <button
              type="button"
              className={PAGER_BUTTON_CLASS}
              disabled={page >= pageCount - 1}
              onClick={() => setPage(page + 1)}
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function Cell({ value }: { value: ResultValue }) {
  const text = formatCell(value);
  return (
    <td
      title={text}
      className={cn(
        "max-w-[240px] truncate whitespace-nowrap px-3 py-1.5",
        value === null && "italic text-muted-foreground/50",
        typeof value === "number" && "text-right tabular-nums",
      )}
    >
      {text}
    </td>
  );
}
