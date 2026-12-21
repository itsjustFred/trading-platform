import type { ReactNode } from "react";

import type { Trade } from "../../api/types";
import { TONE_TEXT, type Tone } from "../../ui/tone";
import { formatPrice, formatTradePnlSummary, tradeSummaryTone } from "../../lib/tradeReplay";

function SummaryTile({ label, value, tone }: Readonly<{ label: string; value: ReactNode; tone: Tone }>) {
  return (
    <div className="min-w-36 rounded-md border border-border bg-background/40 px-3 py-2">
      <div className="text-[10px] uppercase tracking-widest text-muted-foreground">{label}</div>
      <div className={`mt-0.5 font-mono text-sm font-semibold tabular-nums ${TONE_TEXT[tone]}`}>{value}</div>
    </div>
  );
}

function priceAt(price: number | null | undefined, iso: string | null | undefined): string {
  const priceText = price == null || !Number.isFinite(price) ? "—" : formatPrice(price);
  return `${priceText} @ ${(iso ?? "").slice(0, 16) || "—"}`;
}

/** The trade's direction, entry, exit and P&L as tiles. */
export function TradeSummaryCards({ trade }: Readonly<{ trade: Trade }>) {
  const rows: Array<{ label: string; value: string }> = [
    { label: "Direction", value: trade.direction },
    { label: "Symbol", value: trade.symbol },
    { label: "Entry", value: priceAt(trade.entry_price, trade.entry_time_iso) },
    { label: "Exit", value: priceAt(trade.exit_price, trade.exit_time_iso) },
    { label: "P&L", value: formatTradePnlSummary(trade) },
  ];
  return (
    <div className="flex flex-wrap gap-2">
      {rows.map((row) => (
        <SummaryTile key={row.label} label={row.label} value={row.value} tone={tradeSummaryTone(row.label, trade)} />
      ))}
    </div>
  );
}
