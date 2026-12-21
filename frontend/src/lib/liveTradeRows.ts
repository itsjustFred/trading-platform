/**
 * Row model of the live fill tables (account page and live viewer).
 *
 * `/live/trades/{id}` returns one row per fill, not one per closed trade: the
 * signal's price and the price the broker filled it at. The difference is
 * slippage, not a P&L, and an entry fill is not an exit. Broker-side closes
 * are left out by the backend (they have no signal price).
 */
import type { LiveTradeSlippage } from "../api/types.ts";
import { fillPriceIsUsable, signalPriceIsUsable } from "./livePositionMath.ts";
import { stringifyUnknownValue } from "./unknownValue.ts";

export interface LiveFillRow {
  id: string;
  time: string;
  symbol: string;
  side: "BUY" | "SELL";
  /** null: the broker did not state a usable fill size (G22). */
  size: number | null;
  signalPrice: number | null;
  fillPrice: number | null;
  /** Cost against the signal price in basis points; positive is worse for either side. */
  slippageBps: number | null;
  /** null: the fee is not known yet. */
  commission: number | null;
  reason: string | null;
}

export function toLiveFillRows(trades: readonly LiveTradeSlippage[]): LiveFillRow[] {
  return trades.map((row, index) => {
    const side = String(row.action || "").toLowerCase() === "sell" ? "SELL" : "BUY";
    // A stored 0.0, or a price whose verdict does not vouch for it, is not a price (#124, G22).
    const signalPrice = signalPriceIsUsable(row.theoretical_price) ? row.theoretical_price : null;
    const fillPrice = fillPriceIsUsable(row) ? row.actual_price : null;
    const reason =
      row.exit_reason ||
      stringifyUnknownValue(row.signal_metadata?.exit_reason ?? row.signal_metadata?.reason).trim();
    return {
      id: row.execution_id || row.signal_id || `${row.symbol}-${row.execution_time}-${index}`,
      time: row.execution_timestamp || row.signal_timestamp || "",
      symbol: row.symbol,
      side,
      size:
        typeof row.filled_qty === "number" && Number.isFinite(row.filled_qty)
          ? row.filled_qty
          : null,
      signalPrice,
      fillPrice,
      slippageBps:
        signalPrice === null || fillPrice === null
          ? null
          : (((fillPrice - signalPrice) * (side === "SELL" ? -1 : 1)) / signalPrice) * 10_000,
      commission: row.commission ?? null,
      reason: reason || null,
    };
  });
}
