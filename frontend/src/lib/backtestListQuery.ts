/**
 * URL state, filtering, sorting and paging for the backtests list.
 *
 * Pure module: the page reads `URLSearchParams` with `parseBacktestListQuery`,
 * derives its rows with `filterBacktestRows` and `sortBacktestRows`, and writes
 * the state back with `applyBacktestListQuery`, so links and reloads keep the
 * view. Unmeasured metrics stay `null` end to end (see backtestListMetrics.ts);
 * nothing here coerces them to zero.
 */

// Explicit `.ts` so `node --test` can load this module directly.
import type { BacktestMetadataItem } from "../api/types.ts";
import {
  boundsFromValues,
  compareMeasuredLast,
  inNumericRange,
  isNarrowedRange,
  listMetricsFor,
  measuredOrNull,
  passesNumericFilters,
  type BacktestListMetrics,
  type NumericFilters,
  type NumericRange,
} from "./backtestListMetrics.ts";

export const BACKTEST_PAGE_SIZE = 50;

export const BACKTEST_SORT_KEYS = [
  "created_at",
  "strategy_name",
  "total_return",
  "sharpe_ratio",
  "psr",
  "p_value",
  "cagr",
  "max_drawdown",
  "win_rate",
  "trade_count",
] as const;

export type BacktestSortKey = (typeof BACKTEST_SORT_KEYS)[number];
export type SortOrder = "asc" | "desc";
export type BacktestView = "table" | "cards";

/** Numeric filters: the seven list metrics plus the trade count. */
export type BacktestRangeKey = keyof BacktestListMetrics | "tradeCount";

/** Query parameter stem per range: `sharpe_min`, `sharpe_max`, ... */
export const RANGE_PARAM_NAMES: Record<BacktestRangeKey, string> = {
  totalReturn: "return",
  sharpe: "sharpe",
  psr: "psr",
  pValue: "p_value",
  cagr: "cagr",
  maxDrawdown: "max_dd",
  winRate: "win_rate",
  tradeCount: "trades",
};

const RANGE_KEYS: readonly BacktestRangeKey[] = [
  "totalReturn",
  "sharpe",
  "psr",
  "pValue",
  "cagr",
  "maxDrawdown",
  "winRate",
  "tradeCount",
];

/** Only the user's own ends. An absent end means "the data bound". */
export interface UserRange {
  min?: number;
  max?: number;
}

export interface BacktestListQuery {
  search: string;
  strategies: string[];
  symbols: string[];
  timeframes: string[];
  sort: BacktestSortKey;
  order: SortOrder;
  view: BacktestView;
  page: number;
  ranges: Partial<Record<BacktestRangeKey, UserRange>>;
}

export type BacktestListBounds = Record<BacktestRangeKey, NumericRange>;

/** Used only when no row measured the metric, so the sliders still have a span. */
const FALLBACK_BOUNDS: BacktestListBounds = {
  totalReturn: { min: -50, max: 50 },
  sharpe: { min: -2, max: 3 },
  psr: { min: 0, max: 1 },
  pValue: { min: 0, max: 1 },
  cagr: { min: -20, max: 40 },
  maxDrawdown: { min: 0, max: 60 },
  winRate: { min: 0, max: 100 },
  tradeCount: { min: 0, max: 0 },
};

/** Every query parameter this module owns; `applyBacktestListQuery` rewrites them all. */
const OWNED_PARAMS = [
  "q",
  "strategy",
  "symbol",
  "tf",
  "sort",
  "order",
  "view",
  "page",
  ...RANGE_KEYS.flatMap((key) => [
    `${RANGE_PARAM_NAMES[key]}_min`,
    `${RANGE_PARAM_NAMES[key]}_max`,
  ]),
];

function parseFiniteNumber(value: string | null): number | undefined {
  if (value === null || value.trim() === "") return undefined;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function parseSortKey(value: string | null): BacktestSortKey {
  return (BACKTEST_SORT_KEYS as readonly string[]).includes(value ?? "")
    ? (value as BacktestSortKey)
    : "created_at";
}

function parsePage(value: string | null): number {
  const parsed = Number.parseInt(value ?? "", 10);
  return Number.isFinite(parsed) && parsed >= 1 ? parsed : 1;
}

export function parseBacktestListQuery(
  params: URLSearchParams,
): BacktestListQuery {
  const ranges: Partial<Record<BacktestRangeKey, UserRange>> = {};
  for (const key of RANGE_KEYS) {
    const stem = RANGE_PARAM_NAMES[key];
    const range: UserRange = {};
    const min = parseFiniteNumber(params.get(`${stem}_min`));
    const max = parseFiniteNumber(params.get(`${stem}_max`));
    if (min !== undefined) range.min = min;
    if (max !== undefined) range.max = max;
    if (range.min !== undefined || range.max !== undefined) ranges[key] = range;
  }
  return {
    search: params.get("q") ?? "",
    strategies: params.getAll("strategy").filter(Boolean),
    symbols: params.getAll("symbol").filter(Boolean),
    timeframes: params.getAll("tf").filter(Boolean),
    sort: parseSortKey(params.get("sort")),
    order: params.get("order") === "asc" ? "asc" : "desc",
    view: params.get("view") === "cards" ? "cards" : "table",
    page: parsePage(params.get("page")),
    ranges,
  };
}

/**
 * Returns a copy of `current` with the owned parameters replaced by `query`.
 * Defaults are omitted so the default view has a clean URL. Parameters this
 * module does not own are kept.
 */
export function applyBacktestListQuery(
  current: URLSearchParams,
  query: BacktestListQuery,
): URLSearchParams {
  const next = new URLSearchParams(current);
  for (const name of OWNED_PARAMS) next.delete(name);

  if (query.search.trim()) next.set("q", query.search.trim());
  query.strategies.forEach((value) => next.append("strategy", value));
  query.symbols.forEach((value) => next.append("symbol", value));
  query.timeframes.forEach((value) => next.append("tf", value));
  if (query.sort !== "created_at") next.set("sort", query.sort);
  if (query.order !== "desc") next.set("order", query.order);
  if (query.view !== "table") next.set("view", query.view);
  if (query.page > 1) next.set("page", String(query.page));

  for (const key of RANGE_KEYS) {
    const range = query.ranges[key];
    if (!range) continue;
    const stem = RANGE_PARAM_NAMES[key];
    if (range.min !== undefined) next.set(`${stem}_min`, String(range.min));
    if (range.max !== undefined) next.set(`${stem}_max`, String(range.max));
  }
  return next;
}

function uniqueSorted(values: Iterable<string>): string[] {
  return [...new Set(values)].filter(Boolean).sort((a, b) => a.localeCompare(b));
}

/** Builds the seven metric-keyed record that `passesNumericFilters` takes. */
function metricRecord(
  pick: (key: keyof BacktestListMetrics) => NumericRange,
): NumericFilters {
  return {
    totalReturn: pick("totalReturn"),
    sharpe: pick("sharpe"),
    psr: pick("psr"),
    pValue: pick("pValue"),
    cagr: pick("cagr"),
    maxDrawdown: pick("maxDrawdown"),
    winRate: pick("winRate"),
  };
}

/** Strategy, symbol and timeframe choices for the filter dropdowns. */
export function listFacetOptions(items: readonly BacktestMetadataItem[]): {
  strategies: string[];
  symbols: string[];
  timeframes: string[];
} {
  return {
    strategies: uniqueSorted(items.map((item) => item.strategy_name)),
    symbols: uniqueSorted(items.flatMap((item) => item.symbols ?? [])),
    timeframes: uniqueSorted(items.map((item) => item.timeframe)),
  };
}

/**
 * Slider span per numeric filter, from the measured values only. An unmeasured
 * value does not stretch a span, and it is never a zero.
 */
export function buildBacktestListBounds(
  items: readonly BacktestMetadataItem[],
): BacktestListBounds {
  const metrics = items.map((item) => listMetricsFor(item));
  const fromMetric = (key: keyof BacktestListMetrics): NumericRange =>
    boundsFromValues(
      metrics.map((row) => row[key]),
      FALLBACK_BOUNDS[key],
    );
  return {
    totalReturn: fromMetric("totalReturn"),
    sharpe: fromMetric("sharpe"),
    psr: fromMetric("psr"),
    pValue: fromMetric("pValue"),
    cagr: fromMetric("cagr"),
    maxDrawdown: fromMetric("maxDrawdown"),
    winRate: fromMetric("winRate"),
    tradeCount: boundsFromValues(
      items.map((item) => item.trade_count),
      FALLBACK_BOUNDS.tradeCount,
    ),
  };
}

/**
 * The range a filter applies. A user end that does not narrow past the data
 * bound is dropped, so typing a bound outside the data does not switch the
 * unknown-excludes rule on by itself.
 */
export function effectiveRange(
  user: UserRange | undefined,
  bounds: NumericRange,
): NumericRange {
  const min =
    user?.min !== undefined && user.min > bounds.min ? user.min : bounds.min;
  const max =
    user?.max !== undefined && user.max < bounds.max ? user.max : bounds.max;
  return { min, max };
}

/** Number of filter groups in use: text, each facet, and each narrowed range. */
export function countActiveFilters(
  query: BacktestListQuery,
  bounds: BacktestListBounds,
): number {
  let count = 0;
  if (query.search.trim()) count += 1;
  if (query.strategies.length > 0) count += 1;
  if (query.symbols.length > 0) count += 1;
  if (query.timeframes.length > 0) count += 1;
  for (const key of RANGE_KEYS) {
    const range = effectiveRange(query.ranges[key], bounds[key]);
    if (isNarrowedRange(range, bounds[key])) count += 1;
  }
  return count;
}

/** Lower-is-better metrics start ascending when first chosen; everything else descending. */
export function defaultSortOrder(sort: BacktestSortKey): SortOrder {
  return sort === "p_value" || sort === "max_drawdown" ? "asc" : "desc";
}

/**
 * Patch for a sort click: a new key takes its default order, the active key
 * flips direction. Sorting always returns to the first page.
 */
export function sortPatch(
  query: BacktestListQuery,
  sort: BacktestSortKey,
): Pick<BacktestListQuery, "sort" | "order" | "page"> {
  if (query.sort === sort) {
    return { sort, order: query.order === "asc" ? "desc" : "asc", page: 1 };
  }
  return { sort, order: defaultSortOrder(sort), page: 1 };
}

/** Replaces one numeric range; a range with neither end set is removed. */
export function withUserRange(
  ranges: BacktestListQuery["ranges"],
  key: BacktestRangeKey,
  range: UserRange,
): BacktestListQuery["ranges"] {
  const next = { ...ranges };
  if (range.min === undefined && range.max === undefined) {
    delete next[key];
  } else {
    next[key] = range;
  }
  return next;
}

/** Clears every filter (text, facets, numeric ranges) and keeps sort and view. */
export function clearBacktestFilters(
  query: BacktestListQuery,
): BacktestListQuery {
  return {
    ...query,
    search: "",
    strategies: [],
    symbols: [],
    timeframes: [],
    ranges: {},
    page: 1,
  };
}

function matchesSearch(item: BacktestMetadataItem, needle: string): boolean {
  return [item.strategy_name, item.id, ...(item.symbols ?? [])].some((text) =>
    text.toLowerCase().includes(needle),
  );
}

/**
 * Rows that pass every filter in `query`. Symbols combine with AND (a row
 * must contain every selected symbol); strategies and timeframes combine with
 * OR. A narrowed numeric range hides rows whose metric is unmeasured.
 */
export function filterBacktestRows(
  items: readonly BacktestMetadataItem[],
  query: BacktestListQuery,
  bounds: BacktestListBounds,
): BacktestMetadataItem[] {
  const needle = query.search.trim().toLowerCase();
  const strategies = new Set(query.strategies);
  const timeframes = new Set(query.timeframes);
  const symbols = query.symbols.map((symbol) => symbol.toUpperCase());

  const metricFilters = metricRecord((key) =>
    effectiveRange(query.ranges[key], bounds[key]),
  );
  const metricBounds = metricRecord((key) => bounds[key]);
  const tradeRange = effectiveRange(query.ranges.tradeCount, bounds.tradeCount);
  const tradeNarrowed = isNarrowedRange(tradeRange, bounds.tradeCount);

  return items.filter((item) => {
    if (needle && !matchesSearch(item, needle)) return false;
    if (strategies.size > 0 && !strategies.has(item.strategy_name)) {
      return false;
    }
    if (timeframes.size > 0 && !timeframes.has(item.timeframe)) return false;
    if (symbols.length > 0) {
      const own = new Set((item.symbols ?? []).map((s) => s.toUpperCase()));
      if (!symbols.every((symbol) => own.has(symbol))) return false;
    }
    if (!passesNumericFilters(listMetricsFor(item), metricFilters, metricBounds)) {
      return false;
    }
    if (
      tradeNarrowed &&
      !inNumericRange(measuredOrNull(item.trade_count), tradeRange)
    ) {
      return false;
    }
    return true;
  });
}

interface SortableRow {
  item: BacktestMetadataItem;
  metrics: BacktestListMetrics;
}

const METRIC_SORT_VALUE: Record<
  Exclude<BacktestSortKey, "created_at" | "strategy_name">,
  (row: SortableRow) => number | null
> = {
  total_return: (row) => row.metrics.totalReturn,
  sharpe_ratio: (row) => row.metrics.sharpe,
  psr: (row) => row.metrics.psr,
  p_value: (row) => row.metrics.pValue,
  cagr: (row) => row.metrics.cagr,
  max_drawdown: (row) => row.metrics.maxDrawdown,
  win_rate: (row) => row.metrics.winRate,
  trade_count: (row) => measuredOrNull(row.item.trade_count),
};

function compareRows(
  left: SortableRow,
  right: SortableRow,
  sort: BacktestSortKey,
  direction: 1 | -1,
): number {
  if (sort === "strategy_name") {
    return direction * left.item.strategy_name.localeCompare(right.item.strategy_name);
  }
  if (sort === "created_at") {
    return compareMeasuredLast(
      measuredOrNull(Date.parse(left.item.created_at || "")),
      measuredOrNull(Date.parse(right.item.created_at || "")),
      direction,
    );
  }
  const extract = METRIC_SORT_VALUE[sort];
  return compareMeasuredLast(extract(left), extract(right), direction);
}

/**
 * Sorts a copy of `items`. Unmeasured metrics sort last in both directions.
 * Max DD sorts by magnitude, the same figure the table shows. Ties fall back to
 * id so paging is stable.
 */
export function sortBacktestRows(
  items: readonly BacktestMetadataItem[],
  sort: BacktestSortKey,
  order: SortOrder,
): BacktestMetadataItem[] {
  const direction: 1 | -1 = order === "asc" ? 1 : -1;
  const rows: SortableRow[] = items.map((item) => ({
    item,
    metrics: listMetricsFor(item),
  }));
  rows.sort(
    (left, right) =>
      compareRows(left, right, sort, direction) ||
      left.item.id.localeCompare(right.item.id),
  );
  return rows.map((row) => row.item);
}

export function pageCount(total: number): number {
  return Math.max(1, Math.ceil(total / BACKTEST_PAGE_SIZE));
}

/** The requested page, clamped to the pages that exist for `total` rows. */
export function clampPage(page: number, total: number): number {
  return Math.min(Math.max(1, page), pageCount(total));
}

export function pageRows<T>(rows: readonly T[], page: number): T[] {
  const start = (clampPage(page, rows.length) - 1) * BACKTEST_PAGE_SIZE;
  return rows.slice(start, start + BACKTEST_PAGE_SIZE);
}
