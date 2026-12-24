import type { MouseEvent, ReactNode } from "react";
import { Link } from "react-router-dom";
import { Pause, Play, Plus, Square, Trash2 } from "lucide-react";

import type { LiveAccount, LiveDeploymentConfig } from "../../api/types";
import { liveAccountLabel } from "../../lib/liveAccount";
import type { DeploymentStatsLookup } from "../../lib/liveDeploymentStats";
import {
  ALL_ACCOUNTS,
  DEFAULT_DEPLOYMENT_FILTERS,
  DEPLOYMENT_STATUSES,
  deploymentDisplayStatus,
  deploymentProblems,
  filterDeployments,
  type DeploymentFilters,
  type DeploymentProblem,
} from "../../lib/liveHub";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  EmptyState,
  Input,
  Select,
  StatusBadge,
  Table,
  Td,
  Th,
  THead,
  Tr,
} from "../../ui";
import { DeploymentStatsCells, DeploymentStatsHeaders } from "./DeploymentStatsCells";

export type DeploymentAction = (
  deployment: LiveDeploymentConfig,
  event: MouseEvent<HTMLButtonElement>,
) => void;

/** Keeps the controls in view when the table is wider than the page and scrolls. */
const PINNED_RIGHT = "sticky right-0 border-l border-border/60 bg-card";

const PROBLEM_LABEL: Record<DeploymentProblem["key"], string> = {
  entries_halted: "ENTRIES HALTED",
  conflict_halt: "HALTED BY CONFLICT",
  broker_conflict: "BROKER CONFLICT",
};

export function DeploymentsTable({
  deployments,
  accounts,
  statsOf,
  filters,
  busyIds,
  onFiltersChange,
  onPlay,
  onPause,
  onStop,
  onDelete,
}: {
  deployments: LiveDeploymentConfig[];
  accounts: LiveAccount[];
  statsOf: DeploymentStatsLookup;
  filters: DeploymentFilters;
  busyIds: ReadonlySet<string>;
  onFiltersChange: (next: DeploymentFilters) => void;
  onPlay: DeploymentAction;
  onPause: DeploymentAction;
  onStop: DeploymentAction;
  onDelete: DeploymentAction;
}) {
  const accountLabel = (accountId: string) => {
    const account = accounts.find((entry) => entry.id === accountId);
    return account ? liveAccountLabel(account) : "Unknown account";
  };
  const visible = filterDeployments(deployments, filters, accounts);
  const filtersActive =
    filters.status !== DEFAULT_DEPLOYMENT_FILTERS.status ||
    filters.accountId !== ALL_ACCOUNTS ||
    filters.search !== "";

  return (
    <Card>
      <CardHeader
        title="Deployments"
        description={`${visible.length} of ${deployments.length} shown`}
      />
      <div className="flex flex-wrap items-end gap-2 border-b border-border px-4 py-3">
        <label className="flex min-w-[140px] flex-col gap-1 text-[11px] uppercase tracking-wider text-muted-foreground">
          Status
          <Select
            aria-label="Filter by status"
            value={filters.status}
            onChange={(event) =>
              onFiltersChange({
                ...filters,
                status: event.target.value as DeploymentFilters["status"],
              })
            }
          >
            <option value="all">All statuses</option>
            {DEPLOYMENT_STATUSES.map((status) => (
              <option key={status} value={status}>
                {status}
              </option>
            ))}
          </Select>
        </label>
        <label className="flex min-w-[180px] flex-col gap-1 text-[11px] uppercase tracking-wider text-muted-foreground">
          Account
          <Select
            aria-label="Filter by account"
            value={filters.accountId}
            onChange={(event) => onFiltersChange({ ...filters, accountId: event.target.value })}
          >
            <option value={ALL_ACCOUNTS}>All accounts</option>
            {accounts.map((account) => (
              <option key={account.id} value={account.id}>
                {liveAccountLabel(account)}
              </option>
            ))}
          </Select>
        </label>
        <label className="flex min-w-[200px] flex-1 flex-col gap-1 text-[11px] uppercase tracking-wider text-muted-foreground">
          Search
          <Input
            type="search"
            placeholder="Strategy, symbol, timeframe or account"
            value={filters.search}
            onChange={(event) => onFiltersChange({ ...filters, search: event.target.value })}
          />
        </label>
        {filtersActive && (
          <Button variant="ghost" onClick={() => onFiltersChange(DEFAULT_DEPLOYMENT_FILTERS)}>
            Clear filters
          </Button>
        )}
      </div>

      {deployments.length === 0 ? (
        <EmptyState
          title="No live deployments yet"
          description="Deploy a strategy on a broker account to start trading it."
          action={
            <ButtonLink to="/live/new" variant="primary" icon={<Plus className="h-3.5 w-3.5" />}>
              New deployment
            </ButtonLink>
          }
        />
      ) : visible.length === 0 ? (
        <EmptyState title="No deployments match these filters" />
      ) : (
        <Table>
          <THead>
            <Tr>
              <Th>Strategy</Th>
              <Th>Symbols</Th>
              <Th>TF</Th>
              <Th>Account</Th>
              <Th>Status</Th>
              <Th>Problems</Th>
              <DeploymentStatsHeaders />
              <Th align="right" className={PINNED_RIGHT}>Actions</Th>
            </Tr>
          </THead>
          <tbody>
            {visible.map((deployment) => {
              const busy = busyIds.has(deployment.id);
              const display = deploymentDisplayStatus(deployment);
              const problems = deploymentProblems(deployment);
              const entriesHaltTitle = [
                deployment.entries_halted_by ? `by ${deployment.entries_halted_by}` : "",
                deployment.entries_halted_at ? `at ${deployment.entries_halted_at}` : "",
              ]
                .filter(Boolean)
                .join(" · ");
              return (
                <Tr key={deployment.id}>
                  <Td className="font-medium">{deployment.strategy_name?.trim() || "—"}</Td>
                  <Td className="max-w-[220px] truncate text-muted-foreground" title={deployment.symbols.join(", ")}>
                    {deployment.symbols.join(", ")}
                  </Td>
                  <Td mono>{deployment.timeframe}</Td>
                  <Td>
                    <Link
                      to={`/live/${encodeURIComponent(deployment.account_id)}`}
                      className="text-primary hover:underline"
                    >
                      {accountLabel(deployment.account_id)}
                    </Link>
                  </Td>
                  <Td>
                    <div className="flex flex-wrap gap-1">
                      <StatusBadge status={display.label} tone={display.tone} title={display.title} />
                      {deployment.entries_halted && (
                        <Badge
                          tone="danger"
                          title={
                            entriesHaltTitle
                              ? `Broker reconciliation halted new entries ${entriesHaltTitle}. Exits and in-flight orders continue.`
                              : "Broker reconciliation halted new entries. Exits and in-flight orders continue."
                          }
                        >
                          ENTRIES HALTED
                        </Badge>
                      )}
                    </div>
                  </Td>
                  <Td>
                    {problems.length === 0 ? (
                      <span className="text-muted-foreground">—</span>
                    ) : (
                      <div className="flex flex-wrap gap-1">
                        {problems
                          .filter((problem) => problem.key !== "entries_halted")
                          .map((problem) => (
                            <Badge key={problem.key} tone={problem.tone} title={problem.detail}>
                              {PROBLEM_LABEL[problem.key]}
                            </Badge>
                          ))}
                      </div>
                    )}
                  </Td>
                  <DeploymentStatsCells state={statsOf(deployment)} />
                  <Td align="right" className={PINNED_RIGHT}>
                    <div className="flex items-center justify-end gap-1">
                      {deployment.status === "PAUSED" && deployment.signal_source !== "discord" && (
                        <IconAction
                          label="Resume (set status ACTIVE)"
                          disabled={busy}
                          tone="success"
                          onClick={(event) => onPlay(deployment, event)}
                        >
                          <Play className="h-3.5 w-3.5" />
                        </IconAction>
                      )}
                      <IconAction
                        label="Set status PAUSED"
                        disabled={busy}
                        tone="warning"
                        active={deployment.status === "PAUSED"}
                        onClick={(event) => onPause(deployment, event)}
                      >
                        <Pause className="h-3.5 w-3.5" />
                      </IconAction>
                      <IconAction
                        label="Set status STOPPED"
                        disabled={busy}
                        tone="danger"
                        active={deployment.status === "STOPPED"}
                        onClick={(event) => onStop(deployment, event)}
                      >
                        <Square className="h-3.5 w-3.5" />
                      </IconAction>
                      <IconAction
                        label="Delete deployment"
                        disabled={busy}
                        tone="danger"
                        onClick={(event) => onDelete(deployment, event)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </IconAction>
                    </div>
                  </Td>
                </Tr>
              );
            })}
          </tbody>
        </Table>
      )}
    </Card>
  );
}

const TONE_CLASS = {
  success: "border-success/40 text-success hover:bg-success/15",
  warning: "border-warning/40 text-warning hover:bg-warning/15",
  danger: "border-destructive/40 text-destructive hover:bg-destructive/15",
} as const;

function IconAction({
  label,
  tone,
  active = false,
  disabled,
  onClick,
  children,
}: {
  label: string;
  tone: keyof typeof TONE_CLASS;
  active?: boolean;
  disabled: boolean;
  onClick: (event: MouseEvent<HTMLButtonElement>) => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
      className={`inline-flex h-7 w-7 items-center justify-center rounded-md border bg-transparent disabled:cursor-not-allowed disabled:opacity-50 ${TONE_CLASS[tone]} ${active ? "bg-accent" : ""}`}
    >
      {children}
    </button>
  );
}
