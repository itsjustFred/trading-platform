import { useCallback, useMemo, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import type { PortfolioContribution, PortfolioDrawdownBasis, PortfolioTrade } from "../api/types";
import {
  deletePortfolio,
  getPortfolioContributions,
  getPortfolioDetail,
  getPortfolioTrades,
  renamePortfolio,
} from "../api/client";
import { requireMetricScale, toPercentPointsForKey } from "../api/metricScale";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { RenameModal } from "../components/RenameModal";
import { StatCard } from "../components/StatCard";
import { useToast } from "../components/toastContext";
import {
  ButtonLink,
  CHART_COLORS,
  ErrorState,
  PageBody,
  PageHeader,
  Spinner,
  Tabs,
  type EquityChartOverlay,
  type TabItem,
} from "../ui";
import { describeError } from "../lib/errorMessage";
import {
  formatRatioStat,
  isUnavailableStatValue,
  psrTone,
  sharpeTone,
  UNAVAILABLE_STAT_TEXT,
} from "../lib/statFormat";
import {
  componentEquitySeries,
  componentLabel,
  drawdownBasisNote,
  measuredNumber,
  toChartPoints,
  tradeChartLink,
  type CorrelationMatrix,
} from "../lib/portfolioMath";
import { formatPValue, pValueColor } from "../utils/stats";
import { PortfolioComponentsTab } from "../features/portfolios/PortfolioComponentsTab";
import { PortfolioContributionsPanel } from "../features/portfolios/PortfolioContributionsPanel";
import { PortfolioCorrelationTab } from "../features/portfolios/PortfolioCorrelationTab";
import { PortfolioDetailHeader } from "../features/portfolios/PortfolioDetailHeader";
import { PortfolioEquityCard } from "../features/portfolios/PortfolioEquityCard";
import {
  PortfolioTradesTab,
  type PortfolioTradeFilters,
} from "../features/portfolios/PortfolioTradesTab";
import type {
  ContributionGroupBy,
  ContributionSort,
} from "../features/portfolios/PortfolioContributionTable";

type DetailTab = "components" | "contributions" | "correlation" | "trades";

type PortfolioStatsView = {
  sharpe?: number | null;
  sortino?: number | null;
  cagr?: number | null;
  max_drawdown?: number | null;
  net_profit?: number | null;
  total_return?: number | null;
  win_rate?: number | null;
  psr?: number | null;
  p_value?: number | null;
  profit_factor?: number | null;
  correlation_matrix?: CorrelationMatrix;
  max_drawdown_basis?: PortfolioDrawdownBasis;
};

const EMPTY_STATS: PortfolioStatsView = {
  sharpe: null,
  sortino: null,
  cagr: null,
  max_drawdown: null,
  net_profit: null,
  total_return: null,
  win_rate: null,
  psr: null,
  p_value: null,
  profit_factor: null,
  correlation_matrix: {},
};

const DETAIL_TABS: readonly DetailTab[] = ["components", "contributions", "correlation", "trades"];
const GROUP_OPTIONS: readonly ContributionGroupBy[] = ["component", "strategy", "symbol", "timeframe"];

// Sortable contribution columns whose values are measurements - unmeasured
// (null) sorts after every measured value in both directions.
const NUMERIC_CONTRIBUTION_SORT_KEYS = new Set<keyof PortfolioContribution>([
  "return_contribution",
  "total_return",
  "drawdown_contribution",
  "sharpe_ratio",
  "psr",
  "p_value",
  "max_drawdown",
  "cagr",
  "win_rate",
  "trade_count",
  "pnl_total",
]);

function parseTab(value: string | null): DetailTab {
  return DETAIL_TABS.includes(value as DetailTab) ? (value as DetailTab) : "components";
}

function parseGroupBy(value: string | null): ContributionGroupBy {
  return GROUP_OPTIONS.includes(value as ContributionGroupBy)
    ? (value as ContributionGroupBy)
    : "component";
}

function filterUnique(values: string[]): string[] {
  return [...new Set(values.filter((value) => value.trim()))].sort((a, b) =>
    a.localeCompare(b),
  );
}

/**
 * Percent cell for a portfolio_contributions metric. The scale is the one the
 * payload declares; an unmeasured (null or non-finite) value renders "—",
 * never a fabricated 0.00%.
 */
function formatContributionPercent(
  value: number | null | undefined,
  key: "psr" | "max_drawdown" | "cagr" | "win_rate",
  digits = 2,
  options?: { prefix?: string },
): string {
  const points = toPercentPointsForKey("portfolio_contributions", key, value);
  if (points == null) return "—";
  return `${options?.prefix ?? ""}${points.toFixed(digits)}%`;
}

function contributionSharpeCell(row: PortfolioContribution): string {
  return row.sharpe_ratio != null ? Number(row.sharpe_ratio).toFixed(3) : UNAVAILABLE_STAT_TEXT;
}

function contributionWinRateCell(row: PortfolioContribution): string {
  return formatContributionPercent(row.win_rate, "win_rate", 2);
}

function sortContributionRows(
  rows: PortfolioContribution[],
  sort: ContributionSort,
): PortfolioContribution[] {
  const numericColumn = NUMERIC_CONTRIBUTION_SORT_KEYS.has(sort.key);
  return [...rows].sort((left, right) => {
    const leftNum = measuredNumber(left[sort.key]);
    const rightNum = measuredNumber(right[sort.key]);
    if (numericColumn) {
      if (leftNum === null && rightNum === null) return 0;
      if (leftNum === null) return 1;
      if (rightNum === null) return -1;
    }
    if (leftNum !== null && rightNum !== null) {
      return sort.direction === "asc" ? leftNum - rightNum : rightNum - leftNum;
    }
    const leftText = String(left[sort.key] ?? "");
    const rightText = String(right[sort.key] ?? "");
    return sort.direction === "asc"
      ? leftText.localeCompare(rightText)
      : rightText.localeCompare(leftText);
  });
}

export function PortfolioDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();

  const [deleting, setDeleting] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [showRenameModal, setShowRenameModal] = useState(false);
  const [savingRename, setSavingRename] = useState(false);
  const [renameError, setRenameError] = useState("");
  const [contributionSort, setContributionSort] = useState<ContributionSort>({
    key: "pnl_total",
    direction: "desc",
  });

  const tab = parseTab(searchParams.get("tab"));
  const groupBy = parseGroupBy(searchParams.get("group"));
  const strategyFilter = searchParams.get("strategy") ?? "";
  const symbolFilter = searchParams.get("symbol") ?? "";
  const timeframeFilter = searchParams.get("timeframe") ?? "";
  const showOverlays = searchParams.get("overlays") === "1";

  const detailQuery = useQuery({
    queryKey: ["portfolio-detail", id],
    queryFn: () => getPortfolioDetail(id as string),
    enabled: Boolean(id),
  });
  const activeGroup: ContributionGroupBy = tab === "contributions" ? groupBy : "component";
  const contributionsQuery = useQuery({
    queryKey: ["portfolio-contributions", id, activeGroup],
    queryFn: () => getPortfolioContributions(id as string, activeGroup),
    enabled: Boolean(id),
  });
  const tradesQuery = useQuery({
    queryKey: ["portfolio-trades", id, strategyFilter, symbolFilter, timeframeFilter],
    queryFn: () =>
      getPortfolioTrades(id as string, {
        strategy: strategyFilter || undefined,
        symbol: symbolFilter || undefined,
        timeframe: timeframeFilter || undefined,
      }),
    enabled: Boolean(id) && tab === "trades",
  });

  const detail = detailQuery.data ?? null;
  const components = useMemo(() => detail?.components ?? [], [detail]);
  const equity = useMemo(() => detail?.combined_equity ?? [], [detail]);
  const contributions = useMemo(
    () => contributionsQuery.data ?? [],
    [contributionsQuery.data],
  );
  const stats: PortfolioStatsView = detail?.combined_stats ?? EMPTY_STATS;
  const matrix = stats.correlation_matrix ?? {};
  const drawdownNote = drawdownBasisNote(stats.max_drawdown_basis, (componentId) => {
    const component = components.find((item) => item.component_id === componentId);
    return component ? componentLabel(component) : componentId;
  });

  const chartPoints = useMemo(() => toChartPoints(equity), [equity]);
  const overlays = useMemo<EquityChartOverlay[]>(() => {
    const list: EquityChartOverlay[] = [];
    components.forEach((component, index) => {
      const series = componentEquitySeries(component);
      if (series.length < 2) return;
      const points = toChartPoints(series);
      if (points.length < 2) return;
      list.push({
        label: componentLabel(component),
        data: points,
        rebase: true,
        color: CHART_COLORS.palette[index % CHART_COLORS.palette.length],
      });
    });
    return list;
  }, [components]);

  const sortedContributions = useMemo(
    () => sortContributionRows(contributions, contributionSort),
    [contributions, contributionSort],
  );

  const tradeOptions = useMemo(() => {
    const trades = tradesQuery.data ?? detail?.trades ?? [];
    return {
      strategies: filterUnique([
        ...components.map((item) => String(item.strategy_name || "")),
        ...trades.map((item) => String(item.strategy_name || item.strategy || "")),
      ]),
      symbols: filterUnique([
        ...components.map((item) => String(item.symbol || "").toUpperCase()),
        ...trades.map((item) => String(item.symbol || "").toUpperCase()),
      ]),
      timeframes: filterUnique([
        ...components.map((item) => String(item.timeframe || "")),
        ...trades.map((item) => String(item.timeframe || "")),
      ]),
    };
  }, [components, detail, tradesQuery.data]);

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

  const handleSortKey = (key: keyof PortfolioContribution) => {
    setContributionSort((current) =>
      current.key === key
        ? { key, direction: current.direction === "asc" ? "desc" : "asc" }
        : { key, direction: "desc" },
    );
  };

  const handleRename = async (nextName: string) => {
    if (!id) return;
    setSavingRename(true);
    setRenameError("");
    try {
      await renamePortfolio(id, nextName);
      await detailQuery.refetch();
      setShowRenameModal(false);
    } catch (error: unknown) {
      setRenameError(describeError(error, "Failed to rename portfolio"));
    } finally {
      setSavingRename(false);
    }
  };

  const handleDelete = async () => {
    if (!id || deleting) return;
    setDeleting(true);
    try {
      await deletePortfolio(id);
      showToast("Portfolio deleted.", "success");
      navigate("/portfolios", { replace: true });
    } catch (error: unknown) {
      showToast(describeError(error, "Failed to delete portfolio"), "error");
      setDeleting(false);
      setConfirmDeleteOpen(false);
    }
  };

  const handleTradeClick = (trade: PortfolioTrade) => {
    const target = tradeChartLink(trade);
    if (!target) {
      showToast("Trade has no linked backtest chart.", "error");
      return;
    }
    navigate(target);
  };

  if (detailQuery.isPending) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader
          title="Portfolio"
          actions={
            <ButtonLink to="/portfolios" variant="outline">
              Back
            </ButtonLink>
          }
        />
        <PageBody>
          <Spinner label="Loading portfolio…" />
        </PageBody>
      </div>
    );
  }

  if (detailQuery.isError || !detail) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader
          title="Portfolio"
          actions={
            <ButtonLink to="/portfolios" variant="outline">
              Back
            </ButtonLink>
          }
        />
        <PageBody>
          <ErrorState
            title="Could not load portfolio"
            error={describeError(detailQuery.error, "Portfolio not found")}
            action={
              <ButtonLink to="/portfolios" variant="outline">
                Back to portfolios
              </ButtonLink>
            }
          />
        </PageBody>
      </div>
    );
  }

  const tabItems: TabItem<DetailTab>[] = [
    { value: "components", label: "Components", count: components.length },
    { value: "contributions", label: "Contributions" },
    { value: "correlation", label: "Correlation" },
    { value: "trades", label: "Trades", count: detail.trades?.length ?? 0 },
  ];
  const tradeFilters: PortfolioTradeFilters = {
    strategy: strategyFilter,
    symbol: symbolFilter,
    timeframe: timeframeFilter,
  };

  return (
    <div className="flex min-h-full flex-col">
      <PortfolioDetailHeader
        name={detail.name || id || ""}
        componentCount={components.length}
        createdAt={detail.created_at}
        deleting={deleting}
        onRename={() => setShowRenameModal(true)}
        onDelete={() => setConfirmDeleteOpen(true)}
      />

      <PageBody>
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
          <StatCard
            label="Total Return"
            value={stats.total_return}
            format="percent"
            percentScale={requireMetricScale("portfolio_combined_stats", "total_return")}
          />
          <StatCard
            label="Net Profit"
            value={stats.net_profit}
            format="currency"
            subtitle="from the combined equity curve"
            title="Combined equity end minus start. It can differ from the sum of the trade P&L shown in the Trades tab (open or unrealised P&L and rounding are in the equity curve)."
          />
          <StatCard
            label="Sharpe (higher = better)"
            value={formatRatioStat(stats.sharpe)}
            color={sharpeTone(stats.sharpe)}
          />
          <StatCard
            label="Sortino (higher = better)"
            value={formatRatioStat(stats.sortino)}
          />
          <StatCard
            label="CAGR (higher = better)"
            value={stats.cagr}
            format="percent"
            percentScale={requireMetricScale("portfolio_combined_stats", "cagr")}
          />
          <StatCard
            label="PSR (higher = better)"
            value={stats.psr}
            format="percent"
            percentScale={requireMetricScale("portfolio_combined_stats", "psr")}
            color={psrTone(stats.psr) ?? "var(--color-text-muted)"}
          />
          <StatCard
            label="p-Value (lower = better)"
            value={stats.p_value == null ? UNAVAILABLE_STAT_TEXT : formatPValue(stats.p_value)}
            color={pValueColor(stats.p_value)}
          />
          <StatCard
            label="Max DD (lower = better)"
            value={stats.max_drawdown}
            format="percent"
            percentScale={requireMetricScale("portfolio_combined_stats", "max_drawdown")}
            color="var(--color-destructive)"
            subtitle={drawdownNote?.subtitle}
            title={drawdownNote?.title}
          />
          <StatCard
            label="Win Rate (higher = better)"
            value={stats.win_rate}
            format="percent"
            percentScale={requireMetricScale("portfolio_combined_stats", "win_rate")}
            color={
              isUnavailableStatValue(stats.win_rate)
                ? undefined
                : Number(stats.win_rate) >= 0.5
                  ? "var(--color-success)"
                  : "var(--color-destructive)"
            }
          />
          <StatCard
            label="Profit Factor (higher = better)"
            value={formatRatioStat(stats.profit_factor, 2)}
            title="Gross profit divided by gross loss over the combined trades."
          />
        </div>

        <PortfolioEquityCard
          chartPoints={chartPoints}
          overlays={overlays}
          showOverlays={showOverlays}
          onToggleOverlays={(checked) => updateParam("overlays", checked ? "1" : "")}
          componentCount={components.length}
          tradedSymbols={tradeOptions.symbols}
        />

        <div>
          <Tabs<DetailTab>
            items={tabItems}
            value={tab}
            onChange={(value) => updateParam("tab", value)}
          />
        </div>

        {tab === "components" ? (
          <PortfolioComponentsTab
            components={components}
            contributions={contributions}
          />
        ) : null}

        {tab === "contributions" ? (
          <PortfolioContributionsPanel
            groupBy={groupBy}
            onGroupChange={(value) => updateParam("group", value)}
            loading={contributionsQuery.isPending}
            error={
              contributionsQuery.isError
                ? describeError(contributionsQuery.error, "Failed to load contributions")
                : ""
            }
            rows={sortedContributions}
            sort={contributionSort}
            onSort={handleSortKey}
            formatPercentCell={formatContributionPercent}
            sharpeCell={contributionSharpeCell}
            winRateCell={contributionWinRateCell}
          />
        ) : null}

        {tab === "correlation" ? (
          <PortfolioCorrelationTab matrix={matrix} components={components} />
        ) : null}

        {tab === "trades" ? (
          <PortfolioTradesTab
            trades={tradesQuery.data ?? []}
            loading={tradesQuery.isPending}
            error={
              tradesQuery.isError
                ? describeError(tradesQuery.error, "Failed to load trades")
                : ""
            }
            options={tradeOptions}
            filters={tradeFilters}
            onFilterChange={(key, value) => updateParam(key, value)}
            onTradeClick={handleTradeClick}
          />
        ) : null}

        <RenameModal
          open={showRenameModal}
          title="Rename portfolio"
          label="Portfolio name"
          value={detail.name || id || ""}
          helperText={
            renameError ||
            "This updates the portfolio display name without changing its ID."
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
          title="Delete portfolio?"
          message="Delete this portfolio? This cannot be undone."
          confirmLabel="Delete"
          busy={deleting}
          busyLabel="Deleting..."
        />
      </PageBody>
    </div>
  );
}
