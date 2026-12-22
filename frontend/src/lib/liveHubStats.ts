/** The Live Hub card's stats when the server's stats endpoint is unavailable. */
import type { LiveBalanceRecord, LiveTradeSlippage } from "../api/types.ts";
import { incompleteReasonFor } from "./liveDetailStats.ts";
import { calculateRealizedTradeStats } from "./livePositionMath.ts";

export type LiveHubAccountStats = {
  tradesCount: number;
  winRate: number;
  totalPnl: number;
  sparkline: number[];
  openPositions: number | null;
  /** Why each NaN stat is missing, keyed by payload field name (G22). */
  missingReasons?: Record<string, string>;
};

const FALLBACK_STAT_KEYS = ["total_trades", "win_rate", "total_pnl"] as const;

/** `trades` is null when they could not be loaded either: every stat is then unknown. */
export function buildLiveHubFallbackStats(
  balances: LiveBalanceRecord[],
  trades: LiveTradeSlippage[] | null,
  openPositions: number | null,
  pipValueRequired: boolean,
): LiveHubAccountStats {
  const sparkline = balances
    .map((item) => Number(item.equity ?? Number.NaN))
    .filter((value) => Number.isFinite(value));
  if (trades === null) {
    return {
      tradesCount: Number.NaN,
      winRate: Number.NaN,
      totalPnl: Number.NaN,
      openPositions,
      sparkline,
      missingReasons: Object.fromEntries(
        FALLBACK_STAT_KEYS.map((key) => [key, "stats and trades could not be loaded"]),
      ),
    };
  }

  const tradesCount = trades.length;
  const realized = calculateRealizedTradeStats(trades, { pipValueRequired });
  const winRate = tradesCount > 0 ? (realized.winningTrades / tradesCount) * 100 : 0;
  const reason = incompleteReasonFor(realized);
  // A missing pip value leaves the win/loss counts measured; an unpriced fill does not.
  const unknownKeys = realized.complete ? ["total_pnl"] : ["total_pnl", "win_rate"];

  return {
    tradesCount,
    winRate,
    totalPnl: realized.totalPnl,
    openPositions,
    sparkline,
    missingReasons:
      reason === null ? {} : Object.fromEntries(unknownKeys.map((key) => [key, reason])),
  };
}
