import { Link } from "react-router-dom";

import type { OptimizationListRow } from "../../lib/optimizationList";
import { formatCreatedAt, formatOptimizationScore } from "../../lib/optimizationList";
import { cn } from "../../ui";
import { evidenceToneClass } from "./optimizationListCells";

/** The same rows as the table, as tiles. */
export function OptimizationCards({ rows }: Readonly<{ rows: readonly OptimizationListRow[] }>) {
  return (
    <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
      {rows.map((row) => {
        const inSample = formatOptimizationScore(row.metricKey, row.bestInSample);
        const oos = formatOptimizationScore(row.metricKey, row.bestOos);
        return (
          <Link
            key={row.id}
            to={`/optimizations/${encodeURIComponent(row.id)}`}
            className="flex flex-col gap-3 rounded-md border border-border bg-card p-4 hover:bg-accent/40"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-foreground">{row.strategy ?? "Base run not listed"}</div>
                <div className="font-mono text-[11px] text-muted-foreground">
                  {[row.symbols.join(", "), row.timeframe].filter(Boolean).join(" · ") || "—"}
                </div>
              </div>
              <span className="shrink-0 rounded border border-border px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                {row.metric}
              </span>
            </div>
            <dl className="grid grid-cols-2 gap-3">
              <div>
                <dt className="text-[10px] uppercase tracking-wider text-muted-foreground">Selected (in-sample)</dt>
                <dd className="font-mono text-lg tabular-nums">{inSample ?? "—"}</dd>
              </div>
              <div>
                <dt className="text-[10px] uppercase tracking-wider text-muted-foreground">Best OOS</dt>
                <dd className="font-mono text-lg tabular-nums">{oos ?? "—"}</dd>
              </div>
            </dl>
            <div className={cn("text-[11px]", evidenceToneClass(row.oosEvidence.state))}>{row.oosEvidence.label}</div>
            <div className="flex items-center justify-between font-mono text-[11px] text-muted-foreground">
              <span>
                {row.nTrials ?? "—"} trials · {row.split}
              </span>
              <span>{formatCreatedAt(row.createdAt)}</span>
            </div>
          </Link>
        );
      })}
    </div>
  );
}
