import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { ArrowLeft, Radio } from "lucide-react";
import type { Time } from "lightweight-charts";

import { getLiveAccounts, getLiveDeployments, getLiveStats, getLiveTrades } from "../api/client";
import {
  useLivePositions,
  useLiveQuotes,
  useLiveSignalLog,
  useLiveSignalRejections,
} from "../api/queries";
import { StatCard } from "../components/StatCard";
import { liveAccountLabel } from "../lib/liveAccount";
import { describeError } from "../lib/errorMessage";
import { countNoun } from "../lib/countNoun";
import {
  metricValue,
  metricValueTooltip,
  missingMetric,
  missingReasonFor,
  type MetricValue,
} from "../lib/metricValue";
import {
  liveBarsWindow,
  liveChartMarkers,
  markersInWindow,
  type LiveChartMarker,
} from "../lib/liveChart";
import {
  useLiveExecutionsStream,
  useLivePositionsStream,
  useLiveSignalsStream,
} from "../hooks/liveStreams";
import type {
  LiveAccount,
  LiveAccountStats,
  LiveDeploymentConfig,
  LivePosition,
  LiveSignalLog,
  LiveTradeSlippage,
} from "../api/types";
import { signalLogDescription } from "../lib/liveSignalRefusals";
import { toLiveFillRows } from "../lib/liveTradeRows";
import { LiveCandlestickChart, type TradeMarker } from "../features/live-viewer/LiveCandlestickChart";
import { openPositionsSummary } from "../lib/openPositions";
import { LivePositionsList } from "../features/live-viewer/LivePositionsList";
import { LiveSignalLogSection } from "../features/live-viewer/LiveSignalLogSection";
import { LiveTradesTable } from "../features/live/LiveTradesTable";
import { formatLivePrice, formatLiveTime } from "../features/live/liveFormat";
import {
  Badge,
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  EmptyState,
  ErrorState,
  Notice,
  PageBody,
  PageHeader,
  Select,
  Spinner,
} from "../ui";

const LIVE_VIEWER_FALLBACK_POLL_MS = 30_000;
/** The stats endpoint can take half a minute on a long history. */
const LIVE_VIEWER_STATS_POLL_MS = 60_000;
/** Newest refusals shown in the signal log. */
const LIVE_VIEWER_REFUSAL_LIMIT = 100;
const DAY_SECONDS = 24 * 60 * 60;
/** Explicit neutral for balance and equity tiles, which StatCard would otherwise colour by sign. */
const NEUTRAL_TEXT = "var(--color-foreground)";

/** Chart arrow for one signal: the fill when there is one, else the unfilled signal. */
function toTradeMarker(marker: LiveChartMarker): TradeMarker {
  const buy = marker.side === "BUY";
  const sideColor = buy ? CHART_COLORS.success : CHART_COLORS.danger;
  const qty = marker.qty === null ? "—" : marker.qty.toFixed(2);
  return {
    id: marker.id,
    time: marker.time as Time,
    position: buy ? "belowBar" : "aboveBar",
    color: marker.filled ? sideColor : CHART_COLORS.warning,
    shape: buy ? "arrowUp" : "arrowDown",
    text: `${marker.side} ${qty} @ ${formatLivePrice(marker.price)}${marker.filled ? "" : " (not filled)"}`,
  };
}

export function LiveViewerPage() {
  const { accountId: rawAccountId } = useParams<{ accountId: string }>();
  const queryClient = useQueryClient();
  const accountId = decodeURIComponent(rawAccountId ?? "");
  const positionsStream = useLivePositionsStream(accountId);
  const signalsStream = useLiveSignalsStream(accountId);
  const executionsStream = useLiveExecutionsStream(accountId);

  const [account, setAccount] = useState<LiveAccount | null>(null);
  const [deployments, setDeployments] = useState<LiveDeploymentConfig[]>([]);
  const [fills, setFills] = useState<LiveTradeSlippage[]>([]);
  // #784: whether this account's broker needs a stored pip_value per fill
  // (cTrader); set with every trades payload the fills came from.
  const [pipValueRequired, setPipValueRequired] = useState(true);
  const [selectedSymbol, setSelectedSymbol] = useState("");
  const [loadingHeader, setLoadingHeader] = useState(true);
  const [headerError, setHeaderError] = useState("");
  const [fillsError, setFillsError] = useState("");

  useEffect(() => {
    if (!accountId) {
      setLoadingHeader(false);
      setHeaderError("Missing account id");
      return;
    }

    let ignore = false;
    const load = async () => {
      try {
        const [accountsPayload, deploymentsPayload, tradesPayload] = await Promise.all([
          getLiveAccounts(),
          getLiveDeployments(),
          getLiveTrades(accountId),
        ]);
        if (ignore) return;

        const foundAccount = accountsPayload.find((entry) => entry.id === accountId) ?? null;
        const accountDeployments = deploymentsPayload.filter(
          (deployment) => deployment.account_id === accountId,
        );
        const sortedFills = sortLiveTrades(tradesPayload.trades);
        const symbols = uniqueSymbols(accountDeployments, sortedFills, [], []);

        setAccount(foundAccount);
        setDeployments(accountDeployments);
        setFills(sortedFills);
        setPipValueRequired(tradesPayload.pip_value_required !== false);
        setFillsError("");
        setSelectedSymbol((current) => {
          if (current && symbols.includes(current)) return current;
          return symbols[0] ?? "";
        });
        setHeaderError("");
      } catch (error_: unknown) {
        if (ignore) return;
        const message =
          describeError(error_, "Failed to load live viewer context");
        setHeaderError(message);
      } finally {
        if (!ignore) {
          setLoadingHeader(false);
        }
      }
    };

    void load();
    return () => {
      ignore = true;
    };
  }, [accountId]);

  useEffect(() => {
    if (!accountId || !positionsStream.data) {
      return;
    }
    queryClient.setQueryData(["live-positions", accountId], positionsStream.data);
  }, [accountId, positionsStream.data, queryClient]);

  useEffect(() => {
    if (!accountId || !signalsStream.data) {
      return;
    }
    queryClient.setQueryData(["live-signal-log", accountId, 200], signalsStream.data);
  }, [accountId, queryClient, signalsStream.data]);

  useEffect(() => {
    if (!executionsStream.data) {
      return;
    }
    setFills(sortLiveTrades(executionsStream.data.trades));
    setPipValueRequired(executionsStream.data.pip_value_required !== false);
    setFillsError("");
  }, [executionsStream.data]);

  useEffect(() => {
    if (!accountId || executionsStream.isConnected) {
      return;
    }
    let cancelled = false;
    const refreshTrades = async () => {
      try {
        const payload = await getLiveTrades(accountId);
        if (cancelled) {
          return;
        }
        setFills(sortLiveTrades(payload.trades));
        setPipValueRequired(payload.pip_value_required !== false);
        setFillsError("");
      } catch (error: unknown) {
        if (cancelled) {
          return;
        }
        setFillsError(
          describeError(error, "Failed to refresh live trades."),
        );
      }
    };
    void refreshTrades();
    const intervalId = window.setInterval(() => {
      void refreshTrades();
    }, LIVE_VIEWER_FALLBACK_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
    };
  }, [accountId, executionsStream.isConnected]);

  const positionsFallbackPolling = Boolean(accountId) && !positionsStream.isConnected;
  const signalsFallbackPolling = Boolean(accountId) && !signalsStream.isConnected;

  const {
    data: quotePayload,
    isFetching: quoteFetching,
    error: quoteError,
  } = useLiveQuotes(selectedSymbol, {
    enabled: Boolean(selectedSymbol),
    retry: false,
  });
  const {
    data: positionsPayload,
    isFetching: positionsFetching,
  } = useLivePositions(accountId, {
    enabled: Boolean(accountId),
    retry: false,
    refetchInterval: positionsFallbackPolling ? LIVE_VIEWER_FALLBACK_POLL_MS : false,
    staleTime: positionsFallbackPolling ? LIVE_VIEWER_FALLBACK_POLL_MS : Number.POSITIVE_INFINITY,
  });
  const {
    data: signalsPayload,
    isFetching: signalsFetching,
  } = useLiveSignalLog(accountId, 200, {
    enabled: Boolean(accountId),
    retry: false,
    refetchInterval: signalsFallbackPolling ? LIVE_VIEWER_FALLBACK_POLL_MS : false,
    staleTime: signalsFallbackPolling ? LIVE_VIEWER_FALLBACK_POLL_MS : Number.POSITIVE_INFINITY,
  });

  // No stream carries refusals, so they are always polled. They go to the signal log
  // only: the chart, the symbol list and the tiles never see them.
  const refusalsQuery = useLiveSignalRejections(accountId, LIVE_VIEWER_REFUSAL_LIMIT, {
    retry: false,
  });
  const refusals = refusalsQuery.data?.rejections;

  const positionsPayloadPositions = positionsPayload?.positions;
  const signalsPayloadSignals = signalsPayload?.signals;
  const positions = useMemo(() => positionsPayloadPositions ?? [], [positionsPayloadPositions]);
  const signals = useMemo(() => signalsPayloadSignals ?? [], [signalsPayloadSignals]);
  const fillRows = useMemo(() => toLiveFillRows(fills, pipValueRequired), [fills, pipValueRequired]);
  const symbols = useMemo(
    () => uniqueSymbols(deployments, fills, positions, signals),
    [deployments, fills, positions, signals],
  );

  useEffect(() => {
    setSelectedSymbol((current) => {
      const normalizedCurrent = current.trim().toUpperCase();
      if (normalizedCurrent && symbols.includes(normalizedCurrent)) {
        return normalizedCurrent;
      }
      return symbols[0] ?? "";
    });
  }, [symbols]);

  const chartBars = useMemo(() => quotePayload?.bars ?? [], [quotePayload?.bars]);
  const quoteSymbol = quotePayload?.symbol ?? "";
  const fallbackSignalSymbol = useMemo(
    () => signals.find((signal) => signal.symbol.trim())?.symbol.trim().toUpperCase() ?? "",
    [signals],
  );
  const effectiveSymbol = selectedSymbol || quoteSymbol || fallbackSignalSymbol;
  const selectedSignals = useMemo(
    () =>
      signals
        .filter((signal) => signal.symbol.toUpperCase() === effectiveSymbol.toUpperCase())
        .slice(0, 60),
    [signals, effectiveSymbol],
  );
  const selectedFills = useMemo(
    () => fillRows.filter((fill) => fill.symbol.toUpperCase() === effectiveSymbol.toUpperCase()),
    [fillRows, effectiveSymbol],
  );

  const openPositions = useMemo(
    () => openPositionsSummary(positionsPayloadPositions),
    [positionsPayloadPositions],
  );
  const statsQuery = useQuery({
    queryKey: ["live-stats", accountId],
    queryFn: () => getLiveStats(accountId),
    enabled: Boolean(accountId),
    retry: false,
    refetchInterval: LIVE_VIEWER_STATS_POLL_MS,
  });
  const balance = account?.balance ?? null;
  const equity = headerEquity(balance, openPositions.unrealizedPnl, openPositions.count);
  const realizedPnl = realizedPnlMetric(statsQuery.data, statsQuery.isError);

  const barsWindow = useMemo(() => liveBarsWindow(chartBars, Date.now() / 1000), [chartBars]);
  const allMarkers = useMemo(
    () =>
      liveChartMarkers(
        selectedSignals,
        fills.filter((fill) => fill.symbol.toUpperCase() === effectiveSymbol.toUpperCase()),
      ),
    [selectedSignals, fills, effectiveSymbol],
  );
  // Declared before the early returns: hooks must not be conditional.
  const markers = useMemo(
    () => markersInWindow(allMarkers, barsWindow).map(toTradeMarker),
    [allMarkers, barsWindow],
  );
  const hiddenMarkers = allMarkers.length - markers.length;

  const detailHref = "/live/" + encodeURIComponent(accountId);
  const backButton = (
    <ButtonLink to={detailHref} variant="outline" icon={<ArrowLeft className="h-3.5 w-3.5" />}>
      Account
    </ButtonLink>
  );

  if (loadingHeader) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader title="Live viewer" actions={backButton} />
        <PageBody>
          <Spinner label="Loading live viewer…" />
        </PageBody>
      </div>
    );
  }

  if (headerError) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader title="Live viewer" actions={backButton} />
        <PageBody>
          <ErrorState title="Could not load live viewer" error={headerError} />
        </PageBody>
      </div>
    );
  }

  const accountTitle = account ? liveAccountLabel(account) : "Live viewer";
  const accountBroker = account?.broker ?? "unknown";
  const isRealtimeConnected =
    positionsStream.isConnected && signalsStream.isConnected && executionsStream.isConnected;

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title={accountTitle}
        description={`${accountBroker.toUpperCase()} · Live viewer · ${
          isRealtimeConnected ? "realtime via WebSocket" : "fallback polling"
        }`}
        actions={
          <>
            <Badge tone={isRealtimeConnected ? "success" : "warning"}>
              <Radio className="h-3 w-3" />
              {isRealtimeConnected ? "Live" : "Polling"}
            </Badge>
            {backButton}
          </>
        }
      />

      <PageBody>
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
          <StatCard
            label="Balance"
            value={balance}
            format="currency"
            color={NEUTRAL_TEXT}
            title={balance === null ? "account balance not loaded" : undefined}
          />
          <StatCard
            label="Equity"
            value={equity}
            format="currency"
            color={NEUTRAL_TEXT}
            title={
              equity === null
                ? (openPositions.missingReason ?? "account balance not loaded")
                : undefined
            }
          />
          <StatCard
            label="Realized P&L (gross)"
            value={realizedPnl.value}
            format="currency"
            title={metricValueTooltip(realizedPnl)}
          />
          <StatCard
            label="Fills (24h)"
            value={fillsSince(fills, Date.now() / 1000 - DAY_SECONDS)}
            format="number"
            title="our orders and closes made by the broker"
          />
          <StatCard
            label="Open positions"
            value={openPositions.count}
            format="number"
            subtitle={openPositionsSubtitle(positionsFetching, openPositions.count)}
            title={openPositions.count === null ? (openPositions.missingReason ?? undefined) : undefined}
          />
        </div>

        <div className="grid gap-3 xl:grid-cols-[minmax(0,7fr)_minmax(320px,3fr)]">
          <Card>
            <CardHeader
              title="Live chart"
              actions={
                <label className="flex items-center gap-2 text-xs text-muted-foreground">
                  Symbol
                  <Select
                    className="w-32 font-mono"
                    value={effectiveSymbol}
                    onChange={(event) => setSelectedSymbol(event.target.value)}
                  >
                    {symbols.length === 0 ? (
                      <option value="">No symbols</option>
                    ) : (
                      symbols.map((symbol) => (
                        <option key={symbol} value={symbol}>
                          {symbol}
                        </option>
                      ))
                    )}
                  </Select>
                </label>
              }
            />
            <CardBody>
              <LiveCandlestickChart
                symbol={effectiveSymbol}
                bars={chartBars}
                signals={selectedSignals}
                markers={markers}
              />
              {barsWindow ? (
                <p className={`pt-2 text-xs ${barsWindow.stale ? "text-warning" : "text-muted-foreground"}`}>
                  Last bar {formatLiveTime(new Date(barsWindow.lastTime * 1000).toISOString())} UTC
                  {barsWindow.stale ? " · stored bars, not live prices" : ""}
                  {hiddenMarkers > 0
                    ? ` · ${countNoun(hiddenMarkers, "signal or fill", "signals or fills")} outside these bars, see the tables below`
                    : ""}
                </p>
              ) : null}
              {quoteError ? (
                <p className="pt-2 text-xs text-destructive">
                  {describeError(quoteError, "No live quote bars available")}
                </p>
              ) : null}
              {!quoteError && quoteFetching ? (
                <p className="pt-2 text-xs text-muted-foreground">Refreshing chart…</p>
              ) : null}
            </CardBody>
          </Card>

          <Card>
            <CardHeader title="Open positions" description={openPositions.count === null ? "—" : String(openPositions.count)} />
            <CardBody>
              {positions.length === 0 ? (
                <EmptyState
                  title={openPositions.count === null ? "Open positions unknown" : "No open positions"}
                  description={
                    openPositions.count === null
                      ? "The backend has not returned positions for this account."
                      : undefined
                  }
                />
              ) : (
                <LivePositionsList
                  positions={positions}
                  activeSymbol={effectiveSymbol}
                  onSelect={setSelectedSymbol}
                />
              )}
            </CardBody>
          </Card>
        </div>

        <Card>
          <CardHeader
            title="Signal log"
            description={signalLogDescription(signals.length, refusals, LIVE_VIEWER_REFUSAL_LIMIT)}
          />
          <CardBody>
            <LiveSignalLogSection
              signals={signals}
              signalsFetching={signalsFetching}
              refusals={refusals}
              refusalsError={refusalsQuery.error}
            />
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            title="Fills"
            description={effectiveSymbol ? `${selectedFills.length} for ${effectiveSymbol}` : "no symbol"}
          />
          <CardBody>
            {fillsError ? (
              <div role="alert" className="pb-3">
                <Notice tone="danger">Fills refresh failed: {fillsError}</Notice>
              </div>
            ) : null}
            {selectedFills.length === 0 ? (
              <EmptyState title="No fills captured yet" />
            ) : (
              <LiveTradesTable fills={selectedFills} />
            )}
          </CardBody>
        </Card>
      </PageBody>
    </div>
  );
}

function sortLiveTrades(rows: LiveTradeSlippage[]): LiveTradeSlippage[] {
  return [...rows].sort((left, right) => right.execution_time - left.execution_time);
}

function uniqueSymbols(
  deployments: LiveDeploymentConfig[],
  fills: LiveTradeSlippage[],
  positions: LivePosition[],
  signals: LiveSignalLog[],
): string[] {
  const values = new Set<string>();
  for (const deployment of deployments) {
    for (const symbol of deployment.symbols) {
      if (symbol.trim()) values.add(symbol.trim().toUpperCase());
    }
  }
  for (const fill of fills) {
    if (fill.symbol.trim()) values.add(fill.symbol.trim().toUpperCase());
  }
  for (const position of positions) {
    if (position.symbol.trim()) values.add(position.symbol.trim().toUpperCase());
  }
  for (const signal of signals) {
    if (signal.symbol.trim()) values.add(signal.symbol.trim().toUpperCase());
  }
  return [...values].sort((a, b) => a.localeCompare(b));
}

/** Realized P&L from the backend's fill walk; unknown with a reason when it cannot be shown. */
function realizedPnlMetric(
  stats: LiveAccountStats | undefined,
  failed: boolean,
): MetricValue {
  if (stats === undefined) return missingMetric(failed ? "account stats unavailable" : "loading");
  const reason = missingReasonFor(stats.missing_reasons, "total_pnl");
  return stats.pnl_complete ? metricValue(stats.total_pnl, reason) : missingMetric(reason);
}

function fillsSince(fills: readonly LiveTradeSlippage[], sinceUnix: number): number {
  return fills.filter((fill) => fill.execution_time >= sinceUnix).length;
}

function openPositionsSubtitle(fetching: boolean, count: number | null): string {
  if (fetching) return "Refreshing…";
  return count === null ? "unknown" : "Live";
}

/** Equity is balance + unrealized P&L; unknown stays unknown (G22). */
function headerEquity(
  balance: number | null,
  unrealizedPnl: number | null,
  positionCount: number | null,
): number | null {
  if (balance === null || positionCount === null) return null;
  if (positionCount === 0) return balance;
  if (unrealizedPnl === null) return null;
  return balance + unrealizedPnl;
}
