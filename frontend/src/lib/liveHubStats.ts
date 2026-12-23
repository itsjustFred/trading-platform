import { liveWinRateToPoints } from "../api/metricScale.ts";
import type {
  LiveAccountStats,
  LiveBalanceRecord,
  LiveTradeSlippage,
} from "../api/types.ts";
import { incompleteReasonFor } from "./liveDetailStats.ts";
import { summarizeFillRealizedPnl } from "./livePositionMath.ts";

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
  // #784: an unknown pip value nulls the money figures but NOT the win/loss
  // counts - a positive scale cannot flip a round trip's sign, so the counts
  // stay measured and only `pnl_complete === false` (an unpriced fill) makes
  // them incomplete.
  const countsIncomplete = stats.pnl_complete === false;
  const pnlIncomplete = countsIncomplete || stats.total_pnl === null;
  const tradesCount = countsIncomplete
    ? Number.NaN
    : asFiniteNumber(stats.total_trades, Number.NaN);
  // Win rate is as incomplete as the PnL it is counted from: NaN, shown as "incomplete".
  const winRate = countsIncomplete
    ? Number.NaN
    : (liveWinRateToPoints(stats.win_rate) ?? Number.NaN);
  // An incomplete server result is unknown (NaN, shown as "incomplete"), never 0 (#124).
  const totalPnl = pnlIncomplete ? Number.NaN : asFiniteNumber(stats.total_pnl, Number.NaN);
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

const FALLBACK_STAT_KEYS = ["total_trades", "win_rate", "total_pnl"] as const;

/**
 * Fallback when the stats endpoint is unavailable, from the trade list.
 * `trades` is null when they could not be loaded either: every stat is then unknown.
 */
export function buildLiveHubFallbackStats(
  balances: LiveBalanceRecord[],
  trades: LiveTradeSlippage[] | null,
  openPositions: number | null,
): LiveHubAccountStats {
  const sparkline = balances
    .map((item) => Number(item.equity ?? Number.NaN))
    .filter((value) => Number.isFinite(value));
  if (trades === null) {
    return {
      tradesCount: Number.NaN,
      winRate: Number.NaN,
      totalPnl: Number.NaN,
      currentEquity: Number.NaN,
      openPositions,
      sparkline,
      missingReasons: Object.fromEntries(
        FALLBACK_STAT_KEYS.map((key) => [key, "stats and trades could not be loaded"]),
      ),
    };
  }

  // #799: the server already computed each closing fill's realized PnL, so
  // the fallback counts closed round trips rather than fills.
  const realized = summarizeFillRealizedPnl(trades);
  const reason = incompleteReasonFor(realized);
  const decided = realized.winningTrades + realized.losingTrades;
  // NaN > 0 is false: an incomplete result has no win rate either.
  const winRate = decided > 0 ? (realized.winningTrades / decided) * 100 : Number.NaN;
  const missingReasons: Record<string, string> = {};
  if (!realized.complete) {
    const incomplete = reason ?? "some fills have an unknown price";
    for (const key of FALLBACK_STAT_KEYS) missingReasons[key] = incomplete;
  } else {
    if (decided === 0) missingReasons.win_rate = "no closed round trips";
    if (!realized.pipComplete) {
      missingReasons.total_pnl = reason ?? "a closing fill has no stored pip value";
    }
  }

  return {
    tradesCount: decided,
    winRate,
    totalPnl: realized.totalPnl,
    currentEquity: Number.NaN,
    openPositions,
    sparkline,
    missingReasons,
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
