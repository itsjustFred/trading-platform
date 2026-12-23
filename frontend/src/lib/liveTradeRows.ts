import type { LiveTradeSlippage } from "../api/types.ts";
import type { TradeTableRow } from "../components/TradeTable.tsx";
import {
  fillPriceIsUsable,
  fillRealizedPnl,
  fillSlippagePnl,
  pnlUnknownReasonLabel,
  signalPriceIsUsable,
} from "./livePositionMath.ts";
import { stringifyUnknownValue } from "./unknownValue.ts";

function asFinite(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return numeric;
  }
  return fallback;
}

function stringifyUnknownMetadata(value: unknown): string {
  return stringifyUnknownValue(value).trim();
}

/**
 * Live Detail trade rows (#799): the P&L column shows the server-computed
 * realized PnL of the round trip each fill closed, slippage has its own
 * column, and `signal_metadata.pnl` (unknown unit) is never shown as PnL.
 */
export function buildLiveDetailTradeRows(
  rows: readonly LiveTradeSlippage[],
  pipValueRequired: boolean,
): TradeTableRow[] {
  return rows.map((row, index) => {
    const metadata = (row.signal_metadata ?? {}) as Record<string, unknown>;
    const realized = fillRealizedPnl(row);
    const durationFromMeta = stringifyUnknownMetadata(
      metadata.duration ?? metadata.holding_time ?? metadata.bars_held,
    );
    return {
      id: row.execution_id || row.signal_id || `${row.symbol}-${row.execution_time}-${index}`,
      time: row.execution_timestamp || row.signal_timestamp || "",
      symbol: row.symbol,
      side: String(row.action || "").toUpperCase() || "BUY",
      size: Number.isFinite(row.position_size) ? row.position_size : row.filled_qty,
      entryPrice: signalPriceIsUsable(row.theoretical_price)
        ? asFinite(row.theoretical_price, 0)
        : null,
      exitPrice: fillPriceIsUsable(row) ? asFinite(row.actual_price, 0) : null,
      pnl: realized.pnl,
      pnlMissingReason:
        realized.unknownReason === null
          ? null
          : pnlUnknownReasonLabel(realized.unknownReason),
      // A round trip's P&L percent is not computed by the server; the signal
      // metadata percentage has an unknown unit and is not shown (#799).
      pnlPct: null,
      slippage: fillSlippagePnl(row, pipValueRequired),
      exitReason:
        row.exit_reason ||
        stringifyUnknownMetadata(
          metadata.exit_reason ??
            metadata.reason ??
            metadata.broker_close_reason,
        ),
      duration: durationFromMeta || null,
    };
  });
}
