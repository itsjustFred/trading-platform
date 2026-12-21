import { liveWinRateToPoints } from "../api/metricScale.ts";
import type {
  LiveAccountStats,
  LiveBalanceRecord,
  LiveTradeSlippage,
} from "../api/types.ts";
import { calculateRealizedTradeStats } from "./livePositionMath.ts";

/**
 * Per-account figures the Live Hub account cards show. NaN means unknown: the
 * card renders it as "incomplete" or "—", never as a measured zero (G22).
 */
export type LiveHubAccountStats = {
  tradesCount: number;
  winRate: number;
  totalPnl: number;
  currentEquity: number;
  sparkline: number[];
  openPositions: number | null;
  /** Why each NaN stat is missing, keyed by payload field name (G22). */
  missingReasons?: Record<string, string>;
};

/** Stats from the server's account stats payload (the primary source). */
export function normalizeLiveHubStats(
  stats: LiveAccountStats,
  balances: LiveBalanceRecord[],
  openPositions: number | null,
): LiveHubAccountStats {
  const pnlIncomplete = !stats.pnl_complete || stats.total_pnl === null;
  const tradesCount = pnlIncomplete
    ? Number.NaN
    : asFiniteNumber(stats.total_trades, Number.NaN);
  // Win rate is as incomplete as the PnL it is counted from: NaN, shown as "incomplete".
  const winRate = pnlIncomplete
    ? Number.NaN
    : (liveWinRateToPoints(stats.win_rate) ?? Number.NaN);
  // An incomplete server result is unknown (NaN, shown as "incomplete"), never 0 (#124).
  const totalPnl =
    stats.pnl_complete === false || stats.total_pnl === null
      ? Number.NaN
      : asFiniteNumber(stats.total_pnl, Number.NaN);
  return {
    tradesCount,
    winRate,
    totalPnl,
    currentEquity: asFiniteNumber(stats.current_equity, Number.NaN),
    openPositions,
    missingReasons: stats.missing_reasons,
    sparkline: balances
      .map((item) => asFiniteNumber(item.equity, Number.NaN))
      .filter((value) => Number.isFinite(value)),
  };
}

/**
 * Fallback when the stats endpoint is unavailable: derived from the trade list.
 * With no trades the win rate is unknown, not 0%.
 */
export function buildLiveHubFallbackStats(
  balances: LiveBalanceRecord[],
  trades: LiveTradeSlippage[],
  openPositions: number | null,
): LiveHubAccountStats {
  const tradesCount = trades.length;
  const realized = calculateRealizedTradeStats(trades);
  const winRate =
    tradesCount > 0 ? (realized.winningTrades / tradesCount) * 100 : Number.NaN;
  const sparklineSource = balances.map((item) =>
    asFiniteNumber(item.equity, Number.NaN),
  );

  return {
    tradesCount,
    winRate,
    totalPnl: realized.totalPnl,
    currentEquity: Number.NaN,
    openPositions,
    sparkline: sparklineSource.filter((value) => Number.isFinite(value)),
  };
}

export function asFiniteNumber(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) {
      return numeric;
    }
  }
  return fallback;
}

/** The card without its P&L when the backend cannot price it for this broker. */
export function withoutUnpricedPnl(
  stats: LiveHubAccountStats,
  reason: string | null,
): LiveHubAccountStats {
  if (reason === null) return stats;
  return {
    ...stats,
    totalPnl: Number.NaN,
    missingReasons: { ...stats.missingReasons, total_pnl: reason },
  };
}
