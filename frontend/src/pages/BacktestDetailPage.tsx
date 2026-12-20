import { useCallback, useMemo, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";

import {
  deleteBacktest,
  getBacktestCapm,
  getBacktestEquity,
  getBacktestInfo,
  getBacktestStats,
  getBacktestTrades,
  getBenchmark,
  renameBacktest,
} from "../api/client";
import { requireMetricScale } from "../api/metricScale";
import type { BacktestStats } from "../api/types";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { RenameModal } from "../components/RenameModal";
import { StatCard } from "../components/StatCard";
import { useToast } from "../components/toastContext";
import {
  ButtonLink,
  ErrorState,
  Notice,
  PageBody,
  PageHeader,
  Spinner,
  Tabs,
  type TabItem,
} from "../ui";
import { describeError } from "../lib/errorMessage";
import { missingReasonFor } from "../lib/metricValue";
import {
  formatFixed,
  formatRatioStat,
  formatSignedUsd,
  isUnavailableStatValue,
  psrTone,
  sharpeTone,
  UNAVAILABLE_STAT_TEXT,
} from "../lib/statFormat";
import { formatPValue, pValueColor } from "../utils/stats";
import {
  breakerCountersFromStats,
  extractBacktestConfig,
  parseBacktestDetailTab,
  parseTradePage,
  toEquityPoints,
  type BacktestDetailTab,
} from "../lib/backtestDetail";
import { BacktestCapmTab } from "../features/backtest-detail/BacktestCapmTab";
import { BacktestConfigTab } from "../features/backtest-detail/BacktestConfigTab";
import { BacktestDetailHeader } from "../features/backtest-detail/BacktestDetailHeader";
import { BacktestEquityCard } from "../features/backtest-detail/BacktestEquityCard";
import { BacktestTradeStatsTab } from "../features/backtest-detail/BacktestTradeStatsTab";
import { BacktestTradesTab } from "../features/backtest-detail/BacktestTradesTab";

const TRADE_PAGE_SIZE = 100;

function profitFactorTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 1
    ? "var(--color-success)"
    : "var(--color-destructive)";
}

function winRateTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 50
    ? "var(--color-success)"
    : "var(--color-destructive)";
}

function sortinoTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 1
    ? "var(--color-success)"
    : "var(--color-warning)";
}

function calmarTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 1
    ? "var(--color-success)"
    : "var(--color-warning)";
}

function toNumberOrNull(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

export function BacktestDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();

  const [benchmarkSymbol, setBenchmarkSymbol] = useState("");
  const [showRenameModal, setShowRenameModal] = useState(false);
  const [savingRename, setSavingRename] = useState(false);
  const [renameError, setRenameError] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);

  const tab = parseBacktestDetailTab(searchParams.get("tab"));
  const tradePage = parseTradePage(searchParams.get("page"));

  const updateParam = useCallback(
    (key: string, value: string) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          if (value) next.set(key, value);
          else next.delete(key);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const infoQuery = useQuery({
    queryKey: ["backtest-info", id],
    queryFn: () => getBacktestInfo(id as string),
    enabled: Boolean(id),
  });
  const statsQuery = useQuery({
    queryKey: ["backtest-stats", id],
    queryFn: () => getBacktestStats(id as string),
    enabled: Boolean(id),
  });
  const equityQuery = useQuery({
    queryKey: ["backtest-equity", id],
    queryFn: () =>
      getBacktestEquity(id as string, { max_points: 4000, sampling: "minmax" }),
    enabled: Boolean(id),
  });
  const tradesQuery = useQuery({
    queryKey: ["backtest-trades", id, tradePage],
    queryFn: () =>
      getBacktestTrades(id as string, {
        offset: (tradePage - 1) * TRADE_PAGE_SIZE,
        limit: TRADE_PAGE_SIZE,
      }),
    enabled: Boolean(id),
    placeholderData: keepPreviousData,
  });

  const info = infoQuery.data ?? null;
  const stats: BacktestStats | null = statsQuery.data ?? null;
  const start = info?.timeframe?.start?.slice(0, 10) || "";
  const end = info?.timeframe?.end?.slice(0, 10) || "";

  const benchmarkQuery = useQuery({
    queryKey: ["benchmark", benchmarkSymbol, start, end],
    queryFn: () => getBenchmark(benchmarkSymbol, start, end),
    enabled: Boolean(benchmarkSymbol && info),
    retry: false,
  });
  const capmQuery = useQuery({
    queryKey: ["backtest-capm", id, benchmarkSymbol],
    queryFn: () => getBacktestCapm(id as string, benchmarkSymbol || undefined),
    enabled: Boolean(id && info),
    retry: false,
  });

  const equityPoints = useMemo(
    () => toEquityPoints(equityQuery.data),
    [equityQuery.data],
  );
  const benchmarkPoints = useMemo(
    () => toEquityPoints(benchmarkQuery.data?.equity),
    [benchmarkQuery.data],
  );

  const trades = tradesQuery.data ?? [];
  const hasTrades =
    (typeof stats?.total_trades === "number"
      ? stats.total_trades
      : info?.trade_count ?? 0) > 0;
  const hasMoreTrades = trades.length >= TRADE_PAGE_SIZE;

  // Whole-backtest figures come from the stats payload; the loaded trade
  // table is a single page (TRADE_PAGE_SIZE rows), so page-derived values
  // must be labeled as page-scoped, never presented as whole-backtest stats.
  const statsAreWholeBacktest =
    typeof stats?.winners === "number" &&
    typeof stats?.losers === "number" &&
    typeof stats?.total_trades === "number" &&
    (stats.total_trades ?? 0) <= trades.length;
  const totalTradesFromStats =
    typeof stats?.total_trades === "number" ? stats.total_trades : trades.length;
  const totalPnlFromStats =
    typeof stats?.net_profit === "number"
      ? stats.net_profit
      : stats?.net_profit === null
        ? // The producer declared the figure unmeasurable; summing an empty
          // trade page would publish that absence as a measured $0.
          null
        : trades.reduce((sum, trade) => sum + (trade.pnl || 0), 0);
  // Fallback only when the stats payload omits the average: net profit over
  // the reported trade count. An explicit null is "unmeasured" - deriving a
  // number from it would publish the absence as a measurement.
  const canDeriveAvgPnl =
    typeof stats?.total_trades === "number" && stats.total_trades > 0;
  let avgPnlFromStats: number | null = null;
  if (typeof stats?.avg_trade_pnl === "number") {
    avgPnlFromStats = stats.avg_trade_pnl;
  } else if (
    stats &&
    stats.avg_trade_pnl !== null &&
    canDeriveAvgPnl &&
    totalPnlFromStats !== null
  ) {
    avgPnlFromStats = totalPnlFromStats / (stats.total_trades as number);
  }
  const wholeBacktestStats = {
    totalPnl: totalPnlFromStats,
    totalTrades: totalTradesFromStats,
    wins:
      typeof stats?.winners === "number"
        ? stats.winners
        : trades.filter((t) => t.pnl > 0).length,
    losses:
      typeof stats?.losers === "number"
        ? stats.losers
        : trades.filter((t) => t.pnl <= 0).length,
    avgPnl: avgPnlFromStats,
    bestTrade: typeof stats?.best_trade === "number" ? stats.best_trade : null,
    worstTrade: typeof stats?.worst_trade === "number" ? stats.worst_trade : null,
  };
  const tradeStats = {
    ...wholeBacktestStats,
    // Page-scoped observations from the loaded table only.
    longTrades: trades.filter((trade) => trade.direction === "LONG").length,
    shortTrades: trades.filter((trade) => trade.direction === "SHORT").length,
    pageTrades: trades.length,
    statsAreWholeBacktest,
  };
  const bestTradeText =
    tradeStats.bestTrade != null
      ? formatSignedUsd(tradeStats.bestTrade)
      : UNAVAILABLE_STAT_TEXT;
  const worstTradeText =
    tradeStats.worstTrade != null
      ? formatSignedUsd(tradeStats.worstTrade)
      : UNAVAILABLE_STAT_TEXT;
  const avgWin =
    toNumberOrNull(stats?.avg_winner) ?? toNumberOrNull(stats?.avg_win);
  const avgLoss =
    toNumberOrNull(stats?.avg_loser) ?? toNumberOrNull(stats?.avg_loss);
  const avgBarsHeld = toNumberOrNull(stats?.avg_bars_held);
  const pageScopedNote = `long/short counts cover the ${tradeStats.pageTrades} loaded trades of ${tradeStats.totalTrades}`;

  const counters = useMemo(() => breakerCountersFromStats(stats), [stats]);
  const config = useMemo(
    () => (info ? extractBacktestConfig(info, stats) : null),
    [info, stats],
  );

  const handleRename = async (nextTitle: string) => {
    if (!id) return;
    setSavingRename(true);
    setRenameError("");
    try {
      await renameBacktest(id, nextTitle);
      await infoQuery.refetch();
      setShowRenameModal(false);
    } catch (renameIssue: unknown) {
      setRenameError(describeError(renameIssue, "Could not rename backtest"));
    } finally {
      setSavingRename(false);
    }
  };

  const handleDelete = async () => {
    if (!id || deleting) return;
    setDeleting(true);
    try {
      await deleteBacktest(id);
      showToast("Backtest deleted.", "success");
      navigate("/backtests", { replace: true });
    } catch (error_: unknown) {
      showToast(describeError(error_, "Could not delete backtest"), "error");
      setDeleting(false);
      setConfirmDeleteOpen(false);
    }
  };

  if (!id || infoQuery.isPending) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader
          title="Backtest"
          actions={
            <ButtonLink to="/backtests" variant="outline">
              Back
            </ButtonLink>
          }
        />
        <PageBody>
          <Spinner label="Loading backtest…" />
        </PageBody>
      </div>
    );
  }

  if (infoQuery.isError || !info) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader
          title="Backtest"
          actions={
            <ButtonLink to="/backtests" variant="outline">
              Back
            </ButtonLink>
          }
        />
        <PageBody>
          <ErrorState
            title="Could not load backtest"
            error={describeError(infoQuery.error, "Backtest not found")}
            action={
              <ButtonLink to="/backtests" variant="outline">
                Back to backtests
              </ButtonLink>
            }
          />
        </PageBody>
      </div>
    );
  }

  const tabItems: TabItem<BacktestDetailTab>[] = [
    {
      value: "trades",
      label: "Trades",
      count: typeof stats?.total_trades === "number" ? stats.total_trades : info.trade_count,
    },
    { value: "stats", label: "Trade stats" },
    { value: "capm", label: "CAPM" },
    { value: "config", label: "Config" },
  ];

  return (
    <div className="flex min-h-full flex-col">
      <BacktestDetailHeader
        info={info}
        hasTrades={hasTrades}
        deleting={deleting}
        onRename={() => setShowRenameModal(true)}
        onDelete={() => setConfirmDeleteOpen(true)}
      />

      <PageBody>
        {stats?.ruined === true ? (
          <div role="alert" data-testid="ruined-badge">
            <Notice tone="danger">
              <span className="font-semibold">
                RUINED: equity reached zero
                {typeof stats.ruin_time === "string" && stats.ruin_time
                  ? ` at ${stats.ruin_time}`
                  : ""}
                .
              </span>{" "}
              Metrics stop at that point; return ratios are undefined.
            </Notice>
          </div>
        ) : null}

        {statsQuery.isError ? (
          <ErrorState
            title="Could not load backtest stats"
            error={describeError(statsQuery.error, "Stats not available")}
          />
        ) : !stats ? (
          <Spinner label="Loading metrics…" />
        ) : (
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
            <StatCard
              label="Net PnL"
              value={stats.net_profit}
              title={missingReasonFor(stats.missing_reasons, "net_profit") ?? undefined}
              format="currency"
            />
            <StatCard
              label="Return %"
              value={stats.net_profit_pct}
              title={missingReasonFor(stats.missing_reasons, "net_profit_pct") ?? undefined}
              format="percent"
              percentScale={requireMetricScale("backtest_stats", "net_profit_pct")}
            />
            <StatCard
              label="CAGR (higher = better)"
              value={stats.cagr}
              title={missingReasonFor(stats.missing_reasons, "cagr") ?? undefined}
              format="percent"
              percentScale={requireMetricScale("backtest_stats", "cagr")}
            />
            <StatCard
              label="Sharpe (higher = better)"
              value={formatRatioStat(stats.sharpe)}
              title={missingReasonFor(stats.missing_reasons, "sharpe") ?? undefined}
              color={sharpeTone(stats.sharpe)}
            />
            <StatCard
              label="Sortino (higher = better)"
              value={formatRatioStat(stats.sortino)}
              title={missingReasonFor(stats.missing_reasons, "sortino") ?? undefined}
              color={sortinoTone(stats.sortino)}
            />
            <StatCard
              label="PSR (higher = better)"
              value={stats.psr}
              format="percent"
              percentScale={requireMetricScale("backtest_stats", "psr")}
              title={missingReasonFor(stats.missing_reasons, "psr") ?? undefined}
              color={psrTone(stats.psr) ?? "var(--color-text-muted)"}
            />
            <StatCard
              label="p-Value (lower = better)"
              value={formatPValue(stats.p_value)}
              title={missingReasonFor(stats.missing_reasons, "p_value") ?? undefined}
              color={pValueColor(stats.p_value)}
            />
            <StatCard
              label="Max DD (lower = better)"
              value={stats.max_drawdown_pct}
              title={missingReasonFor(stats.missing_reasons, "max_drawdown_pct") ?? undefined}
              format="percent"
              percentScale={requireMetricScale("backtest_stats", "max_drawdown_pct")}
              color={
                stats.max_drawdown_pct == null
                  ? undefined
                  : "var(--color-destructive)"
              }
            />
            <StatCard
              label="Win rate (higher = better)"
              value={stats.win_rate}
              format="percent"
              percentScale={requireMetricScale("backtest_stats", "win_rate")}
              color={winRateTone(stats.win_rate)}
              title={missingReasonFor(stats.missing_reasons, "win_rate") ?? undefined}
            />
            <StatCard
              label="Profit factor"
              value={formatFixed(stats.profit_factor, 2)}
              color={profitFactorTone(stats.profit_factor)}
              title={missingReasonFor(stats.missing_reasons, "profit_factor") ?? undefined}
            />
            <StatCard
              label="Trades"
              value={stats.total_trades}
              format="number"
            />
            <StatCard
              label="Calmar"
              value={formatFixed(stats.calmar, 2)}
              color={calmarTone(stats.calmar)}
              title={missingReasonFor(stats.missing_reasons, "calmar") ?? undefined}
            />
          </div>
        )}

        <BacktestEquityCard
          points={equityPoints}
          loading={equityQuery.isPending}
          error={
            equityQuery.isError
              ? describeError(equityQuery.error, "Could not load equity curve")
              : ""
          }
          benchmarkPoints={benchmarkPoints}
          benchmarkSymbol={benchmarkSymbol}
          benchmarkLoading={Boolean(benchmarkSymbol) && benchmarkQuery.isFetching}
          benchmarkError={
            benchmarkQuery.isError
              ? describeError(
                  benchmarkQuery.error,
                  `Could not load ${benchmarkSymbol} benchmark`,
                )
              : ""
          }
          onBenchmarkChange={setBenchmarkSymbol}
        />

        <div>
          <Tabs<BacktestDetailTab>
            items={tabItems}
            value={tab}
            onChange={(value) => updateParam("tab", value)}
          />
        </div>

        {tab === "trades" ? (
          <BacktestTradesTab
            backtestId={id}
            trades={trades}
            loading={tradesQuery.isFetching}
            error={
              tradesQuery.isError
                ? describeError(tradesQuery.error, "Could not load trades")
                : ""
            }
            page={tradePage}
            pageSize={TRADE_PAGE_SIZE}
            hasMore={hasMoreTrades}
            onPageChange={(nextPage) =>
              updateParam("page", nextPage > 1 ? String(nextPage) : "")
            }
          />
        ) : null}

        {tab === "stats" ? (
          <BacktestTradeStatsTab
            summary={{
              totalTrades: tradeStats.totalTrades,
              longTrades: tradeStats.longTrades,
              shortTrades: tradeStats.shortTrades,
              pageTrades: tradeStats.pageTrades,
              statsAreWholeBacktest: tradeStats.statsAreWholeBacktest,
              wins: tradeStats.wins,
              losses: tradeStats.losses,
              totalPnl: tradeStats.totalPnl,
              avgPnl: tradeStats.avgPnl,
              bestTradeText,
              worstTradeText,
              avgWin,
              avgLoss,
              avgHoldText:
                avgBarsHeld === null
                  ? UNAVAILABLE_STAT_TEXT
                  : `${avgBarsHeld.toFixed(1)} bars`,
              pageScopedNote,
            }}
            counters={counters}
          />
        ) : null}

        {tab === "capm" ? (
          <BacktestCapmTab
            loading={capmQuery.isFetching}
            error={
              capmQuery.isError
                ? describeError(capmQuery.error, "Could not load CAPM data")
                : ""
            }
            data={capmQuery.data ?? null}
            fallbackBenchmark={benchmarkSymbol || info.symbols?.[0] || ""}
          />
        ) : null}

        {tab === "config" && config ? (
          <BacktestConfigTab config={config} counters={counters} />
        ) : null}

        <RenameModal
          open={showRenameModal}
          title="Rename backtest"
          label="Backtest title"
          value={info.title || info.strategy_display_name || info.strategy || id}
          helperText={
            renameError ||
            "This updates the backtest's display title stored in meta.notes without changing its ID."
          }
          saving={savingRename}
          onClose={() => {
            setShowRenameModal(false);
            setRenameError("");
          }}
          onSave={handleRename}
        />
        <ConfirmDialog
          open={confirmDeleteOpen}
          onClose={() => setConfirmDeleteOpen(false)}
          onConfirm={() => void handleDelete()}
          title="Delete backtest?"
          message="Delete this backtest? This cannot be undone."
          confirmLabel="Delete"
          busy={deleting}
          busyLabel="Deleting..."
        />
      </PageBody>
    </div>
  );
}
