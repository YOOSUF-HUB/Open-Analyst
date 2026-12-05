import ReactECharts from "echarts-for-react";
import { buildCorrelationHeatmapOption } from "@/lib/analysis";
import type { AnalysisResult } from "@/types/analysis";

/** Heatmap of the backend's Pearson matrix; call only when `isHeatmapRenderable`. */
export function CorrelationHeatmap({ result }: { result: AnalysisResult }) {
  const size = result.columns.length - 1;
  const height = Math.min(720, Math.max(300, size * 36 + 140));
  return (
    <section aria-label="Correlation heatmap">
      <ReactECharts option={buildCorrelationHeatmapOption(result)} style={{ height }} notMerge />
    </section>
  );
}
