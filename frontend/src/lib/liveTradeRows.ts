/**
 * Row model shared by the live detail and viewer trade tables. The mapping
 * keeps unknown P&L unknown (#124, G22): an unpriced fill or an unstated size
 * yields `pnl: null`, never a measured 0.
 */
import type { LiveTradeSlippage } from "../api/types.ts";
import { resolveTradePnl, signalPriceIsUsable } from "./livePositionMath.ts";
import { stringifyUnknownValue } from "./unknownValue.ts";

export interface LiveTradeRow {
  id: string;
  time: string;
  symbol: string;
  side: string;
  size: number | null;
  entryPrice: number | null;
  exitPrice: number | null;
  pnl: number | null;
  pnlPct: number | null;
  exitReason: string | null;
  duration: string | null;
  /** Shown only by tables that opt in; null means the fee is not known yet. */
  commission?: number | null;
}

/** Account trade payload rows (`/live/trades/{id}`) to detail-table rows. */
export function toDetailTradeRows(trades: readonly LiveTradeSlippage[]): LiveTradeRow[] {
  return trades.map((row, index) => {
    const metadata = row.signal_metadata as Record<string, unknown>;
    const metadataPnl = Number(metadata?.pnl ?? Number.NaN);
    const metadataPnlPct = Number(metadata?.pnl_pct ?? Number.NaN);
    const direction = String(row.action || "").toUpperCase();
    const directionFactor = direction === "SELL" ? -1 : 1;
    // An unknown price has no slippage: its PnL is unknown, not 0 (#124).
    const slippagePnl =
      row.slippage === null
        ? Number.NaN
        : -finiteOr(row.slippage, 0) * finiteOr(row.filled_qty, 0) * directionFactor;
    const fallbackPnl = Number.isFinite(slippagePnl) ? slippagePnl : null;
    // An unpriced or mispriced fill (null price, non-positive price, or a
    // verdict like sent_bad/absent) has no measurable PnL: signal metadata
    // must not resurrect a number for it (#124, G22). The entry leg gets the
    // same gate the viewer applies - a broker-side close stores
    // theoretical_price 0.0, which is not a price - and an unstated fill
    // size makes the P&L unknown the same way (G22).
    const sizeUsable = row.filled_qty !== null && Number.isFinite(row.filled_qty);
    const resolvedPnl =
      sizeUsable && signalPriceIsUsable(row.theoretical_price)
        ? resolveTradePnl(row, metadataPnl, fallbackPnl)
        : null;
    const durationFromMeta = stringifyUnknownValue(
      metadata?.duration ?? metadata?.holding_time ?? metadata?.bars_held,
    ).trim();
    const exitReason =
      row.exit_reason ||
      stringifyUnknownValue(metadata?.exit_reason ?? metadata?.reason).trim();
    const size =
      typeof row.position_size === "number" && Number.isFinite(row.position_size)
        ? row.position_size
        : row.filled_qty;

    return {
      id: row.execution_id || row.signal_id || `${row.symbol}-${row.execution_time}-${index}`,
      time: row.execution_timestamp || row.signal_timestamp || "",
      symbol: row.symbol,
      side: direction || "BUY",
      size,
      entryPrice: row.theoretical_price,
      exitPrice: row.actual_price,
      pnl: resolvedPnl,
      // A P&L the fill cannot measure has no measurable percent either.
      pnlPct: resolvedPnl !== null && Number.isFinite(metadataPnlPct) ? metadataPnlPct : null,
      exitReason: exitReason || null,
      duration: durationFromMeta || null,
      commission: row.commission ?? null,
    };
  });
}

function finiteOr(value: unknown, fallback: number): number {
  if (typeof value === "number") return Number.isFinite(value) ? value : fallback;
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : fallback;
  }
  return fallback;
}
