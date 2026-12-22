/** The Live Hub card's stats when the server's stats endpoint is unavailable. */
import type { LiveBalanceRecord, LiveTradeSlippage } from "../api/types.ts";
import { incompleteReasonFor } from "./liveDetailStats.ts";
import { summarizeFillRealizedPnl } from "./livePositionMath.ts";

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

  // #799: the server already computed each closing fill's realized PnL, so
  // the fallback counts closed round trips rather than fills.
  const realized = summarizeFillRealizedPnl(trades);
  const reason = incompleteReasonFor(realized);
  const decided = realized.winningTrades + realized.losingTrades;
  const hasClosedRoundTrips = realized.complete && Number.isFinite(decided) && decided > 0;
  const winRate = hasClosedRoundTrips
    ? (realized.winningTrades / decided) * 100
    : Number.NaN;
  const missingReasons: Record<string, string> = {};
  if (!realized.complete) {
    const incomplete = reason ?? "some fills have an unknown price";
    for (const key of FALLBACK_STAT_KEYS) missingReasons[key] = incomplete;
  } else {
    if (!hasClosedRoundTrips) missingReasons.win_rate = "no closed round trips";
    if (!realized.pipComplete) {
      missingReasons.total_pnl = reason ?? "a closing fill has no stored pip value";
    }
  }

  return {
    tradesCount: realized.closedTrades,
    winRate,
    totalPnl: realized.totalPnl,
    openPositions,
    sparkline,
    missingReasons,
  };
}
