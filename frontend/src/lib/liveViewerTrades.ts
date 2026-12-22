import type { LivePosition, LiveTradeSlippage } from "../api/types.ts";
import {
  fillPriceIsUsable,
  fillRealizedPnl,
  fillSlippagePnl,
  pnlUnknownReasonLabel,
  signalPriceIsUsable,
  type PnlUnknownReason,
} from "./livePositionMath.ts";
import { stringifyUnknownValue } from "./unknownValue.ts";

export type ViewerTrade = {
  id: string;
  signalId: string;
  symbol: string;
  side: "BUY" | "SELL";
  /** null when the broker did not state a usable fill size (G22). */
  size: number | null;
  /** null when the stored theoretical price is not a usable price (G22). */
  entry: number | null;
  exit: number | null;
  pnl: number | null;
  /** Why the server could not compute the realized PnL, if it could not. */
  pnlUnknownReason: PnlUnknownReason | null;
  /** Human label for `pnlUnknownReason`, for the tooltip. */
  pnlMissingReason: string | null;
  /** Slippage vs signal price in account currency; positive is in our favour. */
  slippage: number | null;
  /** A close the broker made (#144), which also appears in the signal log. */
  isBrokerClose: boolean;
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

/**
 * A broker-side close already has a signal marker (#144), so its trade row
 * adds an exit marker only when that signal marker is not on the chart (#799).
 */
export function needsExitMarker(
  trade: Pick<ViewerTrade, "isBrokerClose" | "signalId">,
  markedSignalIds: ReadonlySet<string>,
): boolean {
  return !(trade.isBrokerClose && markedSignalIds.has(trade.signalId));
}

/**
 * Broker-close signals that closed in several fills. All of them share one
 * signal, whose single marker cannot show each time and price, so the fills
 * get their own exit markers and the signal marker is left out (#799). A fill
 * without a price has no exit marker, so then the shared marker stays.
 */
export function brokerClosesMarkedPerFill(
  trades: readonly Pick<ViewerTrade, "isBrokerClose" | "signalId" | "exit">[],
): Set<string> {
  const fills = new Map<string, { count: number; allPriced: boolean }>();
  for (const trade of trades) {
    if (!trade.isBrokerClose) continue;
    const seen = fills.get(trade.signalId) ?? { count: 0, allPriced: true };
    fills.set(trade.signalId, {
      count: seen.count + 1,
      allPriced: seen.allPriced && trade.exit !== null,
    });
  }
  return new Set(
    [...fills]
      .filter(([, { count, allPriced }]) => count > 1 && allPriced)
      .map(([signalId]) => signalId),
  );
}

export function toTradeHistoryRows(
  rows: LiveTradeSlippage[],
  pipValueRequired: boolean,
): ViewerTrade[] {
  return rows.map((row) => {
    const entryUsable = signalPriceIsUsable(row.theoretical_price);
    const exitUsable = fillPriceIsUsable(row);
    const sizeUsable =
      row.filled_qty !== null && Number.isFinite(row.filled_qty);
    const side = String(row.action || "").toLowerCase() === "sell" ? "SELL" : "BUY";
    // #799: the realized PnL of the round trip is computed once on the server
    // and carried by the closing fill; an opening fill has none, never 0.
    const realized = fillRealizedPnl(row);
    const metadata = row.signal_metadata ?? {};
    return {
      id: `${row.execution_id || row.signal_id}`,
      signalId: row.signal_id,
      symbol: row.symbol,
      side,
      size: sizeUsable ? asFinite(row.filled_qty, 0) : null,
      entry: entryUsable ? asFinite(row.theoretical_price, 0) : null,
      exit: exitUsable ? asFinite(row.actual_price, 0) : null,
      pnl: realized.pnl,
      pnlUnknownReason: realized.unknownReason,
      pnlMissingReason:
        realized.unknownReason === null
          ? null
          : pnlUnknownReasonLabel(realized.unknownReason),
      slippage: fillSlippagePnl(row, pipValueRequired),
      isBrokerClose: metadata.broker_side_close === true,
      exitReason:
        row.exit_reason ||
        stringifyUnknownValue(
          metadata.exit_reason ?? metadata.broker_close_reason,
        ),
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

/** Human label for the reasons that made a realized PnL unknown, for tooltip text. */
export function unknownReasonLabel(reasons: readonly PnlUnknownReason[]): string {
  const named = reasons.map((reason) => pnlUnknownReasonLabel(reason));
  if (named.length <= 1) return named[0] ?? "fill price";
  return `${named.slice(0, -1).join(", ")} or ${named.at(-1)}`;
}

/**
 * The closed-trade P&L reduction the header performs: one unknown closing
 * fill makes the whole total unknown rather than a smaller, wrong-looking
 * number (#124, G22). Opening fills carry neither PnL nor an unknown reason
 * and do not affect the total (#799).
 */
export function closedTradePnlSummary(
  rows: readonly {
    pnl: number | null;
    pnlUnknownReason?: PnlUnknownReason | null;
  }[],
): {
  total: number | null;
  unknownCount: number;
  unknownReasons: PnlUnknownReason[];
} {
  const unknownReasons: PnlUnknownReason[] = [];
  let unknownCount = 0;
  for (const row of rows) {
    if (row.pnl !== null) continue;
    const reason = row.pnlUnknownReason ?? null;
    if (reason === null) continue;
    unknownCount += 1;
    if (!unknownReasons.includes(reason)) unknownReasons.push(reason);
  }
  if (unknownCount > 0) return { total: null, unknownCount, unknownReasons };
  return {
    total: rows.reduce((sum, row) => sum + asFinite(row.pnl, 0), 0),
    unknownCount,
    unknownReasons,
  };
}
