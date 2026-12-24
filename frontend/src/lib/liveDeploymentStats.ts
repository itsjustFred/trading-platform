import { liveWinRateToPoints } from "../api/metricScale.ts";
import type { LiveDeploymentConfig, LiveDeploymentStats } from "../api/types.ts";
import { metricValue, missingReasonFor, type MetricValue } from "./metricValue.ts";

/** What is known about one deployment's figures right now. */
export type DeploymentStatsState =
  | { status: "loading" }
  | { status: "error" }
  | { status: "ready"; stats: LiveDeploymentStats };

export type DeploymentStatsLookup = (
  deployment: Pick<LiveDeploymentConfig, "id" | "account_id">,
) => DeploymentStatsState;

export type DeploymentFigures = {
  totalPnl: MetricValue;
  totalTrades: MetricValue;
  /** Percent points. */
  winRate: MetricValue;
  lastSignalAt: string | null;
  lastSignalRefused: boolean;
  lastSignalMissingReason: string;
};

/** The figures of one row; without an answer all are unknown and say why, never 0. */
export function deploymentFigures(state: DeploymentStatsState): DeploymentFigures {
  const stats = state.status === "ready" ? state.stats : null;
  const noAnswer =
    state.status === "loading" ? "loading…" : "deployment stats could not be loaded";
  const reason = (key: string) =>
    stats ? missingReasonFor(stats.missing_reasons, key) : noAnswer;
  return {
    totalPnl: metricValue(stats?.total_pnl, reason("total_pnl")),
    totalTrades: metricValue(stats?.total_trades, reason("total_trades")),
    winRate: metricValue(liveWinRateToPoints(stats?.win_rate), reason("win_rate")),
    lastSignalAt: stats?.last_signal_at ?? null,
    lastSignalRefused: stats?.last_signal_refused === true,
    lastSignalMissingReason: reason("last_signal_at") ?? "no signal recorded yet",
  };
}

/**
 * Runs tasks one after the other. A browser opens at most six HTTP/1.1 connections per
 * host: one stats read per account at once would make a Stop request wait behind them.
 *
 * A task gets a signal that aborts after `timeoutMs` or with `cancelled`, so a hung read
 * cannot hold up the ones behind it.
 */
export function createSerialQueue(timeoutMs: number) {
  let last: Promise<unknown> = Promise.resolve();
  return <T>(task: (signal: AbortSignal) => Promise<T>, cancelled: AbortSignal): Promise<T> => {
    const result = last.then(() => {
      cancelled.throwIfAborted();
      return task(AbortSignal.any([cancelled, AbortSignal.timeout(timeoutMs)]));
    });
    last = result.catch(() => undefined);
    return result;
  };
}
