import { useQueries, useQueryClient } from "@tanstack/react-query";

import { getLiveDeploymentStats } from "../../api/client";
import type { LiveDeploymentConfig, LiveDeploymentStatsResponse } from "../../api/types";
import { createSerialQueue, type DeploymentStatsLookup } from "../../lib/liveDeploymentStats";

const DEPLOYMENT_STATS_POLL_MS = 60_000;

/** A read that takes longer than the poll interval has failed. */
const inSequence = createSerialQueue(DEPLOYMENT_STATS_POLL_MS);

/**
 * Realized figures and last signal of `deployments`, one request per account. They load
 * apart from the deployment list, so a slow or failed read leaves the rows and their
 * controls untouched.
 */
export function useLiveDeploymentStats(
  deployments: readonly Pick<LiveDeploymentConfig, "id" | "account_id">[],
): DeploymentStatsLookup {
  const queryClient = useQueryClient();
  const accountIds = [...new Set(deployments.map((deployment) => deployment.account_id))];
  const queries = useQueries({
    queries: accountIds.map((accountId) => ({
      // With the deployments in the key, a new one is read at once, not at the next poll.
      queryKey: ["live-deployment-stats", accountId, deploymentIdsOf(deployments, accountId)],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        inSequence((limited) => getLiveDeploymentStats(accountId, limited), signal),
      // The other rows keep their figures until that answer is there.
      placeholderData: () =>
        queryClient
          .getQueryCache()
          .findAll({ queryKey: ["live-deployment-stats", accountId] })
          .sort((a, b) => b.state.dataUpdatedAt - a.state.dataUpdatedAt)[0]?.state.data as
          | LiveDeploymentStatsResponse
          | undefined,
      retry: false,
      refetchInterval: DEPLOYMENT_STATS_POLL_MS,
      staleTime: DEPLOYMENT_STATS_POLL_MS,
    })),
  });
  return (deployment) => {
    const query = queries[accountIds.indexOf(deployment.account_id)];
    // A failed refresh reads as unknown: older figures would pass for current ones.
    if (query?.isError) return { status: "error" };
    const stats = query?.data?.deployments.find((item) => item.deployment_id === deployment.id);
    // A deployment newer than the last answer is still to be read.
    return stats ? { status: "ready", stats } : { status: "loading" };
  };
}

function deploymentIdsOf(
  deployments: readonly Pick<LiveDeploymentConfig, "id" | "account_id">[],
  accountId: string,
): string[] {
  return deployments
    .filter((deployment) => deployment.account_id === accountId)
    .map((deployment) => deployment.id)
    .sort((left, right) => left.localeCompare(right));
}
