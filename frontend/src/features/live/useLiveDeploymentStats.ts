import { useQueries } from "@tanstack/react-query";

import { getLiveDeploymentStats } from "../../api/client";
import type { LiveDeploymentConfig } from "../../api/types";
import { createSerialQueue, type DeploymentStatsLookup } from "../../lib/liveDeploymentStats";

const DEPLOYMENT_STATS_POLL_MS = 60_000;

const inSequence = createSerialQueue();

/**
 * Realized figures and last signal of `deployments`, one request per account. They load
 * apart from the deployment list, so a slow or failed read leaves the rows and their
 * controls untouched.
 */
export function useLiveDeploymentStats(
  deployments: readonly Pick<LiveDeploymentConfig, "account_id">[],
): DeploymentStatsLookup {
  const accountIds = [...new Set(deployments.map((deployment) => deployment.account_id))];
  const queries = useQueries({
    queries: accountIds.map((accountId) => ({
      queryKey: ["live-deployment-stats", accountId],
      queryFn: () => inSequence(() => getLiveDeploymentStats(accountId)),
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
