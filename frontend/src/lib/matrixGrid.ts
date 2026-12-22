/**
 * Pure logic for the Matrix Grid page: the strategy x asset x timeframe grid,
 * filters, sorting, ranking and the URL state. No React, no DOM.
 *
 * Unmeasured metrics (null, undefined, NaN, Infinity) stay `null` here and are
 * rendered as "—" by the page; they are never coerced to 0.
 */
import {
  metricScale,
  toPercentPoints,
  type PercentMetricKey,
} from "../api/metricScale.ts";
import type { MatrixGridOverview, MatrixGridRow } from "../api/types.ts";
import { TIMEFRAME_ORDER } from "./backtestForm.ts";
import { compareMeasuredLast } from "./backtestListMetrics.ts";
import {
  fixedOrExponential,
  psrLevel,
  sharpeLevel,
  UNAVAILABLE_STAT_TEXT,
} from "./statFormat.ts";
import type { Tone } from "../ui/tone.ts";

export const GRID_METRICS = [
  { value: "sharpe", label: "Sharpe" },
  { value: "psr", label: "Probabilistic Sharpe Ratio" },
  { value: "net_profit_pct", label: "Net profit %" },
  { value: "max_drawdown_pct", label: "Max drawdown" },
  { value: "total_trades", label: "Trades" },
] as const;

export type GridMetric = (typeof GRID_METRICS)[number]["value"];

export function finiteOrNull(value: number | null | undefined): number | null {
  return value == null || !Number.isFinite(value) ? null : value;
}

/** "3 skipped" when the run refused entries (#801), else null: 0 and unknown stay quiet. */
export function skippedEntriesLabel(row: MatrixGridRow): string | null {
  const count = finiteOrNull(row.rejected_signals);
  return count !== null && count > 0 ? `${count.toLocaleString("en-US")} skipped` : null;
}

export const SKIPPED_ENTRIES_HINT =
  "Entries the backtest did not take because their stop equalled the entry price";

/** The measured value of one grid metric for a row, or null when unmeasured. */
export function gridMetricValue(row: MatrixGridRow, metric: GridMetric): number | null {
  switch (metric) {
    case "psr":
      return finiteOrNull(row.psr);
    case "net_profit_pct":
      return finiteOrNull(row.net_profit_pct);
    case "max_drawdown_pct":
      return finiteOrNull(row.max_drawdown_pct);
    case "total_trades":
      return finiteOrNull(row.total_trades);
    case "sharpe":
      return finiteOrNull(row.sharpe);
  }
}

/**
 * Percent for a matrix_grid key. The scale comes from the declared payload
 * contract (`api/metricScale.ts`), never from the magnitude of the value.
 */
export function formatGridPercent(
  value: number | null | undefined,
  key: PercentMetricKey,
  digits = 2,
): string {
  const scale = metricScale("matrix_grid", key);
  const points = scale == null ? null : toPercentPoints(finiteOrNull(value), scale);
  if (points == null) return UNAVAILABLE_STAT_TEXT;
  // A win rate is a share, never a gain or loss: no sign.
  const sign = points >= 0 && key !== "win_rate" ? "+" : "";
  return `${sign}${fixedOrExponential(points, digits)}%`;
}

/** A plain ratio or count, "—" when unmeasured. */
export function formatGridNumber(
  value: number | null | undefined,
  digits: number,
): string {
  const finite = finiteOrNull(value);
  if (finite === null) return UNAVAILABLE_STAT_TEXT;
  return finite.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function formatGridMetric(value: number | null, metric: GridMetric): string {
  switch (metric) {
    case "net_profit_pct":
      return formatGridPercent(value, "net_profit_pct", 2);
    case "max_drawdown_pct":
      return formatGridPercent(value, "max_drawdown_pct", 2);
    case "total_trades":
      return formatGridNumber(value, 0);
    case "psr":
      return formatGridNumber(value, 3);
    case "sharpe":
      return formatGridNumber(value, 2);
  }
}

const SHARPE_TONE: Record<"strong" | "weak" | "negative", Tone> = {
  strong: "success",
  weak: "warning",
  negative: "danger",
};

const PSR_TONE: Record<"high" | "mid" | "low", Tone> = {
  high: "success",
  mid: "warning",
  low: "danger",
};

/**
 * Tone of one grid value. Unmeasured values are neutral, never green or red.
 * Drawdown is read on the canonical fraction the matrix_grid payload declares.
 */
export function gridCellTone(value: number | null, metric: GridMetric): Tone {
  if (value === null) return "neutral";
  switch (metric) {
    case "sharpe": {
      const level = sharpeLevel(value);
      return level === undefined ? "neutral" : SHARPE_TONE[level];
    }
    case "psr": {
      const level = psrLevel(value);
      return level === undefined ? "neutral" : PSR_TONE[level];
    }
    case "net_profit_pct":
      return value >= 0 ? "success" : "danger";
    case "max_drawdown_pct":
      if (value >= -0.05) return "success";
      return value >= -0.15 ? "warning" : "danger";
    case "total_trades":
      return "neutral";
  }
}

/** Timeframe rank from the canonical order; unknown timeframes sort last. */
export function timeframeRank(timeframe: string): number {
  const index = (TIMEFRAME_ORDER as readonly string[]).indexOf(timeframe);
  return index === -1 ? Number.POSITIVE_INFINITY : index;
}

function compareTimeframes(left: string, right: string): number {
  const byRank = timeframeRank(left) - timeframeRank(right);
  if (byRank !== 0 && !Number.isNaN(byRank)) return byRank;
  return left.localeCompare(right);
}

export interface GridCell {
  timeframe: string;
  /** The backtest for this combination, or null when the matrix never ran it. */
  row: MatrixGridRow | null;
}

export interface GridLine {
  key: string;
  strategy: string;
  symbol: string;
  cells: GridCell[];
}

export interface MatrixGridModel {
  timeframes: string[];
  lines: GridLine[];
}

const KEY_SEPARATOR = "\u0000";

/**
 * Strategy x asset lines by timeframe columns. When two rows exist for one
 * combination, an `ok` run wins over a failed one; otherwise the first wins.
 */
export function buildMatrixGrid(rows: readonly MatrixGridRow[]): MatrixGridModel {
  const timeframes = [...new Set(rows.map((row) => row.timeframe))].sort(
    compareTimeframes,
  );
  const lineIdentity = new Map<string, { strategy: string; symbol: string }>();
  const cellRows = new Map<string, MatrixGridRow>();

  for (const row of rows) {
    const lineKey = `${row.strategy}${KEY_SEPARATOR}${row.symbol}`;
    lineIdentity.set(lineKey, { strategy: row.strategy, symbol: row.symbol });
    const cellKey = `${lineKey}${KEY_SEPARATOR}${row.timeframe}`;
    const existing = cellRows.get(cellKey);
    if (!existing || (existing.status !== "ok" && row.status === "ok")) {
      cellRows.set(cellKey, row);
    }
  }

  const lines: GridLine[] = [...lineIdentity.entries()]
    .sort(([, left], [, right]) =>
      left.strategy.localeCompare(right.strategy) ||
      left.symbol.localeCompare(right.symbol),
    )
    .map(([key, identity]) => ({
      key,
      strategy: identity.strategy,
      symbol: identity.symbol,
      cells: timeframes.map((timeframe) => ({
        timeframe,
        row: cellRows.get(`${key}${KEY_SEPARATOR}${timeframe}`) ?? null,
      })),
    }));

  return { timeframes, lines };
}

/**
 * Link to the new-backtest form, prefilled with the combination. The query
 * keys are the ones `NewBacktestPage` reads.
 */
export function runBacktestHref(target: {
  strategy: string;
  symbol: string;
  timeframe: string;
}): string {
  const params = new URLSearchParams({
    strategy: target.strategy,
    symbol: target.symbol,
    timeframe: target.timeframe,
  });
  return `/backtests/new?${params.toString()}`;
}

export interface MatrixGridFilters {
  /** Free text over strategy, symbol, timeframe and run id. */
  query: string;
  /** "" means every strategy. */
  strategy: string;
  symbol: string;
  timeframe: string;
  status: string;
}

export const EMPTY_MATRIX_FILTERS: MatrixGridFilters = {
  query: "",
  strategy: "",
  symbol: "",
  timeframe: "",
  status: "",
};

export function filterMatrixRows(
  rows: readonly MatrixGridRow[],
  filters: MatrixGridFilters,
): MatrixGridRow[] {
  const needle = filters.query.trim().toLowerCase();
  return rows.filter((row) => {
    if (filters.strategy && row.strategy !== filters.strategy) return false;
    if (filters.symbol && row.symbol !== filters.symbol) return false;
    if (filters.timeframe && row.timeframe !== filters.timeframe) return false;
    if (filters.status && row.status !== filters.status) return false;
    if (!needle) return true;
    return [row.strategy, row.symbol, row.timeframe, row.run_id].some((value) =>
      value.toLowerCase().includes(needle),
    );
  });
}

export const MATRIX_SORT_KEYS = [
  "strategy",
  "symbol",
  "timeframe",
  "total_trades",
  "total_pnl",
  "net_profit_pct",
  "sharpe",
  "cagr",
  "max_drawdown_pct",
  "win_rate",
  "psr",
] as const;

export type MatrixSortKey = (typeof MATRIX_SORT_KEYS)[number];
export type MatrixSortDir = "asc" | "desc";

type NumericSortKey = Exclude<MatrixSortKey, "strategy" | "symbol" | "timeframe">;

function numericValue(row: MatrixGridRow, key: NumericSortKey): number | null {
  return finiteOrNull(row[key]);
}

/**
 * Sort rows by one column. Unmeasured values go last in both directions;
 * ties fall back to strategy, symbol, timeframe so the order is stable.
 */
export function sortMatrixRows(
  rows: readonly MatrixGridRow[],
  key: MatrixSortKey,
  dir: MatrixSortDir,
): MatrixGridRow[] {
  const direction = dir === "asc" ? 1 : -1;
  return [...rows].sort((left, right) => {
    let cmp: number;
    if (key === "strategy") cmp = left.strategy.localeCompare(right.strategy) * direction;
    else if (key === "symbol") cmp = left.symbol.localeCompare(right.symbol) * direction;
    else if (key === "timeframe") cmp = compareTimeframes(left.timeframe, right.timeframe) * direction;
    else cmp = compareMeasuredLast(
      numericValue(left, key),
      numericValue(right, key),
      direction,
    );
    if (cmp !== 0) return cmp;
    return (
      left.strategy.localeCompare(right.strategy) ||
      left.symbol.localeCompare(right.symbol) ||
      compareTimeframes(left.timeframe, right.timeframe)
    );
  });
}

export const RANKING_METRICS = ["sharpe", "cagr", "psr"] as const;
export type RankingMetric = (typeof RANKING_METRICS)[number];

/** The best `count` measured rows by one ranking metric, highest first. */
export function topRowsBy(
  rows: readonly MatrixGridRow[],
  metric: RankingMetric,
  count = 5,
): MatrixGridRow[] {
  return rows
    .filter((row) => finiteOrNull(row[metric]) !== null)
    .sort((left, right) => compareMeasuredLast(
      numericValue(left, metric),
      numericValue(right, metric),
      -1,
    ))
    .slice(0, count);
}

/** The ranking metric's measured value for a row, or null when unmeasured. */
export function rankingValue(row: MatrixGridRow, metric: RankingMetric): number | null {
  return finiteOrNull(row[metric]);
}

export function rankingTone(metric: RankingMetric, value: number | null): Tone {
  if (value === null) return "neutral";
  if (metric === "sharpe") return gridCellTone(value, "sharpe");
  if (metric === "psr") return gridCellTone(value, "psr");
  return value >= 0 ? "success" : "danger";
}

export function formatRanking(metric: RankingMetric, value: number | null): string {
  if (metric === "cagr") return formatGridPercent(value, "cagr", 2);
  return formatGridNumber(value, metric === "psr" ? 3 : 2);
}

export interface MatrixGridQuery {
  filters: MatrixGridFilters;
  view: "table" | "grid";
  metric: GridMetric;
  sortKey: MatrixSortKey;
  sortDir: MatrixSortDir;
  page: number;
}

export const DEFAULT_MATRIX_GRID_QUERY: MatrixGridQuery = {
  filters: EMPTY_MATRIX_FILTERS,
  view: "grid",
  metric: "sharpe",
  sortKey: "sharpe",
  sortDir: "desc",
  page: 1,
};

function oneOf<T extends string>(raw: string | null, allowed: readonly T[], fallback: T): T {
  return (allowed as readonly string[]).includes(raw ?? "") ? (raw as T) : fallback;
}

/** Reads the grid state from the URL; unknown or malformed values fall back. */
export function parseMatrixGridQuery(params: URLSearchParams): MatrixGridQuery {
  const page = Number.parseInt(params.get("page") ?? "1", 10);
  return {
    filters: {
      query: params.get("q") ?? "",
      strategy: params.get("strategy") ?? "",
      symbol: params.get("symbol") ?? "",
      timeframe: params.get("timeframe") ?? "",
      status: params.get("status") ?? "",
    },
    view: oneOf(params.get("view"), ["table", "grid"] as const, "grid"),
    metric: oneOf(params.get("metric"), GRID_METRICS.map((m) => m.value), "sharpe"),
    sortKey: oneOf(params.get("sort"), MATRIX_SORT_KEYS, "sharpe"),
    sortDir: oneOf(params.get("dir"), ["asc", "desc"] as const, "desc"),
    page: Number.isFinite(page) && page >= 1 ? page : 1,
  };
}

/**
 * Writes the grid state back to the URL. Defaults are omitted so a plain
 * `/matrix-grid` stays clean, and `page` is dropped when a filter changes it.
 */
export function applyMatrixGridQuery(
  current: URLSearchParams,
  query: MatrixGridQuery,
): URLSearchParams {
  const next = new URLSearchParams(current);
  const set = (key: string, value: string, fallback: string) => {
    if (value === fallback || value === "") next.delete(key);
    else next.set(key, value);
  };
  set("q", query.filters.query, "");
  set("strategy", query.filters.strategy, "");
  set("symbol", query.filters.symbol, "");
  set("timeframe", query.filters.timeframe, "");
  set("status", query.filters.status, "");
  set("view", query.view, DEFAULT_MATRIX_GRID_QUERY.view);
  set("metric", query.metric, DEFAULT_MATRIX_GRID_QUERY.metric);
  set("sort", query.sortKey, DEFAULT_MATRIX_GRID_QUERY.sortKey);
  set("dir", query.sortDir, DEFAULT_MATRIX_GRID_QUERY.sortDir);
  set("page", query.page > 1 ? String(query.page) : "", "");
  return next;
}

/** Distinct values for a filter dropdown, sorted for display. */
export function distinctSorted(values: readonly string[]): string[] {
  return [...new Set(values)].sort((a, b) => a.localeCompare(b));
}

/** The overview's own symbol list when it has one, else the rows' symbols. */
export function symbolOptions(overview: MatrixGridOverview): string[] {
  return overview.counts.symbols.length > 0
    ? distinctSorted(overview.counts.symbols)
    : distinctSorted(overview.rows.map((row) => row.symbol));
}

/** JSON body for the "JSON export" button, exactly as the API served it. */
export function overviewExportJson(overview: MatrixGridOverview): string {
  return JSON.stringify(overview, null, 2);
}
