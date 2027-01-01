import { useQuery, useQueryClient } from "@tanstack/react-query";

import {
  getLiveAccounts,
  getLiveBalanceCurve,
  getLiveDeployments,
  getLiveStats,
  getLiveTrades,
} from "../../api/client";
import type { LiveAccountStats, LiveTradeSlippage } from "../../api/types";
import { extendBalanceHistory, type LiveBalanceHistory } from "../../lib/liveDetailEquity";

export const LIVE_DETAIL_POLL_MS = 30_000;

export interface LiveDetailData {
  /** Newest first. */
  trades: LiveTradeSlippage[];
  /** #784: whether a fill without a stored pip value has unknown money. */
  pipValueRequired: boolean;
  deploymentIds: string[];
  /** null when the stats endpoint is not available. */
  stats: LiveAccountStats | null;
}

/** Fills and stats for one account. */
async function loadLiveDetail(accountId: string): Promise<LiveDetailData> {
  const [tradesPayload, stats] = await Promise.all([
    getLiveTrades(accountId),
    getLiveStats(accountId).catch(() => null),
  ]);
  return {
    trades: [...tradesPayload.trades].sort((a, b) => b.execution_time - a.execution_time),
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

/**
 * Every balance snapshot of one account. The history can run to six figures of
 * rows, so it is read once and then only extended by the new ones.
 */
export function useLiveBalanceHistory(accountId: string) {
  const queryClient = useQueryClient();
  const queryKey = ["live-balance-history", accountId];
  return useQuery({
    queryKey,
    queryFn: async () => {
      const known = queryClient.getQueryData<LiveBalanceHistory>(queryKey);
      return extendBalanceHistory(known, await getLiveBalanceCurve(accountId, known?.cursor ?? null));
    },
    enabled: Boolean(accountId),
    retry: false,
    refetchInterval: LIVE_DETAIL_POLL_MS,
    // extendBalanceHistory keeps the reference itself; comparing every row would be slow.
    structuralSharing: false,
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
