import type { LiveTradeSlippage } from "../api/types.ts";
import { fillPriceIsUsable } from "./livePositionMath.ts";
import { stringifyUnknownValue } from "./unknownValue.ts";

export type ViewerTrade = {
  id: string;
  symbol: string;
  side: "BUY" | "SELL";
  size: number;
  entry: number;
  exit: number | null;
  pnl: number | null;
  /** Which leg made pnl unknown, so the tooltip can name the real cause. */
  pnlUnknownLeg: "entry" | "exit" | null;
  exitReason: string;
  time: string;
  /** Unix seconds of the exit fill; falls back to the signal time when no execution exists. */
  exitTimeUnix: number;
};

function asFinite(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return numeric;
  }
  return fallback;
}

export function toTradeHistoryRows(rows: LiveTradeSlippage[]): ViewerTrade[] {
  return rows.map((row) => {
    const entry = asFinite(row.theoretical_price, 0);
    const exit = Number.isFinite(row.actual_price)
      ? asFinite(row.actual_price, 0)
      : null;
    const side = String(row.action || "").toLowerCase() === "sell" ? "SELL" : "BUY";
    const sideFactor = side === "BUY" ? 1 : -1;
    const computedPnl =
      exit == null
        ? null
        : (exit - entry) * asFinite(row.filled_qty, 0) * sideFactor;
    // A fill whose stored price is unusable (0.0, sent_bad, absent, ...) has
    // no measurable P&L: the header must not sum a fabricated number, the
    // same rule LiveDetail applies through resolveTradePnl (G22). The entry
    // leg gets the same gate: broker-side closes store theoretical_price
    // 0.0, which would price the fill from a notional-scale entry.
    const entryUsable = fillPriceIsUsable({
      actual_price: row.theoretical_price,
      actual_price_observed: null,
    });
    const exitUsable = fillPriceIsUsable(row);
    const pnlUnknownLeg = !entryUsable ? "entry" : !exitUsable ? "exit" : null;
    const pnl = pnlUnknownLeg === null ? computedPnl : null;
    return {
      id: `${row.execution_id || row.signal_id}`,
      symbol: row.symbol,
      side,
      size: asFinite(row.filled_qty, 0),
      entry,
      exit,
      pnl,
      pnlUnknownLeg,
      exitReason:
        row.exit_reason ||
        stringifyUnknownValue(row.signal_metadata?.exit_reason),
      time: row.execution_timestamp || row.signal_timestamp,
      exitTimeUnix:
        asFinite(row.execution_time, 0) || asFinite(row.signal_time, 0),
    };
  });
}

/**
 * The closed-trade P&L reduction the header performs: one unknown leg makes
 * the whole total unknown rather than a smaller, wrong-looking number
 * (#124, G22).
 */
export function closedTradePnlSummary(
  rows: readonly {
    pnl: number | null;
    pnlUnknownLeg?: "entry" | "exit" | null;
  }[],
): {
  total: number | null;
  unknownCount: number;
  unknownLegs: ("entry" | "exit")[];
} {
  const unknownLegs: ("entry" | "exit")[] = [];
  let unknownCount = 0;
  for (const row of rows) {
    if (row.pnl !== null) continue;
    unknownCount += 1;
    const leg = row.pnlUnknownLeg ?? "exit";
    if (!unknownLegs.includes(leg)) unknownLegs.push(leg);
  }
  if (unknownCount > 0) return { total: null, unknownCount, unknownLegs };
  return {
    total: rows.reduce((sum, row) => sum + asFinite(row.pnl, 0), 0),
    unknownCount,
    unknownLegs,
  };
}
