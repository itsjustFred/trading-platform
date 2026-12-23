/**
 * Row model of the live fill tables (account page and live viewer).
 *
 * `/live/trades/{id}` returns one row per fill, not one per closed trade: the
 * signal's price and the price the broker filled it at. The difference is
 * slippage, not a P&L, and an entry fill is not an exit. The P&L is the one the
 * server computed for the round trip a fill closed (#799); `signal_metadata.pnl`
 * has an unknown unit and is never shown. A broker-side close has no signal price.
 */
import type { LiveTradeSlippage } from "../api/types.ts";
import {
  fillPriceIsUsable,
  fillRealizedPnl,
  fillSlippagePnl,
  pnlUnknownReasonLabel,
  signalPriceIsUsable,
} from "./livePositionMath.ts";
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
  /** The same slippage as money in the account currency; positive is in our favour. */
  slippagePnl: number | null;
  /** Realized P&L of the round trip this fill closed; null on an opening fill or when unknown. */
  pnl: number | null;
  /** What is missing when the P&L of a closing fill is unknown. */
  pnlMissingReason: string | null;
  /** null: the fee is not known yet. */
  commission: number | null;
  reason: string | null;
}

export function toLiveFillRows(
  trades: readonly LiveTradeSlippage[],
  pipValueRequired: boolean,
): LiveFillRow[] {
  return trades.map((row, index) => {
    const side = String(row.action || "").toLowerCase() === "sell" ? "SELL" : "BUY";
    // A stored 0.0, or a price whose verdict does not vouch for it, is not a price (#124, G22).
    const signalPrice = signalPriceIsUsable(row.theoretical_price) ? row.theoretical_price : null;
    const fillPrice = fillPriceIsUsable(row) ? row.actual_price : null;
    const metadata = row.signal_metadata ?? {};
    const reason =
      row.exit_reason ||
      stringifyUnknownValue(
        metadata.exit_reason ?? metadata.reason ?? metadata.broker_close_reason,
      ).trim();
    const realized = fillRealizedPnl(row);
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
      slippagePnl: fillSlippagePnl(row, pipValueRequired),
      pnl: realized.pnl,
      pnlMissingReason:
        realized.unknownReason === null ? null : pnlUnknownReasonLabel(realized.unknownReason),
      commission: row.commission ?? null,
      reason: reason || null,
    };
  });
}
