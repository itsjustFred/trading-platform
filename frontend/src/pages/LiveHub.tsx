import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { Plus } from "lucide-react";

import {
  deleteLiveDeployment,
  getLiveAccounts,
  getLiveBalances,
  getLiveDashboard,
  getLiveDeployments,
  getLivePositions,
  getLiveStats,
  getLiveTrades,
  updateLiveDeploymentStatus,
} from "../api/client";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { LiveKillSwitchPanel } from "../components/LiveKillSwitchPanel";
import { Sparkline } from "../components/Sparkline";
import { SignalReplayModal } from "../components/SignalReplayModal";
import { StatCard } from "../components/StatCard";
import { useLiveAccountsStream } from "../hooks/liveStreams";
import { useLiveKillSwitch } from "../hooks/useLiveKillSwitch";
import { useDebouncedCallback } from "../hooks/useDebouncedValue";
import type {
  LiveAccount,
  LiveDashboardResponse,
  LiveDeploymentConfig,
  LiveDeploymentStatus,
} from "../api/types";
import { useToast } from "../components/toastContext";
import { describeError } from "../lib/errorMessage";
import { createLiveHubRefresher } from "../lib/liveHubRefresh";
import { accountReportsOpenPositions, liveAccountLabel, unpricedPnlReason } from "../lib/liveAccount";
import {
  capitalAllocationLabel,
  countDeployments,
  deploymentCountsByAccount,
  parseDeploymentFilters,
  serializeDeploymentFilters,
  type DeploymentFilters,
} from "../lib/liveHub";
import { LIVE_TIMEFRAMES } from "../lib/liveDeploymentRequest";
import {
  buildLiveHubFallbackStats,
  normalizeLiveHubStats,
  withoutUnpricedPnl,
  type LiveHubAccountStats,
} from "../lib/liveHubStats";
import { missingReasonFor } from "../lib/metricValue";
import { formatPercent, formatSignedUsd, formatUsd } from "../lib/statFormat";
import {
  Badge,
  Button,
  ButtonLink,
  EmptyState,
  ErrorState,
  PageBody,
  PageHeader,
  Spinner,
} from "../ui";
import { DeploymentsTable } from "../features/live/DeploymentsTable";
import { MiniStat } from "../features/live/MiniStat";
import { RecentFillsCard } from "../features/live/RecentFillsCard";

const LIVE_FALLBACK_POLL_MS = 30_000;
const LIVE_REFRESH_DEBOUNCE_MS = 500;
const LIVE_REFRESH_MAX_WAIT_MS = 2_000;
/** Balance rows requested per account card; its sparkline is 300 px wide. */
const LIVE_HUB_SPARKLINE_POINTS = 600;

/**
 * Live Hub overview (`/live`): kill switch, one card per broker account, the
 * deployments table and recent fills. This file owns the data loading and the
 * control flows (status changes, delete confirmation, stream throttling); the
 * presentational pieces live in `features/live/`.
 */
export function LiveHubPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { showToast } = useToast();
  const accountsStream = useLiveAccountsStream();
  const [searchParams, setSearchParams] = useSearchParams();
  const [accounts, setAccounts] = useState<LiveAccount[]>([]);
  const [cards, setCards] = useState<LiveDeploymentConfig[]>([]);
  // Stop (cancel + flatten) and Resume (re-arms entries) wait for a dialog.
  const [pendingControl, setPendingControl] = useState<
    { action: "play" | "stop"; card: LiveDeploymentConfig } | null
  >(null);
  const [statsByAccount, setStatsByAccount] = useState<Record<string, LiveHubAccountStats>>({});
  const [dashboard, setDashboard] = useState<LiveDashboardResponse | null>(null);
  const [dashboardFailed, setDashboardFailed] = useState(false);
  // The kill-switch state reads on its own mount effect and timer (see the
  // hook): it must keep refreshing even when the accounts/deployments fetch
  // below fails, and a halt written elsewhere still surfaces without waiting
  // for account-stream traffic.
  const {
    state: killSwitch,
    error: killSwitchError,
    stale: killSwitchStale,
    readAt: killSwitchReadAt,
    onStateChange: handleKillSwitchStateChange,
  } = useLiveKillSwitch();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [updatingDeploymentIds, setUpdatingDeploymentIds] = useState<Set<string>>(
    () => new Set(),
  );
  const [replayOpenAccountId, setReplayOpenAccountId] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<LiveDeploymentConfig | null>(null);

  const filters = useMemo(() => parseDeploymentFilters(searchParams), [searchParams]);
  const handleFiltersChange = useCallback(
    (next: DeploymentFilters) => {
      setSearchParams(serializeDeploymentFilters(next), { replace: true });
    },
    [setSearchParams],
  );

  const [refreshHub] = useState(() =>
    createLiveHubRefresher<LiveAccount, LiveDeploymentConfig, LiveHubAccountStats>({
      loadHub: async () => {
        const [accountPayload, deploymentsPayload] = await Promise.all([
          getLiveAccounts(),
          getLiveDeployments(),
        ]);
        return { accounts: accountPayload, deployments: deploymentsPayload };
      },
      loadStats: loadAccountStats,
      onHub: (hub) => {
        setAccounts(hub.accounts);
        setCards(hub.deployments);
        setError("");
      },
      onStats: (accountId, stats) =>
        setStatsByAccount((current) => ({ ...current, [accountId]: stats })),
    }),
  );
  const dashboardReadRef = useRef(false);

  const refreshDeployments = useCallback(
    async (silent = true) => {
      if (!silent) {
        setLoading(true);
      }
      if (!dashboardReadRef.current) {
        dashboardReadRef.current = true;
        void getLiveDashboard()
          .then((payload) => {
            setDashboard(payload);
            setDashboardFailed(false);
          })
          .catch(() => {
            setDashboard(null);
            setDashboardFailed(true);
          })
          .finally(() => {
            dashboardReadRef.current = false;
          });
      }
      try {
        await refreshHub();
      } catch (error_: unknown) {
        setError(describeError(error_, "Failed to load live deployments"));
      } finally {
        if (!silent) {
          setLoading(false);
        }
      }
    },
    [refreshHub],
  );

  useEffect(() => {
    void refreshDeployments(false);
  }, [refreshDeployments]);

  useEffect(() => {
    const payload = accountsStream.data;
    if (!payload) {
      return;
    }
    // The push already carries the account data; applying it directly here keeps
    // every WS message from fanning out into a full 3N+3-request refresh.
    queryClient.setQueryData(["live-accounts"], payload.accounts);
    setAccounts(payload.accounts);
  }, [accountsStream.data, queryClient]);

  // Deployment-dependent data (stats, balances, positions, dashboard) still needs a
  // refetch when accounts change — but debounced, so message bursts coalesce into one.
  // maxWait keeps a chatty stream from starving the refresh entirely.
  const debouncedRefreshDeployments = useDebouncedCallback(
    () => void refreshDeployments(true),
    LIVE_REFRESH_DEBOUNCE_MS,
    LIVE_REFRESH_MAX_WAIT_MS,
  );

  useEffect(() => {
    if (!accountsStream.data) {
      return;
    }
    debouncedRefreshDeployments();
  }, [accountsStream.data, debouncedRefreshDeployments]);

  useEffect(() => {
    if (accountsStream.isConnected) {
      return;
    }
    const intervalId = window.setInterval(() => {
      void refreshDeployments(true);
    }, LIVE_FALLBACK_POLL_MS);
    return () => {
      window.clearInterval(intervalId);
    };
  }, [accountsStream.isConnected, refreshDeployments]);

  const setDeploymentBusy = (deploymentId: string, busy: boolean) => {
    setUpdatingDeploymentIds((current) => {
      const next = new Set(current);
      if (busy) {
        next.add(deploymentId);
      } else {
        next.delete(deploymentId);
      }
      return next;
    });
  };

  const handleControl = useCallback(async (
    action: "play" | "pause" | "stop",
    card: LiveDeploymentConfig,
    event?: React.MouseEvent<HTMLButtonElement>,
  ) => {
    event?.stopPropagation();
    const statusByAction: Record<typeof action, LiveDeploymentStatus> = {
      play: "ACTIVE",
      pause: "PAUSED",
      stop: "STOPPED",
    };
    const targetStatus = statusByAction[action];
    if (card.status === targetStatus) {
      showToast(
        `${card.strategy_name} is already ${targetStatus.toLowerCase()}.`,
        "info",
      );
      return;
    }

    setDeploymentBusy(card.id, true);
    try {
      const result = await updateLiveDeploymentStatus(card.id, targetStatus);
      await refreshDeployments(true);
      // A PAUSE that had to wait out submissions still succeeded: the status is
      // in effect and blocks new orders. Saying "success" and hiding the
      // leftovers would be as dishonest as the old red error, and an operator
      // who reads a warning as a failure clicks ACTIVE - which re-arms the bot
      // they were trying to stop. So the status change and the leftovers are
      // reported as two separate facts.
      if (result.submission_drain_complete === false) {
        showToast(
          result.warning ??
            `${card.strategy_name} switched to ${targetStatus.toLowerCase()}, but ${
              result.in_flight_submissions ?? 0
            } submission(s) were still settling. Verify the broker before resuming.`,
          "warning",
        );
        return;
      }
      showToast(
        `${card.strategy_name} switched to ${targetStatus.toLowerCase()}.`,
        "success",
      );
    } catch (error_: unknown) {
      const message =
        describeError(error_, "Failed to update deployment status");
      // The request may have been applied and its response lost, in which case
      // an error toast would tell the operator a stop failed when it did not.
      // Re-read the deployment before believing the failure.
      const applied = await getLiveDeployments()
        .then((deployments) =>
          deployments.some((deployment) => deployment.id === card.id && deployment.status === targetStatus),
        )
        .catch(() => false);
      if (applied) {
        // The status change did land, so the card has to show it: leaving the
        // stale ACTIVE row on screen next to a toast saying it stopped invites
        // the operator to click the action again.
        await refreshDeployments(true);
        showToast(
          `${card.strategy_name} is ${targetStatus.toLowerCase()}, but the viewer could not confirm the submission drain. Verify the broker before resuming.`,
          "warning",
        );
        return;
      }
      showToast(message, "error");
    } finally {
      setDeploymentBusy(card.id, false);
    }
  }, [refreshDeployments, showToast]);

  const handlePlayControl = useCallback((card: LiveDeploymentConfig, event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    setPendingControl({ action: "play", card });
  }, []);

  const handlePauseControl = useCallback((card: LiveDeploymentConfig, event: MouseEvent<HTMLButtonElement>) => {
    void handleControl("pause", card, event);
  }, [handleControl]);

  const handleStopControl = useCallback((card: LiveDeploymentConfig, event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    setPendingControl({ action: "stop", card });
  }, []);

  const handleDelete = useCallback((card: LiveDeploymentConfig, event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    // The server refuses an unconfirmed delete regardless - that is the control
    // that actually holds, since the API is callable directly. This dialog is
    // here so the operator sees a deliberate step rather than discovering one.
    setDeleteTarget(card);
  }, []);

  const performDeleteDeployment = useCallback(async (card: LiveDeploymentConfig) => {
    setDeploymentBusy(card.id, true);
    try {
      const result = await deleteLiveDeployment(card.id);
      await refreshDeployments(true);
      // The row is gone either way. A drain that ended IN_FLIGHT or
      // INDETERMINATE means an order may still reach the broker, and the
      // deployment that would have explained it no longer exists - so the
      // warning is the only thing standing between the operator and an
      // unexplained fill. Reporting a bare "deleted" here hides it.
      if (result.submission_drain_complete === false) {
        showToast(
          result.warning ??
            `${card.strategy_name} was deleted, but ${
              result.in_flight_submissions ?? 0
            } submission(s) may still reach the broker. Verify the broker account.`,
          "warning",
        );
        return;
      }
      showToast(`${card.strategy_name} deleted.`, "success");
    } catch (error_: unknown) {
      const message =
        describeError(error_, "Failed to delete deployment");
      showToast(message, "error");
    } finally {
      setDeploymentBusy(card.id, false);
      setDeleteTarget(null);
    }
  }, [refreshDeployments, showToast]);

  const accountDeploymentCounts = useMemo(() => deploymentCountsByAccount(cards), [cards]);
  const deploymentCounts = countDeployments(cards);

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="Live Hub"
        description={`${deploymentCounts.total} deployments · ${deploymentCounts.active} active`}
        actions={
          <>
            <Badge tone={accountsStream.isConnected ? "success" : "neutral"}>
              {accountsStream.isConnected ? "Live stream" : "Polling"}
            </Badge>
            <ButtonLink to="/live/new" variant="primary" icon={<Plus className="h-3.5 w-3.5" />}>
              New deployment
            </ButtonLink>
          </>
        }
      />

      <PageBody>
        <LiveKillSwitchPanel
          state={killSwitch}
          loadError={killSwitchError}
          stale={killSwitchStale}
          staleSince={killSwitchReadAt}
          accounts={accounts}
          onStateChange={handleKillSwitchStateChange}
        />

        {loading && <Spinner label="Loading live deployments…" />}
        {!loading && error && (
          <ErrorState title="Could not load live deployments" error={error} />
        )}
        {!loading && !error && accounts.length === 0 && (
          <EmptyState
            title="No broker accounts discovered"
            description="Connect a broker account to see it here."
          />
        )}

        {!loading && !error && accounts.length > 0 && (
          <>
            <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
              <StatCard
                label="Total equity"
                value={dashboard?.capital.total_equity}
                format="currency"
                subtitle={dashboardSubtitle(dashboard, dashboardFailed)}
              />
              <StatCard
                label="Active strategies"
                value={dashboard?.capital.active_strategy_count ?? deploymentCounts.active}
                format="number"
              />
              <StatCard
                label="Recent fills"
                value={dashboard ? dashboard.recent_fills.length : null}
                format="number"
              />
              <StatCard label="Capital allocation" value={capitalAllocationLabel(dashboard)} format="none" />
            </div>

            <section className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
              {accounts.map((account) => (
                <AccountCard
                  key={account.id}
                  account={account}
                  stats={statsByAccount[account.id]}
                  counts={accountDeploymentCounts[account.id] ?? { total: 0, active: 0 }}
                  onViewer={() => navigate(`/live/${encodeURIComponent(account.id)}/viewer`)}
                  onReplay={() => setReplayOpenAccountId(account.id)}
                />
              ))}
            </section>

            <div className="grid grid-cols-1 gap-3 xl:grid-cols-[minmax(0,1fr)_340px]">
              <DeploymentsTable
                deployments={cards}
                accounts={accounts}
                filters={filters}
                busyIds={updatingDeploymentIds}
                onFiltersChange={handleFiltersChange}
                onPlay={handlePlayControl}
                onPause={handlePauseControl}
                onStop={handleStopControl}
                onDelete={handleDelete}
              />
              <RecentFillsCard
                fills={dashboard?.recent_fills}
                status={dashboard ? "ready" : dashboardFailed ? "unavailable" : "loading"}
              />
            </div>
          </>
        )}
      </PageBody>

      <SignalReplayModal
        open={Boolean(replayOpenAccountId)}
        onClose={() => setReplayOpenAccountId("")}
        accounts={accounts}
        defaultAccountId={replayOpenAccountId}
        timeframes={LIVE_TIMEFRAMES}
        onStarted={() => navigate("/backtests")}
      />

      <ConfirmDialog
        open={pendingControl !== null}
        onClose={() => setPendingControl(null)}
        onConfirm={() => {
          if (!pendingControl) return;
          const { action, card } = pendingControl;
          setPendingControl(null);
          void handleControl(action, card);
        }}
        title={
          pendingControl
            ? `${pendingControl.action === "stop" ? "Stop" : "Resume"} ${pendingControl.card.strategy_name || "this deployment"}?`
            : ""
        }
        message={
          pendingControl?.action === "stop"
            ? "Stopping cancels every open order of this deployment and closes its open positions at market. Use Pause to only block new entries."
            : "Resuming lets this deployment open new positions again on the next signal."
        }
        confirmLabel={pendingControl?.action === "stop" ? "Stop and flatten" : "Resume"}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        onClose={() => setDeleteTarget(null)}
        onConfirm={() => {
          if (deleteTarget) {
            void performDeleteDeployment(deleteTarget);
          }
        }}
        title={deleteTarget ? `Delete ${deleteTarget.strategy_name}?` : ""}
        message={
          deleteTarget
            ? "This removes the deployment and cannot be undone."
            : ""
        }
        confirmLabel="Delete"
        busy={deleteTarget !== null && updatingDeploymentIds.has(deleteTarget.id)}
        busyLabel="Deleting..."
      />
    </div>
  );
}

function dashboardSubtitle(
  dashboard: LiveDashboardResponse | null,
  failed: boolean,
): string | undefined {
  if (dashboard) return undefined;
  return failed ? "dashboard unavailable" : "loading…";
}

/** One account card's figures; falls back to the trade list without a stats answer. */
async function loadAccountStats(account: LiveAccount): Promise<LiveHubAccountStats> {
  const [statsResult, balancesResult, positionsResult] = await Promise.allSettled([
    getLiveStats(account.id),
    // The card draws a 300 px sparkline; the full history can be 100k+ rows.
    getLiveBalances(account.id, { maxPoints: LIVE_HUB_SPARKLINE_POINTS }),
    accountReportsOpenPositions(account) ? getLivePositions(account.id) : Promise.resolve(null),
  ]);
  const balanceSeries = balancesResult.status === "fulfilled" ? balancesResult.value.series : [];
  const openPositions =
    positionsResult.status === "fulfilled" ? (positionsResult.value?.positions.length ?? null) : null;
  if (statsResult.status === "fulfilled") {
    return withoutUnpricedPnl(
      normalizeLiveHubStats(statsResult.value, balanceSeries, openPositions),
      unpricedPnlReason(account),
    );
  }
  const trades = await getLiveTrades(account.id)
    .then((payload) => payload.trades)
    .catch(() => []);
  return withoutUnpricedPnl(
    buildLiveHubFallbackStats(balanceSeries, trades, openPositions),
    unpricedPnlReason(account),
  );
}

function AccountCard({
  account,
  stats,
  counts,
  onViewer,
  onReplay,
}: {
  account: LiveAccount;
  stats: LiveHubAccountStats | undefined;
  counts: { total: number; active: number };
  onViewer: () => void;
  onReplay: () => void;
}) {
  // Stats that have not loaded (or failed) are unknown, not zero: NaN renders
  // "incomplete" or "—", never a fabricated $0.00 (G22).
  const tradesCount = stats?.tradesCount ?? Number.NaN;
  const winRate = stats?.winRate ?? Number.NaN;
  const totalPnl = stats?.totalPnl ?? Number.NaN;
  const sparklinePoints = stats?.sparkline ?? [];
  const openPositions = stats?.openPositions ?? null;
  const hasNoTradeData = tradesCount === 0 && sparklinePoints.length === 0;
  // Not read yet is a different fact from read and incomplete.
  const unknownLabel = stats ? "incomplete" : "—";
  const loginId = account.broker_login || account.login || null;
  const ctidId = account.ctid || null;
  const name = account.broker === "ctrader"
    ? `cTrader ${account.is_demo ? "Demo" : "Live"}`
    : liveAccountLabel(account);
  const environment = account.is_demo ? "Demo" : "Live";

  return (
    <div className="relative flex flex-col gap-3 rounded-md border border-border bg-card p-4 transition-colors hover:border-primary/50">
      {/* Full-card navigation overlay. Every interactive child below must be a
          positioned sibling with a higher z-index, or this link paints above it
          and intercepts the click (see PortfoliosPage.tsx for the same pattern). */}
      <Link
        to={`/live/${encodeURIComponent(account.id)}`}
        aria-label={`Open live account ${name}`}
        style={overlayLinkStyle}
      />

      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate text-sm font-semibold">{name}</div>
          <div className="text-xs text-muted-foreground">
            Balance <span className="font-mono tabular-nums text-foreground">{formatUsd(account.balance)}</span>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <Badge tone={account.broker === "alpaca" ? "success" : "warning"}>{account.broker}</Badge>
          <Badge tone={account.is_demo ? "neutral" : "info"}>{environment}</Badge>
        </div>
      </div>

      {(loginId || ctidId) && (
        <div className="grid gap-0.5 text-[11px] text-muted-foreground">
          {loginId && (
            <div>
              Login <span className="font-mono text-foreground">{loginId}</span>
            </div>
          )}
          {ctidId && (
            <div>
              cTID <span className="font-mono text-foreground">{ctidId}</span>
            </div>
          )}
        </div>
      )}

      <div className="rounded-md border border-border/60 bg-background/40 px-2.5 pb-1.5 pt-2">
        {sparklinePoints.length > 1 ? (
          <Sparkline data={sparklinePoints} width={300} height={42} />
        ) : (
          <div className="flex h-[42px] items-center justify-center text-xs text-muted-foreground">
            {hasNoTradeData ? "No trades yet" : "Waiting for equity points…"}
          </div>
        )}
      </div>

      <div className="grid grid-cols-3 gap-2">
        <MiniStat
          label="Equity"
          value={stats && Number.isFinite(stats.currentEquity) ? formatUsd(stats.currentEquity) : "—"}
        />
        <MiniStat
          label="Open"
          value={openPositions == null ? "—" : String(openPositions)}
        />
        <MiniStat
          label="Trades"
          value={Number.isFinite(tradesCount) ? String(tradesCount) : unknownLabel}
          title={missingReasonFor(stats?.missingReasons, "total_trades") ?? undefined}
        />
        <MiniStat
          label="Win rate"
          value={Number.isFinite(winRate) ? formatPercent(winRate) : unknownLabel}
          title={missingReasonFor(stats?.missingReasons, "win_rate") ?? undefined}
        />
        <MiniStat
          label="Total PnL"
          className={
            Number.isFinite(totalPnl)
              ? totalPnl >= 0
                ? "text-success"
                : "text-destructive"
              : undefined
          }
          value={Number.isFinite(totalPnl) ? formatSignedUsd(totalPnl) : "—"}
          title={missingReasonFor(stats?.missingReasons, "total_pnl") ?? undefined}
        />
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs text-muted-foreground">
          {counts.total} deployments · {counts.active} active
        </span>
        <div className="flex items-center gap-1.5" style={controlsLayerStyle}>
          <Button variant="outline" size="sm" onClick={onViewer}>
            Viewer
          </Button>
          <Button variant="outline" size="sm" onClick={onReplay}>
            Backtest signals
          </Button>
          <ButtonLink
            to={`/live/new?account=${encodeURIComponent(account.id)}`}
            variant="primary"
            size="sm"
            icon={<Plus className="h-3 w-3" />}
          >
            Deploy
          </ButtonLink>
        </div>
      </div>
    </div>
  );
}

/** Full-card overlay link: sits under the account card's controls (zIndex 1). */
const overlayLinkStyle: React.CSSProperties = {
  position: "absolute",
  inset: 0,
  zIndex: 1,
  borderRadius: "6px",
};

/** Controls row: positioned above the overlay link (zIndex 2) so they stay clickable. */
const controlsLayerStyle: React.CSSProperties = {
  position: "relative",
  zIndex: 2,
};
