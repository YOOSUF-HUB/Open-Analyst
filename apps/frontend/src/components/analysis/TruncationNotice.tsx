import { Info } from "lucide-react";
import { describeTruncation } from "@/lib/analysis";
import type { AnalysisResult } from "@/types/analysis";

/** Banner explaining that the backend returned only part of the result. */
export function TruncationNotice({ result }: { result: AnalysisResult }) {
  const message = describeTruncation(result);
  if (message === null) return null;
  return (
    <div
      role="status"
      className="flex items-start gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900"
    >
      <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
      <p>{message}</p>
    </div>
  );
}
