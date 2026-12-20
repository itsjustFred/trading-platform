import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { ArrowLeft, Radio } from "lucide-react";
import type { Time } from "lightweight-charts";

import { getLiveAccounts, getLiveDeployments, getLiveTrades } from "../api/client";
import { useLivePositions, useLiveQuotes, useLiveSignalLog } from "../api/queries";
import { StatCard } from "../components/StatCard";
import { liveAccountLabel } from "../lib/liveAccount";
import { toChartTime as toChartTimeUnix } from "../lib/liveChartTime";
import { describeError } from "../lib/errorMessage";
import { formatSignedPercent } from "../lib/statFormat";
import { metricValue, metricValueTooltip, type MetricValue } from "../lib/metricValue";
import {
  closedTradePnlSummary,
  toTradeHistoryRows,
  unknownLegLabel,
  type ViewerTrade,
} from "../lib/liveViewerTrades";
import {
  useLiveExecutionsStream,
  useLivePositionsStream,
  useLiveSignalsStream,
} from "../hooks/liveStreams";
import type {
  LiveAccount,
  LiveDeploymentConfig,
  LivePosition,
  LiveSignalLog,
  LiveTradeSlippage,
} from "../api/types";
import type { LiveTradeRow } from "../lib/liveTradeRows";
import { LiveCandlestickChart, type TradeMarker } from "../features/live-viewer/LiveCandlestickChart";
import { LivePositionsList } from "../features/live-viewer/LivePositionsList";
import { LiveSignalLogTable } from "../features/live-viewer/LiveSignalLogTable";
import { LiveTradesTable } from "../features/live/LiveTradesTable";
import { formatLivePrice } from "../features/live/liveFormat";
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

type AccountHeaderStats = {
  balance: number | null;
  equity: number | null;
  totalPnl: MetricValue;
  dailyPnl: MetricValue;
  dailyPnlPct: number | null;
};

const LIVE_VIEWER_FALLBACK_POLL_MS = 30_000;
/** Explicit neutral for balance and equity tiles, which StatCard would otherwise colour by sign. */
const NEUTRAL_TEXT = "var(--color-foreground)";

/** Chart marker for one live signal arrow. */
function signalMarker(signal: LiveSignalLog): TradeMarker | null {
  const t = toChartTime(signal.signal_time);
  if (t === null) return null;
  const side =
    String(signal.action || "").toLowerCase() === "sell" ? "SELL" : "BUY";
  // An unstated size is unknown, not 0 (G22): no qty text rather than "0.00".
  const rawQty = signal.signal_metadata?.qty ?? signal.filled_qty;
  const qty = rawQty === null || rawQty === undefined ? Number.NaN : Number(rawQty);
  // A broker-side close (#144) has no theoretical price of ours (0.0); its
  // marker shows the fill's actual price instead.
  const price =
    signal.source === "broker_close"
      ? (signal.actual_price ?? signal.theoretical_price)
      : signal.theoretical_price;
  return {
    id: `signal-${signal.signal_id}`,
    time: t,
    position: side === "BUY" ? "belowBar" : "aboveBar",
    color: side === "BUY" ? CHART_COLORS.success : CHART_COLORS.danger,
    shape: side === "BUY" ? "arrowUp" : "arrowDown",
    text: `${side} ${Number.isFinite(qty) ? qty.toFixed(2) : "—"} @ ${formatLivePrice(price)}`,
  };
}

/** Chart marker for one closed-trade exit. */
function exitMarker(trade: ViewerTrade): TradeMarker | null {
  if (trade.exit === null) return null;
  const t = toChartTime(trade.exitTimeUnix);
  if (t === null) return null;
  return {
    id: `exit-${trade.id}`,
    time: t,
    position: trade.side === "BUY" ? "aboveBar" : "belowBar",
    color: CHART_COLORS.warning,
    shape: trade.side === "BUY" ? "arrowDown" : "arrowUp",
    text: `EXIT ${trade.size === null ? "—" : trade.size.toFixed(2)} @ ${formatLivePrice(trade.exit)} · ${trade.exitReason}`,
  };
}

/** Sorted chart markers for signals and closed trades. */
function buildTradeMarkers(
  signals: LiveSignalLog[],
  trades: ViewerTrade[],
): TradeMarker[] {
  const out: TradeMarker[] = [];
  for (const signal of signals) {
    const marker = signalMarker(signal);
    if (marker) out.push(marker);
  }
  for (const trade of trades) {
    const marker = exitMarker(trade);
    if (marker) out.push(marker);
  }
  return out.sort((left, right) => Number(left.time) - Number(right.time));
}

function toChartTime(value: number): Time | null {
  return toChartTimeUnix(value) as Time | null;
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

  const positionsPayloadPositions = positionsPayload?.positions;
  const signalsPayloadSignals = signalsPayload?.signals;
  const positions = useMemo(() => positionsPayloadPositions ?? [], [positionsPayloadPositions]);
  const signals = useMemo(() => signalsPayloadSignals ?? [], [signalsPayloadSignals]);
  const trades = useMemo(() => toTradeHistoryRows(fills), [fills]);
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
  const selectedTrades = useMemo(
    () => trades.filter((trade) => trade.symbol.toUpperCase() === effectiveSymbol.toUpperCase()),
    [trades, effectiveSymbol],
  );
  const selectedTradeRows = useMemo<LiveTradeRow[]>(
    () =>
      selectedTrades.map((trade) => ({
        id: trade.id,
        time: trade.time,
        symbol: trade.symbol,
        side: trade.side,
        size: trade.size,
        entryPrice: trade.entry,
        exitPrice: trade.exit,
        pnl: trade.pnl,
        pnlPct: null,
        exitReason: trade.exitReason,
        duration: null,
      })),
    [selectedTrades],
  );

  const headerStats = useMemo<AccountHeaderStats>(() => {
    // The account may not be loaded (or the fetch failed): an unknown
    // balance is null, never a measured $0.00 — and it must not become the
    // base of the daily percent either (G22).
    const currentBalance = account?.balance ?? null;
    // An open position whose unrealized P&L the broker did not state is
    // unknown, not zero: it makes equity and the P&L totals unknown too
    // (G22), the same rule the closed-trade leg already follows.
    const unknownUnrealizedCount = positions.filter((position) =>
      unrealizedPnlIsUnknown(position.unrealized_pnl),
    ).length;
    const unrealizedPnl =
      unknownUnrealizedCount > 0
        ? null
        : positions.reduce((sum, row) => sum + asFinite(row.unrealized_pnl, 0), 0);
    // Positions not yet loaded (or the fetch failed) are unknown, not an
    // empty book: equity cannot be claimed measured from the balance alone.
    const positionsKnown = positionsPayload !== undefined;
    const currentEquity = headerEquity(
      currentBalance,
      unrealizedPnl,
      positions.length,
      positionsKnown,
    );
    // A trade whose exit price was unknown maps to pnl: null; summing it as
    // zero would report a smaller, wrong-looking total as if it were real
    // (#124). One unknown PnL makes the whole reduction unknown (G22).
    const closedSummary = closedTradePnlSummary(trades);
    const unknownPnlCount = closedSummary.unknownCount;
    const missingReasons: string[] = [];
    if (unknownPnlCount > 0) {
      const legs = closedSummary.unknownLegs;
      missingReasons.push(
        `${unknownPnlCount} closed trade(s) have an unknown ${unknownLegLabel(legs)}`,
      );
    }
    if (unknownUnrealizedCount > 0) {
      missingReasons.push(
        `${unknownUnrealizedCount} open position(s) have an unknown unrealized P&L`,
      );
    }
    const pnlMissingReason = missingReasons.length > 0 ? missingReasons.join("; ") : null;
    const realizedPnl = closedSummary.total;
    const totalPnl =
      realizedPnl === null || unrealizedPnl === null ? null : realizedPnl + unrealizedPnl;

    const now = Date.now();
    const oneDayAgo = now - 24 * 60 * 60 * 1000;
    const dailyTrades = trades.filter((trade) => {
      const ts = Date.parse(trade.time);
      return Number.isFinite(ts) && ts >= oneDayAgo;
    });
    const dailySummary = closedTradePnlSummary(dailyTrades);
    const dailyPnl = dailySummary.total;
    const dailyPnlPct =
      dailyPnl === null || currentBalance === null
        ? null
        : (dailyPnl / Math.max(1, currentBalance - dailyPnl)) * 100;
    // The daily card's reason counts only the trades inside its own window;
    // reusing the all-time count would name trades the figure does not cover.
    const dailyLegs = dailySummary.unknownLegs;
    const dailyPnlReason =
      dailySummary.unknownCount > 0
        ? `${dailySummary.unknownCount} closed trade(s) in the last 24h have an unknown ${unknownLegLabel(dailyLegs)}`
        : pnlMissingReason;

    return {
      balance: currentBalance,
      equity: currentEquity,
      totalPnl: metricValue(totalPnl, pnlMissingReason),
      dailyPnl: metricValue(dailyPnl, dailyPnlReason),
      dailyPnlPct,
    };
  }, [account, positions, positionsPayload, trades]);


  // Markers are derived from the same filtered rows the chart and the trade
  // history show. Declared before the early returns: hooks must not be conditional.
  const markers = useMemo(
    () => buildTradeMarkers(selectedSignals, selectedTrades),
    [selectedSignals, selectedTrades],
  );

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
            value={headerStats.balance}
            format="currency"
            color={NEUTRAL_TEXT}
            title={headerStats.balance === null ? "account balance not loaded" : undefined}
          />
          <StatCard
            label="Equity"
            value={headerStats.equity}
            format="currency"
            color={NEUTRAL_TEXT}
            title={headerStats.equity === null ? "an open position has an unknown unrealized P&L" : undefined}
          />
          <StatCard
            label="Daily P&L"
            value={headerStats.dailyPnl.value}
            format="currency"
            subtitle={formatSignedPercent(headerStats.dailyPnlPct)}
            title={metricValueTooltip(headerStats.dailyPnl)}
          />
          <StatCard
            label="Total P&L"
            value={headerStats.totalPnl.value}
            format="currency"
            title={metricValueTooltip(headerStats.totalPnl)}
          />
          <StatCard
            label="Open positions"
            value={positions.length}
            format="number"
            subtitle={positionsFetching ? "Refreshing…" : "Live"}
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
            <CardHeader title="Open positions" description={String(positions.length)} />
            <CardBody>
              {positions.length === 0 ? (
                <EmptyState title="No open positions" />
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
          <CardHeader title="Signal log" description={`${signals.length} entries`} />
          <CardBody>
            {signals.length === 0 ? (
              <EmptyState title="No signal entries" />
            ) : (
              <LiveSignalLogTable signals={signals} loading={signalsFetching} />
            )}
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            title="Trade history"
            description={effectiveSymbol ? `${selectedTrades.length} for ${effectiveSymbol}` : "no symbol"}
          />
          <CardBody>
            {fillsError ? (
              <div role="alert" className="pb-3">
                <Notice tone="danger">Trade history refresh failed: {fillsError}</Notice>
              </div>
            ) : null}
            {selectedTrades.length === 0 ? (
              <EmptyState title="No completed trades" />
            ) : (
              <LiveTradesTable trades={selectedTradeRows} />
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

/** Equity is balance + unrealized P&L; unknown stays unknown (G22). */
function headerEquity(
  balance: number | null,
  unrealizedPnl: number | null,
  positionCount: number,
  positionsKnown: boolean,
): number | null {
  if (balance === null || !positionsKnown) return null;
  if (positionCount === 0) return balance;
  if (unrealizedPnl === null) return null;
  return balance + unrealizedPnl;
}

/** Anything that is not a finite number is an unstated unrealized P&L (G22). */
function unrealizedPnlIsUnknown(value: unknown): boolean {
  return typeof value !== "number" || !Number.isFinite(value);
}

function asFinite(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return numeric;
  }
  return fallback;
}
