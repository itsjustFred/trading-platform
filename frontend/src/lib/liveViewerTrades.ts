import type { LivePosition, LiveTradeSlippage } from "../api/types.ts";
import {
  fillPriceIsUsable,
  pipValueScale,
  signalPriceIsUsable,
} from "./livePositionMath.ts";
import { stringifyUnknownValue } from "./unknownValue.ts";

export type ViewerTrade = {
  id: string;
  symbol: string;
  side: "BUY" | "SELL";
  /** null when the broker did not state a usable fill size (G22). */
  size: number | null;
  /** null when the stored theoretical price is not a usable price (G22). */
  entry: number | null;
  exit: number | null;
  pnl: number | null;
  /** Which leg made pnl unknown, so the tooltip can name the real cause. */
  pnlUnknownLeg: "entry" | "exit" | "size" | "pip_value" | null;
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

export function toTradeHistoryRows(
  rows: LiveTradeSlippage[],
  pipValueRequired: boolean,
): ViewerTrade[] {
  return rows.map((row) => {
    const entry = asFinite(row.theoretical_price, 0);
    const exit = Number.isFinite(row.actual_price)
      ? asFinite(row.actual_price, 0)
      : null;
    const side = String(row.action || "").toLowerCase() === "sell" ? "SELL" : "BUY";
    const sideFactor = side === "BUY" ? 1 : -1;
    // #784: filled_qty is in the broker's own units; the stored pip_value
    // carries contract size and quote->account conversion into account
    // currency. Missing on a pip-value-required account means unknown, not 1.0.
    const pipScale = pipValueScale(row, pipValueRequired !== false);
    const computedPnl =
      exit == null
        ? null
        : (exit - entry) * asFinite(row.filled_qty, 0) * sideFactor * (pipScale ?? 1);
    // A fill whose stored price is unusable (0.0, sent_bad, absent, ...) has
    // no measurable P&L: the header must not sum a fabricated number, the
    // same rule LiveDetail applies through resolveTradePnl (G22). The entry
    // leg gets the same gate: broker-side closes store theoretical_price
    // 0.0, which would price the fill from a notional-scale entry.
    const entryUsable = signalPriceIsUsable(row.theoretical_price);
    const exitUsable = fillPriceIsUsable(row);
    // An unstated fill size is unknown too: (exit - entry) * 0 would read as
    // a measured flat trade, not "we do not know the size" (G22).
    const sizeUsable =
      row.filled_qty !== null && Number.isFinite(row.filled_qty);
    let pnlUnknownLeg: ViewerTrade["pnlUnknownLeg"] = null;
    if (!entryUsable) {
      pnlUnknownLeg = "entry";
    } else if (!exitUsable) {
      pnlUnknownLeg = "exit";
    } else if (!sizeUsable) {
      pnlUnknownLeg = "size";
    } else if (pipScale === null) {
      pnlUnknownLeg = "pip_value";
    }
    const pnl = pnlUnknownLeg === null ? computedPnl : null;
    return {
      id: `${row.execution_id || row.signal_id}`,
      symbol: row.symbol,
      side,
      size: sizeUsable ? asFinite(row.filled_qty, 0) : null,
      entry: entryUsable ? entry : null,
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
 * Unrealized P&L as a percent of entry notional. An unstated
 * `unrealized_pnl`, or an entry price / size the broker did not state
 * (the payload folds missing values to 0.0), is unknown — never a measured
 * flat 0.00% (G22).
 */
export function positionPnlPercent(position: LivePosition): number | null {
  const pnl = position.unrealized_pnl;
  if (typeof pnl !== "number" || !Number.isFinite(pnl)) return null;
  const entry = asFinite(position.entry_price, 0);
  const qty = Math.abs(asFinite(position.qty, 0));
  if (entry <= 0 || qty <= 0) return null;
  const notional = entry * qty;
  if (notional <= 0) return null;
  return (pnl / notional) * 100;
}

/**
 * The closed-trade P&L reduction the header performs: one unknown leg makes
 * the whole total unknown rather than a smaller, wrong-looking number
 * (#124, G22).
 */
export type PnlUnknownLeg = "entry" | "exit" | "size" | "pip_value";

/** Human label for the legs that made a P&L unknown, for tooltip text. */
export function unknownLegLabel(legs: readonly PnlUnknownLeg[]): string {
  const phrases: Record<PnlUnknownLeg, string> = {
    entry: "entry price",
    exit: "exit price",
    size: "fill size",
    pip_value: "pip value",
  };
  const named = legs.map((leg) => phrases[leg]);
  if (named.length <= 1) return named[0] ?? "exit price";
  return `${named.slice(0, -1).join(", ")} or ${named.at(-1)}`;
}

export function closedTradePnlSummary(
  rows: readonly {
    pnl: number | null;
    pnlUnknownLeg?: PnlUnknownLeg | null;
  }[],
): {
  total: number | null;
  unknownCount: number;
  unknownLegs: PnlUnknownLeg[];
} {
  const unknownLegs: PnlUnknownLeg[] = [];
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
