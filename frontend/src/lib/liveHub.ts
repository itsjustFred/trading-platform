import type {
  LiveAccount,
  LiveDashboardResponse,
  LiveDeploymentConfig,
  LiveDeploymentStatus,
} from "../api/types.ts";
import { liveAccountLabel } from "./liveAccount.ts";
import { statusTone, type Tone } from "../ui/tone.ts";

/**
 * Pure logic behind the Live Hub deployments table: URL filter state, the
 * "Problems" summary and the status a row shows. Kept free of React so the
 * rules that decide what an operator sees about a live deployment are tested.
 */

export const DEPLOYMENT_STATUSES: readonly LiveDeploymentStatus[] = [
  "ACTIVE",
  "PAUSED",
  "STOPPED",
];

export type DeploymentStatusFilter = LiveDeploymentStatus | "all";

export type DeploymentFilters = {
  status: DeploymentStatusFilter;
  /** An account id, or `"all"`. */
  accountId: string;
  search: string;
};

export const ALL_ACCOUNTS = "all";

export const DEFAULT_DEPLOYMENT_FILTERS: DeploymentFilters = {
  status: "all",
  accountId: ALL_ACCOUNTS,
  search: "",
};

/** Filter state from the URL (`?status=&account=&q=`); unknown values fall back to "all". */
export function parseDeploymentFilters(params: URLSearchParams): DeploymentFilters {
  const rawStatus = (params.get("status") ?? "").trim().toUpperCase();
  const status = DEPLOYMENT_STATUSES.find((entry) => entry === rawStatus) ?? "all";
  return {
    status,
    accountId: (params.get("account") ?? "").trim() || ALL_ACCOUNTS,
    search: (params.get("q") ?? "").trim(),
  };
}

/** Inverse of {@link parseDeploymentFilters}: defaults are left out of the URL. */
export function serializeDeploymentFilters(filters: DeploymentFilters): Record<string, string> {
  const params: Record<string, string> = {};
  if (filters.status !== "all") params.status = filters.status;
  if (filters.accountId !== ALL_ACCOUNTS) params.account = filters.accountId;
  if (filters.search) params.q = filters.search;
  return params;
}

export type DeploymentProblem = {
  key: "entries_halted" | "conflict_halt" | "broker_conflict";
  tone: Tone;
  detail: string;
};

/**
 * Halts and conflicts the payload reports for one deployment. A STOPPING row is
 * shown by its status instead (see {@link deploymentDisplayStatus}). An empty
 * list means the payload reports no halt or conflict; it says nothing about
 * stats or signals, which the payload does not carry per deployment.
 */
export function deploymentProblems(
  deployment: Pick<
    LiveDeploymentConfig,
    | "status"
    | "exposure_may_be_open"
    | "entries_halted"
    | "entries_halted_at"
    | "entries_halted_by"
    | "broker_order_conflicts"
    | "broker_order_conflicts_truncated"
    | "halted_for_broker_order_conflict"
  >,
): DeploymentProblem[] {
  const problems: DeploymentProblem[] = [];
  if (deployment.entries_halted) {
    const by = deployment.entries_halted_by ? ` by ${deployment.entries_halted_by}` : "";
    const at = deployment.entries_halted_at ? ` at ${deployment.entries_halted_at}` : "";
    problems.push({
      key: "entries_halted",
      tone: "danger",
      detail: `Broker reconciliation halted new entries${by}${at}. Exits and in-flight orders continue.`,
    });
  }
  const conflictCount = deployment.broker_order_conflicts?.length ?? 0;
  const conflictText = deployment.broker_order_conflicts_truncated
    ? `${conflictCount}+ unresolved broker order id conflicts`
    : `${conflictCount} unresolved broker order id conflict(s)`;
  if (deployment.halted_for_broker_order_conflict) {
    problems.push({
      key: "conflict_halt",
      tone: "danger",
      detail: `${conflictText}. The pause is caused by the conflict, not set by an operator. Resolve the conflict before resuming.`,
    });
  } else if (conflictCount > 0 || deployment.broker_order_conflicts_truncated) {
    problems.push({
      key: "broker_conflict",
      tone: "warning",
      detail: `${conflictText}: a broker order may exist that the ledger does not track.`,
    });
  }
  return problems;
}

/**
 * Status a row shows. A STOPPED deployment without an enforcement stamp reads
 * STOPPING: the stop is a request until the daemon confirms the sweep.
 */
export function deploymentDisplayStatus(
  deployment: Pick<LiveDeploymentConfig, "status" | "exposure_may_be_open">,
): { label: string; tone: Tone; title?: string } {
  if (deployment.status === "STOPPED" && deployment.exposure_may_be_open) {
    return {
      label: "STOPPING",
      tone: "warning",
      title: "The daemon has not confirmed a complete cancel-and-flatten yet, so positions may still be open at the broker.",
    };
  }
  return { label: deployment.status, tone: statusTone(deployment.status) };
}

export type DeploymentCounts = { total: number; active: number };

export function countDeployments(
  deployments: readonly Pick<LiveDeploymentConfig, "status">[],
): DeploymentCounts {
  return {
    total: deployments.length,
    active: deployments.filter((deployment) => deployment.status === "ACTIVE").length,
  };
}

/** Deployments matching the status, account and free-text filters (all AND-ed). */
export function filterDeployments<
  T extends Pick<LiveDeploymentConfig, "status" | "account_id" | "strategy_name" | "symbols" | "timeframe">,
>(deployments: readonly T[], filters: DeploymentFilters, accounts: readonly LiveAccount[]): T[] {
  const needle = filters.search.toLowerCase();
  const labelByAccount = new Map(accounts.map((account) => [account.id, liveAccountLabel(account)]));
  return deployments.filter((deployment) => {
    if (filters.status !== "all" && deployment.status !== filters.status) {
      return false;
    }
    if (filters.accountId !== ALL_ACCOUNTS && deployment.account_id !== filters.accountId) {
      return false;
    }
    if (!needle) {
      return true;
    }
    const haystack = [
      deployment.strategy_name,
      deployment.symbols.join(" "),
      deployment.timeframe,
      labelByAccount.get(deployment.account_id) ?? "",
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(needle);
  });
}

export type DeploymentCountsByAccount = Record<string, { total: number; active: number }>;

/** Deployment and active counts per account id, for the account cards. */
export function deploymentCountsByAccount(
  deployments: readonly Pick<LiveDeploymentConfig, "account_id" | "status">[],
): DeploymentCountsByAccount {
  const counts: DeploymentCountsByAccount = {};
  for (const deployment of deployments) {
    const current = counts[deployment.account_id] ?? { total: 0, active: 0 };
    current.total += 1;
    if (deployment.status === "ACTIVE") current.active += 1;
    counts[deployment.account_id] = current;
  }
  return counts;
}

/** Share of the active strategies' capital, from the dashboard; "—" when any is unknown. */
export function capitalAllocationLabel(
  dashboard: Pick<LiveDashboardResponse, "active_strategies"> | null,
): string {
  const strategies = dashboard?.active_strategies ?? [];
  if (!strategies.length) return "0%";
  if (strategies.some((strategy) => strategy.capital_allocation == null)) return "—";
  const total = strategies.reduce(
    (sum, strategy) => sum + (strategy.capital_allocation ?? 0),
    0,
  );
  return `${Math.round(total * 100)}%`;
}
