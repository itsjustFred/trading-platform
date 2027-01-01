/**
 * Pure portfolio helpers: equity/return correlation, correlation-matrix
 * mapping, list metric scaling, backtest filtering and create-form payload
 * mapping. No React and no API calls so `node --test` can cover it directly.
 */

// Explicit `.ts` so `node --test` can load this module directly.
import {
  requireMetricScale,
  toPercentPoints,
  toPercentPointsForKey,
} from "../api/metricScale.ts";
import type {
  BacktestMetadataItem,
  PortfolioComponent,
  PortfolioContribution,
  PortfolioDrawdownBasis,
  PortfolioSummary,
  PortfolioTrade,
} from "../api/types.ts";

export type CorrelationMatrix = Record<string, Record<string, number>>;

export interface EquitySeriesPoint {
  time: string | number;
  equity: number;
}

export interface ChartPoint {
  time: number;
  equity: number;
}

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

/** Coerce a raw metric to a finite number, keeping unknown as null. */
export function measuredNumber(value: unknown): number | null {
  return toFiniteNumber(value);
}

function clampCorrelation(value: number): number {
  return Math.min(1, Math.max(-1, value));
}

function readEquityArray(
  raw: unknown,
): ReadonlyArray<Record<string, unknown>> | null {
  if (!Array.isArray(raw)) return null;
  const points: Record<string, unknown>[] = [];
  for (const item of raw) {
    if (item && typeof item === "object") {
      points.push(item as Record<string, unknown>);
    }
  }
  return points;
}

/** Equity series a component payload may carry, if any. */
export function componentEquitySeries(
  component: Partial<PortfolioComponent> & {
    equity?: unknown;
    equity_curve?: unknown;
  },
): EquitySeriesPoint[] {
  const raw =
    readEquityArray(component.equity) ?? readEquityArray(component.equity_curve);
  if (!raw) return [];
  const series: EquitySeriesPoint[] = [];
  for (const point of raw) {
    const time = point.time ?? point.date ?? point.timestamp;
    const equity = toFiniteNumber(point.equity ?? point.value);
    if (
      (typeof time === "string" || typeof time === "number") &&
      equity !== null
    ) {
      series.push({ time, equity });
    }
  }
  return series;
}

/** Combined equity payload -> chart points (unix seconds). */
export function toChartPoints(
  points: ReadonlyArray<Partial<EquitySeriesPoint>> | null | undefined,
): ChartPoint[] {
  if (!Array.isArray(points)) return [];
  const chart: ChartPoint[] = [];
  for (const point of points) {
    const equity = toFiniteNumber(point?.equity);
    if (equity === null) continue;
    let seconds: number | null = null;
    if (typeof point.time === "number" && Number.isFinite(point.time)) {
      seconds = Math.abs(point.time) < 1e12 ? point.time : point.time / 1000;
    } else if (typeof point.time === "string") {
      const parsed = Date.parse(point.time);
      if (Number.isFinite(parsed)) seconds = parsed / 1000;
    }
    if (seconds === null || !Number.isFinite(seconds)) continue;
    chart.push({ time: Math.trunc(seconds), equity });
  }
  return chart;
}

function matrixValue(
  matrix: CorrelationMatrix,
  row: string,
  column: string,
): number | null {
  const direct = toFiniteNumber(matrix[row]?.[column]);
  if (direct !== null) return direct;
  return toFiniteNumber(matrix[column]?.[row]);
}

/** A finite cell from the correlation matrix, or null when unmeasured. */
export function correlationMatrixCell(
  matrix: CorrelationMatrix | null | undefined,
  row: string,
  column: string,
): number | null {
  if (!matrix) return null;
  const value = matrixValue(matrix, row, column);
  return value === null ? null : clampCorrelation(value);
}

/** Ordered keys for the heatmap: component ids first, then extra matrix keys. */
export function correlationMatrixKeys(
  matrix: CorrelationMatrix | null | undefined,
  components: ReadonlyArray<Partial<PortfolioComponent>>,
): string[] {
  const keys: string[] = [];
  const seen = new Set<string>();
  for (const component of components) {
    const id = String(component.component_id || "").trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    keys.push(id);
  }
  for (const key of Object.keys(matrix ?? {})) {
    if (seen.has(key)) continue;
    seen.add(key);
    keys.push(key);
  }
  return keys;
}

/** Component return contribution in percent points, or null when absent. */
export function componentReturnPoints(
  component: Partial<PortfolioComponent>,
): number | null {
  const fraction = toFiniteNumber(component.return_contribution);
  if (fraction !== null) {
    return toPercentPoints(fraction, requireMetricScale("portfolio_summary", "total_return"));
  }
  const points = toFiniteNumber(component.return_contribution_pct);
  return points === null ? null : points;
}

/** Sharpe for a component: contribution fold first, then the component itself. */
export function componentSharpe(
  component: Partial<PortfolioComponent> & { sharpe_ratio?: unknown },
  contribution?: PortfolioContribution | null,
): number | null {
  return (
    toFiniteNumber(contribution?.sharpe_ratio) ??
    toFiniteNumber(component.sharpe_ratio)
  );
}

/** Component max drawdown magnitude in percent points, or null. */
export function componentMaxDrawdownPoints(
  contribution?: PortfolioContribution | null,
): number | null {
  const raw = toFiniteNumber(contribution?.max_drawdown);
  if (raw === null) return null;
  return toPercentPointsForKey(
    "portfolio_contributions",
    "max_drawdown",
    Math.abs(raw),
  );
}

export interface PortfolioListMetricsView {
  totalReturn: number | null;
  cagr: number | null;
  sharpe: number | null;
  psr: number | null;
  pValue: number | null;
  maxDrawdown: number | null;
  trades: number | null;
}

/**
 * List-row metrics in display units (percent points for percent metrics,
 * raw ratios for Sharpe/p-value). Unknown stays null; never coerced to 0.
 */
export function portfolioSummaryMetrics(
  summary: Partial<PortfolioSummary>,
): PortfolioListMetricsView {
  const totalReturn = toPercentPointsForKey(
    "portfolio_summary",
    "total_return",
    measuredNumber(summary.total_return),
  );
  const cagr = toPercentPointsForKey(
    "portfolio_summary",
    "cagr",
    measuredNumber(summary.cagr),
  );
  const sharpe =
    measuredNumber(summary.sharpe_ratio) ?? measuredNumber(summary.sharpe);
  const psr = toPercentPointsForKey(
    "portfolio_summary",
    "psr",
    measuredNumber(summary.psr),
  );
  const pValue = measuredNumber(summary.p_value);
  const maxDrawdownPct = measuredNumber(summary.max_drawdown_pct);
  const maxDrawdownRaw = measuredNumber(summary.max_drawdown);
  const maxDrawdown =
    maxDrawdownPct !== null
      ? maxDrawdownPct
      : maxDrawdownRaw !== null
        ? toPercentPointsForKey(
            "portfolio_summary",
            "max_drawdown",
            Math.abs(maxDrawdownRaw),
          )
        : null;
  const trades = measuredNumber(summary.trade_count);
  return {
    totalReturn,
    cagr,
    sharpe,
    psr,
    pValue,
    maxDrawdown,
    trades,
  };
}

function extractLabels(value: unknown, key: "strategy_name" | "symbol"): string[] {
  if (!Array.isArray(value)) return [];
  const labels: string[] = [];
  for (const item of value) {
    if (typeof item === "string" && item.trim()) {
      labels.push(item.trim());
      continue;
    }
    if (item && typeof item === "object") {
      const record = item as Record<string, unknown>;
      const candidate = record[key] ?? record.name;
      if (typeof candidate === "string" && candidate.trim()) {
        labels.push(candidate.trim());
      }
    }
  }
  return [...new Set(labels)];
}

/** Optional compact strategy/symbol chips if a list payload includes them. */
export function summaryChips(summary: Partial<PortfolioSummary>): {
  strategies: string[];
  symbols: string[];
} {
  const extra = summary as Partial<PortfolioSummary> & {
    strategies?: unknown;
    symbols?: unknown;
  };
  return {
    strategies: extractLabels(extra.strategies, "strategy_name"),
    symbols: extractLabels(extra.symbols, "symbol"),
  };
}

/**
 * Number of components in the portfolio, or null when unknown. The list
 * payload carries `strategy_count` only (no names or symbols), so this is
 * the one component fact the list can state.
 */
export function summaryComponentCount(summary: Partial<PortfolioSummary>): number | null {
  const count = summary.strategy_count;
  if (typeof count !== "number" || !Number.isFinite(count) || count < 0) return null;
  return count;
}

export interface BacktestFilters {
  search?: string;
  strategy?: string;
  symbol?: string;
  timeframe?: string;
}

/** Filter the backtest table for the create form. */
export function filterBacktests(
  items: readonly BacktestMetadataItem[],
  filters: BacktestFilters,
): BacktestMetadataItem[] {
  const needle = (filters.search ?? "").trim().toLowerCase();
  const strategy = (filters.strategy ?? "").trim().toLowerCase();
  const symbol = (filters.symbol ?? "").trim().toUpperCase();
  const timeframe = (filters.timeframe ?? "").trim().toLowerCase();
  return items.filter((item) => {
    if (strategy && item.strategy_name.toLowerCase() !== strategy) return false;
    if (
      symbol &&
      !item.symbols.some((value) => value.toUpperCase() === symbol)
    ) {
      return false;
    }
    if (timeframe && item.timeframe.toLowerCase() !== timeframe) return false;
    if (needle) {
      const haystack = [
        item.id,
        item.strategy_name,
        item.timeframe,
        ...item.symbols,
        ...(item.tags ?? []),
      ]
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(needle)) return false;
    }
    return true;
  });
}

export interface BacktestFilterOptions {
  strategies: string[];
  symbols: string[];
  timeframes: string[];
}

function uniqueSorted(values: Iterable<string>): string[] {
  return [...new Set([...values].filter((value) => value.trim()))].sort((a, b) =>
    a.localeCompare(b),
  );
}

/** Distinct strategy/symbol/timeframe options for the create-form filters. */
export function backtestFilterOptions(
  items: readonly BacktestMetadataItem[],
): BacktestFilterOptions {
  return {
    strategies: uniqueSorted(items.map((item) => item.strategy_name)),
    symbols: uniqueSorted(items.flatMap((item) => item.symbols)),
    timeframes: uniqueSorted(items.map((item) => item.timeframe)),
  };
}

export interface BacktestSelection {
  backtest: BacktestMetadataItem;
  weight: string | number;
}

export interface CreatePortfolioComponentDraft {
  backtest_id: string;
  strategy_name: string;
  symbol: string;
  timeframe: string;
  weight: number;
  risk_config: Record<string, unknown>;
  settings: Record<string, unknown>;
}

export interface CreatePortfolioPayload {
  name: string;
  account_capital: number;
  components: CreatePortfolioComponentDraft[];
}

export interface CreatePortfolioErrors {
  name?: string;
  accountCapital?: string;
  components?: string;
  weights?: Record<string, string>;
}

export type CreatePortfolioResult =
  | { ok: true; payload: CreatePortfolioPayload }
  | { ok: false; errors: CreatePortfolioErrors };

/** Validate and map the create-portfolio form to the API payload. */
export function buildCreatePortfolioPayload({
  name,
  accountCapital,
  selections,
}: {
  name: string;
  accountCapital: string | number;
  selections: readonly BacktestSelection[];
}): CreatePortfolioResult {
  const errors: CreatePortfolioErrors = {};
  const trimmedName = name.trim();
  if (!trimmedName) errors.name = "Name is required.";

  const capital = toFiniteNumber(
    typeof accountCapital === "string"
      ? accountCapital.trim()
      : accountCapital,
  );
  if (capital === null || capital <= 0) {
    errors.accountCapital = "Account capital must be a positive number.";
  }

  if (selections.length === 0) {
    errors.components = "Select at least one backtest.";
  }

  const seen = new Set<string>();
  const weightErrors: Record<string, string> = {};
  const components: CreatePortfolioComponentDraft[] = [];
  for (const selection of selections) {
    const id = selection.backtest.id;
    if (seen.has(id)) {
      errors.components = "Each backtest can only be added once.";
      continue;
    }
    seen.add(id);
    const rawWeight =
      typeof selection.weight === "string"
        ? selection.weight.trim()
        : selection.weight;
    const weight =
      rawWeight === "" ? 1 : toFiniteNumber(rawWeight);
    if (weight === null || weight <= 0) {
      weightErrors[id] = "Weight must be a positive number.";
      continue;
    }
    components.push({
      backtest_id: id,
      strategy_name: selection.backtest.strategy_name,
      symbol: selection.backtest.symbols[0] ?? "",
      timeframe: selection.backtest.timeframe || "1h",
      weight,
      risk_config: {},
      settings: {},
    });
  }
  if (Object.keys(weightErrors).length > 0) errors.weights = weightErrors;

  if (
    errors.name ||
    errors.accountCapital ||
    errors.components ||
    errors.weights
  ) {
    return { ok: false, errors };
  }
  return {
    ok: true,
    payload: {
      name: trimmedName,
      account_capital: capital as number,
      components,
    },
  };
}

export interface ContributionChartPoint {
  name: string;
  returnPct: number | null;
  drawdownPct: number | null;
  pnl: number | null;
}

/** Contribution rows -> bar chart series (percent points; null stays null). */
export function contributionChartData(
  rows: readonly Partial<PortfolioContribution>[],
): ContributionChartPoint[] {
  return rows.map((row) => ({
    name: String(row.group_value || row.strategy_name || "Unknown"),
    returnPct: toPercentPoints(
      measuredNumber(row.return_contribution),
      "fraction",
    ),
    drawdownPct: toPercentPoints(
      measuredNumber(row.drawdown_contribution),
      "fraction",
    ),
    pnl: measuredNumber(row.pnl_total),
  }));
}

export interface PortfolioTradeTableRow {
  id: string;
  date: string;
  time: string;
  /** ISO entry timestamp (UTC), "" when the trade carries none. */
  entryTime: string;
  /** ISO exit timestamp (UTC), "" when the trade carries none. */
  exitTime: string;
  strategy: string;
  symbol: string;
  side: string;
  size: number | null;
  entryPrice: number | null;
  exitPrice: number | null;
  pnl: number | null;
  pnlPct: number | null;
  exitReason: string;
  duration: string;
}

/** Map portfolio trades to the shared TradeTable row shape. */
export function mapPortfolioTradeRows(
  trades: readonly Partial<PortfolioTrade>[],
): PortfolioTradeTableRow[] {
  return trades.map((trade, index) => {
    const timestamp = String(
      trade.time || trade.exit_time_iso || trade.entry_time_iso || "",
    );
    const parsed = Date.parse(timestamp);
    const date = Number.isFinite(parsed)
      ? new Date(parsed).toISOString().slice(0, 10)
      : "";
    const time = Number.isFinite(parsed)
      ? new Date(parsed).toISOString().slice(11, 19)
      : timestamp;
    const strategyName = String(
      trade.strategy_name || trade.strategy || "",
    ).trim();
    const symbol = String(trade.symbol || "").toUpperCase();
    const timeframe = String(trade.timeframe || "").trim();
    const strategyLabel =
      String(trade.strategy_label || "").trim() ||
      (strategyName && (symbol || timeframe)
        ? `${strategyName} (${[symbol, timeframe].filter(Boolean).join(", ")})`
        : strategyName);
    return {
      id: String(
        trade.id ||
          `${trade.symbol || "trade"}-${trade.time || index}-${index}`,
      ),
      date,
      time,
      entryTime: String(trade.entry_time_iso || ""),
      exitTime: String(trade.exit_time_iso || trade.time || ""),
      strategy: strategyLabel,
      symbol,
      side: String(trade.direction || "LONG"),
      size: measuredNumber(
        trade.size ?? trade.position_size ?? trade.quantity,
      ),
      entryPrice: measuredNumber(trade.entry_price),
      exitPrice: measuredNumber(trade.exit_price),
      pnl: measuredNumber(trade.pnl),
      pnlPct: measuredNumber(trade.pnl_pct),
      exitReason: String(trade.exit_reason || ""),
      duration: String(trade.duration || ""),
    };
  });
}

/** Link to the component backtest detail page, if the component has one. */
export function componentBacktestLink(
  component: Partial<PortfolioComponent>,
): string | null {
  const backtestId = String(component.backtest_id || "").trim();
  return backtestId ? `/backtests/${encodeURIComponent(backtestId)}` : null;
}

/** Link to the trade chart for a portfolio trade, if it has a backtest link. */
export function tradeChartLink(trade: Partial<PortfolioTrade>): string | null {
  const backtestId = String(trade.backtest_id || "").trim();
  const nr = toFiniteNumber(trade.nr);
  if (!backtestId || nr === null) return null;
  return `/backtests/${encodeURIComponent(backtestId)}/trade/${Math.trunc(nr)}`;
}

/** Component label used in correlation heatmaps and chip rows. */
export function componentLabel(component: Partial<PortfolioComponent>): string {
  const strategy = String(component.strategy_name || "").trim();
  const symbol = String(component.symbol || "").trim().toUpperCase();
  const timeframe = String(component.timeframe || "").trim();
  const suffix = [symbol, timeframe].filter(Boolean).join(" ");
  if (strategy && suffix) return `${strategy} (${suffix})`;
  return strategy || suffix || String(component.component_id || "").trim() || "—";
}

/** Subtitle and tooltip of the portfolio's max drawdown: what it was measured on. */
export function drawdownBasisNote(
  basis: PortfolioDrawdownBasis | null | undefined,
  componentName: (componentId: string) => string,
): { subtitle: string; title: string } | null {
  if (!basis) return null;
  if (basis.basis === "bars") {
    return {
      subtitle: "on bars, incl. open positions",
      title:
        "Measured on every bar of the backtests. The curve below has one point per day, so it can show a smaller drawdown.",
    };
  }
  const reasons = Object.entries(basis.reasons).map(
    ([componentId, reason]) => `${componentName(componentId)}: ${reason}`,
  );
  return {
    subtitle: "daily closes only",
    title: [
      "Measured on the saved daily closes. Losses within a day, and in older backtests losses of open positions, can be missing.",
      ...reasons,
    ].join("\n"),
  };
}
