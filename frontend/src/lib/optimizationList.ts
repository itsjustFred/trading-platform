/**
 * View model, filters, sort and URL state for the optimizations list.
 *
 * Scores on the list are in-sample: `bestInSample` is the value the optimizer
 * selected on the train window. `bestOos` is the same objective measured on the
 * held-out window, and it is only shown when the evidence check accepts it.
 * A value that was not measured is `null` and sorts last in both directions.
 */
import { toPercentPointsForKey } from "../api/metricScale.ts";
import type { OptimizationSummary } from "../api/types.ts";
import { compareMeasuredLast } from "./backtestListMetrics.ts";
import type { OptimizationOosEvidence } from "./optimizationEvidence.ts";

export type OptimizationSortKey =
  | "created"
  | "strategy"
  | "symbol"
  | "metric"
  | "best_in_sample"
  | "best_oos"
  | "trials";

export type OptimizationListView = "table" | "cards";
export type SortDirection = "asc" | "desc";

export interface OptimizationListRow {
  id: string;
  baseBacktestId: string;
  /** Strategy name of the base run, or `null` when that run is no longer listed. */
  strategy: string | null;
  symbols: string[];
  timeframe: string | null;
  /** Objective as the operator chose it (canonical backend spelling). */
  metric: string;
  /** Objective key the stats are published under, e.g. `sharpe_ratio` for `sharpe`. */
  metricKey: string;
  bestInSample: number | null;
  bestOos: number | null;
  /** Trials the run was asked for. The summary does not report how many finished. */
  nTrials: number | null;
  split: string;
  createdAt: string;
  oosEvidence: OptimizationOosEvidence;
}

export interface OptimizationListFilters {
  strategy: string;
  symbol: string;
  metric: string;
}

export interface OptimizationListQuery extends OptimizationListFilters {
  sort: OptimizationSortKey;
  order: SortDirection;
  view: OptimizationListView;
}

export const DEFAULT_OPTIMIZATION_LIST_QUERY: OptimizationListQuery = {
  strategy: "",
  symbol: "",
  metric: "",
  sort: "created",
  order: "desc",
  view: "table",
};

const SORT_KEYS: readonly OptimizationSortKey[] = [
  "created",
  "strategy",
  "symbol",
  "metric",
  "best_in_sample",
  "best_oos",
  "trials",
];

/** The default direction when a column is first chosen: best-first for scores, A-Z for names. */
export function defaultOrderFor(sort: OptimizationSortKey): SortDirection {
  return sort === "created" || sort === "best_in_sample" || sort === "best_oos" || sort === "trials"
    ? "desc"
    : "asc";
}

/** Reads the list state from the URL. Unknown or missing values fall back to the defaults. */
export function parseOptimizationListQuery(params: URLSearchParams): OptimizationListQuery {
  const sortParam = params.get("sort");
  const sort = SORT_KEYS.find((key) => key === sortParam) ?? DEFAULT_OPTIMIZATION_LIST_QUERY.sort;
  const orderParam = params.get("order");
  const order: SortDirection =
    orderParam === "asc" || orderParam === "desc" ? orderParam : defaultOrderFor(sort);
  return {
    strategy: params.get("strategy")?.trim() ?? "",
    symbol: params.get("symbol")?.trim() ?? "",
    metric: params.get("metric")?.trim() ?? "",
    sort,
    order,
    view: params.get("view") === "cards" ? "cards" : "table",
  };
}

/** Writes only the values that differ from the defaults, so a bare `/optimizations` URL stays bare. */
export function serializeOptimizationListQuery(query: OptimizationListQuery): URLSearchParams {
  const params = new URLSearchParams();
  const defaults = DEFAULT_OPTIMIZATION_LIST_QUERY;
  if (query.strategy) params.set("strategy", query.strategy);
  if (query.symbol) params.set("symbol", query.symbol);
  if (query.metric) params.set("metric", query.metric);
  if (query.sort !== defaults.sort) params.set("sort", query.sort);
  if (query.order !== defaultOrderFor(query.sort)) params.set("order", query.order);
  if (query.view !== defaults.view) params.set("view", query.view);
  return params;
}

/** "60 / 20 / 20" for a three-way split, "60 / 40" for a two-way one. */
export function formatSplit(
  trainPct: number,
  validationPct: number | null | undefined,
  testPct: number | null | undefined,
): string {
  const percent = (fraction: number) => String(Math.round(fraction * 100));
  if (validationPct && testPct) {
    return `${percent(trainPct)} / ${percent(validationPct)} / ${percent(testPct)}`;
  }
  return `${percent(trainPct)} / ${percent(1 - trainPct)}`;
}

/**
 * A score for display. Unknown (non-finite) values return `null` so the caller
 * shows the unavailable marker, never 0.
 */
export function formatOptimizationScore(metricKey: string, value: number | null): string | null {
  if (value === null || !Number.isFinite(value)) {
    return null;
  }
  if (metricKey === "cagr" || metricKey === "win_rate" || metricKey === "max_drawdown_pct") {
    const points = toPercentPointsForKey("optimization_panel_stats", metricKey, value);
    return points == null ? null : `${points.toFixed(2)}%`;
  }
  if (metricKey === "total_pnl") {
    return `$${value.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
  }
  return value.toFixed(3);
}

/** A finite numeric entry of a stats map, or `null` when absent or not a number. */
export function numericStat(stats: Record<string, unknown> | null | undefined, key: string): number | null {
  const value = stats?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function filterOptimizationRows(
  rows: readonly OptimizationListRow[],
  filters: OptimizationListFilters,
): OptimizationListRow[] {
  const strategy = filters.strategy.trim().toLowerCase();
  const symbol = filters.symbol.trim().toLowerCase();
  const metric = filters.metric.trim().toLowerCase();
  return rows.filter(
    (row) =>
      (strategy === "" || (row.strategy ?? "").toLowerCase().includes(strategy))
      && (symbol === "" || row.symbols.some((item) => item.toLowerCase().includes(symbol)))
      && (metric === "" || row.metric.toLowerCase() === metric),
  );
}

function compareText(left: string | null, right: string | null, direction: 1 | -1): number {
  if (left === null && right === null) return 0;
  if (left === null) return 1;
  if (right === null) return -1;
  return left.localeCompare(right) * direction;
}

/** Sorts a copy. Unknown values last in both directions; ties keep the newest first. */
export function sortOptimizationRows(
  rows: readonly OptimizationListRow[],
  sort: OptimizationSortKey,
  order: SortDirection,
): OptimizationListRow[] {
  const direction: 1 | -1 = order === "asc" ? 1 : -1;
  const byCreated = (left: OptimizationListRow, right: OptimizationListRow) =>
    right.createdAt.localeCompare(left.createdAt);

  return [...rows].sort((left, right) => {
    let result: number;
    switch (sort) {
      case "created":
        result = left.createdAt.localeCompare(right.createdAt) * direction;
        break;
      case "strategy":
        result = compareText(left.strategy, right.strategy, direction);
        break;
      case "symbol":
        result = compareText(left.symbols[0] ?? null, right.symbols[0] ?? null, direction);
        break;
      case "metric":
        result = compareText(left.metric, right.metric, direction);
        break;
      case "best_in_sample":
        result = compareMeasuredLast(left.bestInSample, right.bestInSample, direction);
        break;
      case "best_oos":
        result = compareMeasuredLast(left.bestOos, right.bestOos, direction);
        break;
      case "trials":
        result = compareMeasuredLast(left.nTrials, right.nTrials, direction);
        break;
    }
    return result === 0 ? byCreated(left, right) : result;
  });
}

/** Symbols for a row: the best run's symbols, else the base run's, else none. */
export function rowSymbols(
  optimization: Pick<OptimizationSummary, "best_symbols" | "symbols">,
  baseSymbols: readonly string[] | undefined,
): string[] {
  const own = (optimization.best_symbols?.length ? optimization.best_symbols : optimization.symbols) ?? [];
  const cleaned = own.map((symbol) => symbol.trim()).filter(Boolean);
  if (cleaned.length > 0) return cleaned;
  return (baseSymbols ?? []).map((symbol) => symbol.trim()).filter(Boolean);
}

/** `2026-01-02 13:45` from an ISO timestamp; the raw text when it does not parse, "—" when absent. */
export function formatCreatedAt(iso: string): string {
  if (!iso) return "—";
  const match = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(iso);
  return match ? `${match[1]} ${match[2]}` : iso;
}
