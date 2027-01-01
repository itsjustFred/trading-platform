/**
 * Live account stats normalization: converts the `live_account_stats`
 * payload (or a client-side fallback over balances + trades) into the
 * `LiveDetailStats` card shape. Unknown stays unknown — every field is a
 * `MetricValue` so a stat the server cannot measure renders "—" with a
 * reason instead of a fabricated zero (G22).
 */
import {
  liveWinRateToPoints,
  requireMetricScale,
  toPercentPoints,
} from "../api/metricScale.ts";
import type {
  LiveAccountStats,
  LiveTradeSlippage,
} from "../api/types.ts";
import {
  summarizeFillRealizedPnl,
  type RealizedTradeStats,
} from "./livePositionMath.ts";
import {
  metricValue,
  missingMetric,
  missingReasonFor,
  type MetricValue,
} from "./metricValue.ts";

/** What the figures need of a balance snapshot. */
export type LiveBalanceValues = { balance: number | null; equity: number | null };

export type LiveDetailStats = {
  totalTrades: MetricValue;
  winningTrades: MetricValue;
  losingTrades: MetricValue;
  winRate: MetricValue;
  /** Gross realized PnL before commissions. */
  totalPnl: MetricValue;
  /** Net PnL after the closed round trips' commissions. */
  netPnl: MetricValue;
  /** Max drawdown in percent points (the payload's declared scale). */
  maxDrawdown: MetricValue;
  /** null when no usable balance snapshot exists — never a measured 0 (G22). */
  currentBalance: number | null;
  currentEquity: number | null;
};

/**
 * Whether the figures can only be stated with the balance history: the server
 * sent no stats, or no current balance or equity.
 */
export function needsBalanceHistory(stats: LiveAccountStats | null): boolean {
  return (
    stats === null ||
    finiteOrNull(stats.current_balance) === null ||
    finiteOrNull(stats.current_equity) === null
  );
}

export function normalizeLiveDetailStats(
  stats: LiveAccountStats,
  balances: readonly LiveBalanceValues[],
  trades: LiveTradeSlippage[],
): LiveDetailStats {
  const fallback = buildFallbackLiveDetailStats(balances, trades);
  // #784: an unknown pip value nulls the money figures but not the win/loss
  // counts - only `pnl_complete === false` (an unpriced fill) makes them
  // incomplete, because a positive pip scale cannot flip a round trip's sign.
  const countsIncomplete = stats.pnl_complete === false;
  const pnlIncomplete = countsIncomplete || stats.total_pnl === null;
  const reason = (key: string) => missingReasonFor(stats.missing_reasons, key);
  // A stat the server marks incomplete is unknown (missing), never a fallback
  // number and never a fabricated zero (#124, G22).
  const realizedMetric = (key: string, value: number | null): MetricValue =>
    pnlIncomplete ? missingMetric(reason(key)) : metricValue(value, reason(key));
  const countMetric = (key: string, value: number | null): MetricValue =>
    countsIncomplete ? missingMetric(reason(key)) : metricValue(value, reason(key));
  const netPnlComplete = stats.net_pnl_complete !== false && stats.net_pnl != null;
  return {
    totalTrades: countMetric(
      "total_trades",
      finiteOrNull(stats.total_trades),
    ),
    winningTrades: countMetric(
      "winning_trades",
      finiteOrNull(stats.winning_trades),
    ),
    losingTrades: countMetric(
      "losing_trades",
      finiteOrNull(stats.losing_trades),
    ),
    winRate: countMetric(
      "win_rate",
      countsIncomplete ? null : liveWinRateToPoints(stats.win_rate),
    ),
    // Gross realized PnL; net PnL gets its own card so commissions are not
    // silently netted into (or hidden from) the headline figure (#149).
    totalPnl: realizedMetric("total_pnl", finiteOrNull(stats.total_pnl)),
    netPnl: netPnlComplete
      ? metricValue(finiteOrNull(stats.net_pnl), reason("net_pnl"))
      : missingMetric(reason("net_pnl")),
    // The payload declares max_drawdown_pct in percent points; never guess a
    // scale from the magnitude (that turned an absolute-dollar drawdown into
    // a percent, or vice versa).
    maxDrawdown: metricValue(
      toPercentPoints(
        stats.max_drawdown_pct,
        requireMetricScale("live_account_stats", "max_drawdown_pct"),
      ),
    ),
    currentBalance: balanceOrNull(
      stats.current_balance,
      fallback.currentBalance,
    ),
    currentEquity: balanceOrNull(
      stats.current_equity,
      fallback.currentEquity,
    ),
  };
}

export function incompleteReasonFor(realized: RealizedTradeStats): string | null {
  if (!realized.complete) return `${realized.unknownFills} fill(s) are affected by an unknown price or position`;
  if (realized.pipComplete) return null;
  return `${realized.pipValueMissingFills} closing fill(s) have no stored pip value`;
}

export function buildFallbackLiveDetailStats(
  balances: readonly LiveBalanceValues[],
  trades: LiveTradeSlippage[],
): LiveDetailStats {
  // #799: the fallback reads the server-computed per-fill realized PnL and
  // counts closed round trips (a win or a loss, as the server does), not fills.
  const realized = summarizeFillRealizedPnl(trades);
  const decided = realized.winningTrades + realized.losingTrades;
  const winRate =
    decided > 0 // false for the NaN of an incomplete result
      ? (realized.winningTrades / decided) * 100
      : null;
  const latest = balances.at(-1);
  const currentBalance = latest ? finiteOrNull(latest.balance) : null;
  const currentEquity = latest ? finiteOrNull(latest.equity) : null;
  const incompleteReason = incompleteReasonFor(realized);
  const realizedMetric = (value: number): MetricValue =>
    realized.complete && realized.pipComplete
      ? metricValue(value)
      : missingMetric(incompleteReason);
  const countMetric = (value: number): MetricValue =>
    realized.complete
      ? metricValue(value)
      : missingMetric(incompleteReason);
  return {
    totalTrades: countMetric(decided),
    winningTrades: countMetric(realized.winningTrades),
    losingTrades: countMetric(realized.losingTrades),
    winRate:
      winRate !== null
        ? metricValue(winRate)
        : missingMetric(
            realized.complete ? "no closed round trips" : incompleteReason,
          ),
    totalPnl: realizedMetric(realized.totalPnl),
    // The fallback walk has no commission data at all, so net PnL is unknown
    // rather than equal to gross.
    netPnl: missingMetric("commission data is not available on this endpoint"),
    maxDrawdown: metricValue(maxDrawdownFromBalances(balances)),
    currentBalance,
    currentEquity,
  };
}

/**
 * Server value wins; the client-side fallback only fills in when the server
 * could not state the number. A null balance stays null — never a 0.
 */
function balanceOrNull(server: number | null, fallback: number | null): number | null {
  return finiteOrNull(server) ?? fallback;
}

function maxDrawdownFromBalances(balances: readonly LiveBalanceValues[]): number {
  if (balances.length < 2) {
    return 0;
  }
  let peak = asFiniteNumber(balances[0].balance, 0);
  let maxDrawdown = 0;
  for (const point of balances) {
    const balance = asFiniteNumber(point.balance, peak);
    if (balance > peak) {
      peak = balance;
      continue;
    }
    if (peak <= 0) {
      continue;
    }
    const drawdownPct = ((peak - balance) / peak) * 100;
    if (drawdownPct > maxDrawdown) {
      maxDrawdown = drawdownPct;
    }
  }
  return maxDrawdown;
}

function asFiniteNumber(value: unknown, fallback: number): number {
  const numeric = finiteOrNull(value);
  return numeric ?? fallback;
}

/** A finite number or null; unlike `asFiniteNumber` it never invents a fallback. */
function finiteOrNull(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
  }
  return null;
}
