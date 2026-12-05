import ReactECharts from "echarts-for-react";
import { buildAggregateBarOption, type AggregateChartSpec } from "@/lib/analysis";
import type { AnalysisResult } from "@/types/analysis";

interface AggregateBarChartProps {
  result: AnalysisResult;
  spec: AggregateChartSpec;
}

/** Bar chart of the backend's aggregate values (no values are computed here). */
export function AggregateBarChart({ result, spec }: AggregateBarChartProps) {
  return (
    <section aria-label="Aggregate chart">
      <ReactECharts option={buildAggregateBarOption(result, spec)} style={{ height: 320 }} notMerge />
    </section>
  );
}
