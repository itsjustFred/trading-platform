import type { OptimizationOosEvidenceState } from "../../lib/optimizationEvidence";

/** Text colour for an OOS evidence state (token classes; the lib's hex colours are not used here). */
export function evidenceToneClass(state: OptimizationOosEvidenceState): string {
  switch (state) {
    case "available":
      return "text-success";
    case "decayed":
    case "degraded":
      return "text-warning";
    case "unavailable":
      return "text-muted-foreground";
  }
}
