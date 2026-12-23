import type { OptimizationStatMap } from "../../../api/types";
import { formatStatCell } from "../../../lib/optimizationDetail";
import { Card, CardBody, CardHeader, cn } from "../../../ui";

const ROWS = [
  { key: "sharpe_ratio", label: "Sharpe" },
  { key: "total_pnl", label: "Net profit" },
  { key: "cagr", label: "CAGR" },
  { key: "win_rate", label: "Win rate" },
  { key: "max_drawdown_pct", label: "Max drawdown" },
  { key: "profit_factor", label: "Profit factor" },
  { key: "total_trades", label: "Trades" },
];

export type PanelTone = "primary" | "warning" | "success";

const TONE_CLASS: Record<PanelTone, string> = {
  primary: "text-primary",
  warning: "text-warning",
  success: "text-success",
};

/** Headline stats for one window. An unmeasured stat shows "—", never 0. */
export function StatsPanel({
  title,
  stats,
  tone,
}: Readonly<{ title: string; stats: OptimizationStatMap | undefined; tone: PanelTone }>) {
  return (
    <Card>
      <CardHeader title={title} />
      <CardBody>
        <dl className="flex flex-col divide-y divide-border/60">
          {ROWS.map((row) => (
            <div key={row.key} className="flex items-center justify-between gap-3 py-1.5 text-sm">
              <dt className="text-muted-foreground">{row.label}</dt>
              <dd className={cn("font-mono tabular-nums", TONE_CLASS[tone])}>
                {formatStatCell(row.key, stats?.[row.key] ?? null) ?? "—"}
              </dd>
            </div>
          ))}
        </dl>
      </CardBody>
    </Card>
  );
}
