import { Link } from "react-router-dom";

import type { BacktestMetadataItem } from "../../api/types";
import { listMetricsFor } from "../../lib/backtestListMetrics";
import {
  formatCompactDate,
  formatMaxDrawdown,
  formatPeriod,
  formatPsr,
  formatPValue,
  formatSymbolTimeframe,
} from "../../lib/backtestListFormat";
import { formatFixed, formatSignedPercent } from "../../lib/statFormat";
import { cn } from "../../ui";
import { EquitySpark } from "./backtestCellParts";
import { pValueToneClass, signedToneClass } from "./backtestTone";

function Metric({
  label,
  value,
  tone,
  unmeasured,
}: Readonly<{ label: string; value: string; tone: string; unmeasured: boolean }>) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5 rounded border border-border/70 bg-background/50 px-2 py-1.5">
      <span className="truncate text-[10px] uppercase tracking-wider text-muted-foreground">{label}</span>
      <span
        className={cn("font-mono text-sm tabular-nums", unmeasured ? "text-muted-foreground" : tone)}
        title={unmeasured ? "Not measured" : undefined}
      >
        {value}
      </span>
    </div>
  );
}

/**
 * One backtest as a card. The strategy title is a stretched link, so the whole
 * card opens the detail page; the checkbox sits above it.
 */
function BacktestCard({
  item,
  preview,
  selected,
  onToggleSelect,
}: Readonly<{
  item: BacktestMetadataItem;
  preview: number[] | undefined;
  selected: boolean;
  onToggleSelect: (id: string) => void;
}>) {
  const metrics = listMetricsFor(item);
  const trades = Number.isFinite(item.trade_count) ? String(item.trade_count) : "—";
  const maxDd = metrics.maxDrawdown;
  return (
    <article
      data-selected={selected || undefined}
      className={cn(
        "relative flex flex-col gap-3 rounded-md border bg-card p-4 transition-colors hover:border-primary/50",
        selected ? "border-primary/70 bg-primary/5" : "border-border",
      )}
    >
      <div className="flex items-start gap-3">
        <input
          type="checkbox"
          aria-label={`Select ${item.strategy_name || item.id}`}
          checked={selected}
          onChange={() => onToggleSelect(item.id)}
          className="relative z-10 mt-1 h-4 w-4 cursor-pointer accent-[var(--color-primary)]"
        />
        <div className="flex min-w-0 flex-col gap-0.5">
          <Link
            to={`/backtests/${encodeURIComponent(item.id)}`}
            className="truncate text-sm font-semibold after:absolute after:inset-0 after:content-[''] hover:text-primary"
          >
            {item.strategy_name || item.id}
          </Link>
          <span className="truncate font-mono text-[11px] text-muted-foreground">
            {formatSymbolTimeframe(item.symbols, item.timeframe)}
          </span>
        </div>
      </div>

      <div className="flex h-24 items-center justify-center overflow-hidden rounded border border-border/70 bg-background/50">
        <EquitySpark preview={preview} startDate={item.start_date} endDate={item.end_date} width="fill" height={96} />
      </div>

      <div className="grid grid-cols-3 gap-2">
        <Metric label="Return" value={formatSignedPercent(metrics.totalReturn)} tone={signedToneClass(metrics.totalReturn)} unmeasured={metrics.totalReturn === null} />
        <Metric label="Sharpe" value={formatFixed(metrics.sharpe, 2)} tone={signedToneClass(metrics.sharpe)} unmeasured={metrics.sharpe === null} />
        <Metric label="Max DD" value={formatMaxDrawdown(maxDd)} tone="text-destructive" unmeasured={maxDd === null} />
        <Metric label="Trades" value={trades} tone="text-foreground" unmeasured={!Number.isFinite(item.trade_count)} />
        <Metric label="p-value" value={formatPValue(metrics.pValue)} tone={pValueToneClass(metrics.pValue)} unmeasured={metrics.pValue === null} />
        <Metric label="PSR" value={formatPsr(metrics.psr)} tone="text-foreground" unmeasured={metrics.psr === null} />
      </div>

      <div className="flex flex-wrap justify-between gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
        <span className="font-mono">{formatPeriod(item.start_date, item.end_date)}</span>
        <span className="font-mono">Created {formatCompactDate(item.created_at)}</span>
      </div>
    </article>
  );
}

/** Card grid for one page of backtests. */
export function BacktestCards({
  rows,
  previews,
  selectedIds,
  onToggleSelect,
}: Readonly<{
  rows: readonly BacktestMetadataItem[];
  previews: Readonly<Record<string, number[] | undefined>>;
  selectedIds: ReadonlySet<string>;
  onToggleSelect: (id: string) => void;
}>) {
  return (
    <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
      {rows.map((item) => (
        <BacktestCard
          key={item.id}
          item={item}
          preview={previews[item.id]}
          selected={selectedIds.has(item.id)}
          onToggleSelect={onToggleSelect}
        />
      ))}
    </div>
  );
}
