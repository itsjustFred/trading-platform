import type { ReactNode } from "react";

import type { Trade } from "../../api/types";
import { TONE_TEXT, type Tone } from "../../ui/tone";
import { formatTradePnlSummary, tradeSummaryTone } from "../../lib/tradeReplay";
import {
  exitReasonLabel,
  finiteNumber,
  formatChartPrice,
  formatR,
  formatUtcTime,
  isLong,
  tradeLevels,
  hasRecordedExit,
} from "../../lib/tradeReplayChart";

function SummaryTile({ label, value, tone, hint }: Readonly<{ label: string; value: ReactNode; tone: Tone; hint?: string }>) {
  return (
    <div className="min-w-0 rounded-md border border-border bg-background/40 px-3 py-2">
      <div className="text-[10px] uppercase tracking-widest text-muted-foreground">{label}</div>
      <div className={`mt-0.5 font-mono text-sm font-semibold tabular-nums ${TONE_TEXT[tone]}`}>{value}</div>
      {hint ? <div className="mt-0.5 font-mono text-[11px] tabular-nums text-muted-foreground">{hint}</div> : null}
    </div>
  );
}

function priceText(price: number | null | undefined, decimals: number): string {
  return formatChartPrice(finiteNumber(price), decimals);
}

/** The trade's direction, entry, exit, risk and P&L as tiles. Times are UTC. */
export function TradeSummaryCards({ trade, decimals }: Readonly<{ trade: Trade; decimals: number }>) {
  const stop = tradeLevels({ ...trade, meta: trade.meta ?? null }).find((level) => level.label === "SL");
  const held = trade.holding_bars ?? trade.bars_held;
  const rows: Array<{ label: string; value: string; hint?: string; tone?: Tone }> = [
    {
      label: "Trade",
      value: `${isLong(trade.direction) ? "LONG" : "SHORT"} ${trade.symbol}`,
      tone: isLong(trade.direction) ? "info" : "warning",
    },
    { label: "Entry", value: priceText(trade.entry_price, decimals), hint: formatUtcTime(trade.entry_time) },
    hasRecordedExit(trade)
      ? {
          label: "Exit",
          value: priceText(trade.exit_price, decimals),
          hint: `${formatUtcTime(trade.exit_time)} · ${exitReasonLabel(trade.exit_reason)}`,
        }
      : { label: "Exit", value: "—", hint: "no recorded exit" },
    { label: "Stop loss", value: stop ? priceText(stop.price, decimals) : "—" },
    { label: "P&L", value: formatTradePnlSummary(trade), tone: tradeSummaryTone("P&L", trade) },
    {
      label: "R multiple",
      value: formatR(trade.r_multiple),
      hint: held != null ? `${held} bars held` : undefined,
      tone: tradeSummaryTone("P&L", trade),
    },
  ];
  return (
    <div className="grid grid-cols-2 gap-2 md:grid-cols-3 xl:grid-cols-6">
      {rows.map((row) => (
        <SummaryTile key={row.label} label={row.label} value={row.value} hint={row.hint} tone={row.tone ?? "neutral"} />
      ))}
    </div>
  );
}
