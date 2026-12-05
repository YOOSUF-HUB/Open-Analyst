import { Badge, type BadgeProps } from "@/components/ui/badge";
import { STATUS_LABELS } from "@/lib/analysis";
import type { AnalysisStatus } from "@/types/analysis";

const VARIANTS: Readonly<Record<AnalysisStatus, NonNullable<BadgeProps["variant"]>>> = {
  completed: "default",
  failed: "destructive",
  running: "secondary",
  pending: "outline",
};

export function AnalysisStatusBadge({ status }: { status: AnalysisStatus }) {
  return <Badge variant={VARIANTS[status]}>{STATUS_LABELS[status]}</Badge>;
}
