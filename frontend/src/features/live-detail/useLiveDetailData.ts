import { useQuery } from "@tanstack/react-query";

import {
  getLiveAccounts,
  getLiveBalances,
  getLiveDeployments,
  getLiveStats,
  getLiveTrades,
} from "../../api/client";
import type {
  LiveBalanceRecord,
  LiveTradeSlippage,
} from "../../api/types";
import {
  buildFallbackLiveDetailStats,
  normalizeLiveDetailStats,
  type LiveDetailStats,
} from "../../lib/liveDetailStats";

export const LIVE_DETAIL_POLL_MS = 30_000;

export interface LiveDetailData {
  balances: LiveBalanceRecord[];
  /** Newest first. */
  trades: LiveTradeSlippage[];
  /** #784: whether a fill without a stored pip value has unknown money. */
  pipValueRequired: boolean;
  deploymentIds: string[];
  stats: LiveDetailStats;
}

/**
 * Balances, fills and stats for one account. When the stats endpoint is not
 * available the figures are walked client-side from balances and fills.
 */
async function loadLiveDetail(accountId: string): Promise<LiveDetailData> {
  const [balancesPayload, tradesPayload] = await Promise.all([
    getLiveBalances(accountId),
    getLiveTrades(accountId),
  ]);
  const sortedTrades = [...tradesPayload.trades].sort(
    (a, b) => b.execution_time - a.execution_time,
  );
  let stats: LiveDetailStats;
  try {
    const statsPayload = await getLiveStats(accountId);
    stats = normalizeLiveDetailStats(statsPayload, balancesPayload.series, sortedTrades);
  } catch {
    stats = buildFallbackLiveDetailStats(balancesPayload.series, sortedTrades);
  }
  return {
    balances: balancesPayload.series,
    trades: sortedTrades,
    pipValueRequired: tradesPayload.pip_value_required !== false,
    deploymentIds: tradesPayload.deployment_ids,
    stats,
  };
}

export function useLiveDetailData(accountId: string) {
  return useQuery({
    queryKey: ["live-detail", accountId],
    queryFn: () => loadLiveDetail(accountId),
    enabled: Boolean(accountId),
    retry: false,
    refetchInterval: LIVE_DETAIL_POLL_MS,
  });
}

/** Shares the `live-accounts` cache entry with the hub and viewer. */
export function useLiveAccountList() {
  return useQuery({
    queryKey: ["live-accounts"],
    queryFn: getLiveAccounts,
    retry: false,
  });
}

/** Shares the `live-deployments` cache entry with the hub and viewer. */
export function useLiveDeploymentList() {
  return useQuery({
    queryKey: ["live-deployments"],
    queryFn: getLiveDeployments,
    retry: false,
  });
}
