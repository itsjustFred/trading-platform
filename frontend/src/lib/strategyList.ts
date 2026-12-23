/**
 * Pure helpers for the strategies library: label extraction, filtering,
 * sorting, the backtest metric enrichment and the symbol x timeframe matrix.
 *
 * Unknown metrics stay `null`/`undefined` and are never coerced to zero:
 * sorting puts them last in both directions (via
 * `compareMeasuredLast`), and the matrix leaves the cell unmeasured.
 *
 * Explicit `.ts` extensions so `node --test` can load this module directly.
 */
import { compareMeasuredLast } from "./backtestListMetrics.ts";
import type { Tone } from "../ui/tone.ts";
import type {
  BacktestMetadataItem,
  OptimizationSummary,
  StrategyDetail,
  StrategyMeta,
} from "../api/types.ts";

export type StrategyLabelKind = "type" | "source" | "asset_class" | "complexity";

export interface StrategyLabel {
  kind: StrategyLabelKind;
  value: string;
  tone: Tone;
}

/** Distinct tone per label kind so the same word in another position reads differently. */
const LABEL_TONES: Record<StrategyLabelKind, Tone> = {
  type: "info",
  source: "neutral",
  asset_class: "success",
  complexity: "warning",
};

/** A metric that is a finite number; null/undefined/NaN/Infinity are "unknown". */
export function isMeasured(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function unique(values: readonly string[]): string[] {
  return [...new Set(values.map((value) => value.trim()).filter(Boolean))];
}

/**
 * The labels a strategy is shown with, in a stable order: type, source/origin,
 * asset class, complexity. Only labels the payload actually carries are
 * included; a missing label is not rendered as "unknown".
 */
export function strategyLabels(strategy: StrategyMeta): StrategyLabel[] {
  const tags = strategy.tags ?? {};
  const types = unique(strategy.type?.length ? strategy.type : tags.type ?? []);
  const source = strategy.source || tags.source || "";
  const assetClasses = unique(
    strategy.asset_class?.length ? strategy.asset_class : tags.asset_class ?? [],
  );
  const complexity = strategy.complexity || tags.complexity || "";

  const labels: StrategyLabel[] = types.map((value) => ({
    kind: "type",
    value,
    tone: LABEL_TONES.type,
  }));
  if (source) {
    labels.push({ kind: "source", value: source, tone: LABEL_TONES.source });
  }
  for (const value of assetClasses) {
    labels.push({ kind: "asset_class", value, tone: LABEL_TONES.asset_class });
  }
  if (complexity) {
    labels.push({ kind: "complexity", value: complexity, tone: LABEL_TONES.complexity });
  }
  return labels;
}

export interface StrategyFilters {
  search: string;
  types: string[];
  sources: string[];
  assetClasses: string[];
  complexities: string[];
  hasBacktests: boolean;
}

export const EMPTY_STRATEGY_FILTERS: StrategyFilters = {
  search: "",
  types: [],
  sources: [],
  assetClasses: [],
  complexities: [],
  hasBacktests: false,
};

function strategySearchText(strategy: StrategyMeta): string {
  const tags = strategy.tags ?? {};
  return [
    strategy.name,
    strategy.slug,
    strategy.file,
    strategy.engine,
    strategy.source,
    tags.source,
    ...(strategy.type ?? []),
    ...(strategy.asset_class ?? []),
    strategy.complexity,
    tags.complexity,
  ]
    .filter((value): value is string => Boolean(value))
    .join(" ")
    .toLowerCase();
}

function matchesLabels(
  values: readonly string[] | undefined,
  selected: readonly string[],
): boolean {
  if (selected.length === 0) return true;
  return (values ?? []).some((value) => selected.includes(value));
}

/**
 * Filters by a case-insensitive search across identity and labels, AND across
 * label kinds, OR within a kind. An unmeasured value never matches a numeric
 * filter; `hasBacktests` only keeps strategies with at least one backtest.
 */
export function filterStrategies(
  strategies: readonly StrategyMeta[],
  filters: StrategyFilters,
): StrategyMeta[] {
  const query = filters.search.trim().toLowerCase();
  return strategies.filter((strategy) => {
    if (filters.hasBacktests && !(strategy.backtest_count > 0)) return false;
    if (query && !strategySearchText(strategy).includes(query)) return false;
    return (
      matchesLabels(strategy.type, filters.types) &&
      matchesLabels(strategy.source ? [strategy.source] : [], filters.sources) &&
      matchesLabels(strategy.asset_class, filters.assetClasses) &&
      matchesLabels(strategy.complexity ? [strategy.complexity] : [], filters.complexities)
    );
  });
}

export type StrategySortKey = "name" | "created" | "backtests" | "sharpe";

function parseDate(value: string | null | undefined): number | null {
  if (!value) return null;
  const time = Date.parse(value);
  return Number.isFinite(time) ? time : null;
}

function compareNullableDates(
  left: string | null | undefined,
  right: string | null | undefined,
  direction: 1 | -1,
): number {
  const leftTime = parseDate(left);
  const rightTime = parseDate(right);
  if (leftTime === null && rightTime === null) return 0;
  // Unknown timestamps sort last in both directions.
  if (leftTime === null) return 1;
  if (rightTime === null) return -1;
  return (leftTime - rightTime) * direction;
}

function compareNullableNumbers(
  left: number | null | undefined,
  right: number | null | undefined,
  direction: 1 | -1,
): number {
  const leftValue = isMeasured(left) ? left : null;
  const rightValue = isMeasured(right) ? right : null;
  return compareMeasuredLast(leftValue, rightValue, direction);
}

/**
 * Best Sharpe of a strategy. `best_sharpe` wins when the backend measures it;
 * the optional index (built from `/api/backtests/all`) covers payloads where
 * that field is not populated. Unknown stays null.
 */
export function strategyBestSharpe(
  strategy: StrategyMeta,
  sharpeIndex?: ReadonlyMap<string, number>,
): number | null {
  if (isMeasured(strategy.best_sharpe)) return strategy.best_sharpe;
  if (!sharpeIndex) return null;
  const direct = sharpeIndex.get(strategy.slug.trim().toLowerCase());
  const byName = sharpeIndex.get(strategy.name.trim().toLowerCase());
  const value = direct ?? byName;
  return value === undefined ? null : value;
}

function strategyTokens(item: BacktestMetadataItem): string[] {
  return [item.strategy_slug, item.strategy_name]
    .filter((value): value is string => Boolean(value))
    .map((value) => value.trim().toLowerCase())
    .filter(Boolean);
}

/**
 * Index of the best measured Sharpe per strategy slug/name, built from the
 * unpaged `/api/backtests/all` metadata list. Used when a strategy payload
 * does not carry a measured `best_sharpe`.
 */
export function buildStrategySharpeIndex(
  metadata: readonly BacktestMetadataItem[] | null | undefined,
): Map<string, number> {
  const index = new Map<string, number>();
  if (!metadata) return index;
  for (const item of metadata) {
    const sharpe = item.sharpe_ratio;
    if (!isMeasured(sharpe)) continue;
    for (const token of strategyTokens(item)) {
      const current = index.get(token);
      if (current === undefined || sharpe > current) index.set(token, sharpe);
    }
  }
  return index;
}

export type StrategyBacktestSortKey =
  | "sharpe"
  | "psr"
  | "pValue"
  | "totalReturn"
  | "maxDrawdown"
  | "tradeCount"
  | "created"
  | "symbol"
  | "timeframe";

/** The backtest rows the detail page renders, with metrics joined by id. */
export interface StrategyBacktestRow {
  id: string;
  /** Canonical id of the matched `/api/backtests/all` item, when it differs from `id`. */
  metadataId?: string | null;
  title: string;
  notes: string;
  strategySlug: string;
  engine: string;
  symbols: string[];
  timeframes: string[];
  start: string;
  end: string;
  tradeCount: number;
  createdAt: string;
  sharpe: number | null;
  psr: number | null;
  pValue: number | null;
  totalReturn: number | null;
  maxDrawdown: number | null;
}

type StrategyBacktestSource = StrategyDetail["backtests"][number] & {
  sharpe?: number | null;
  psr?: number | null;
  p_value?: number | null;
  total_return?: number | null;
  max_drawdown?: number | null;
};

/**
 * Joins the strategy's embedded backtest summaries with the richer metadata
 * list (`/api/backtests/all`) by id. Metrics the payload already carries win;
 * everything unmeasured stays null (never 0).
 */
function strategyMetadataMatches(
  detail: { slug: string; name: string },
  backtest: StrategyBacktestSource,
  item: BacktestMetadataItem,
): boolean {
  const wanted = new Set(
    [detail.slug, detail.name, backtest.strategy_slug, backtest.title]
      .filter((value): value is string => Boolean(value))
      .map((value) => value.trim().toLowerCase()),
  );
  const actual = [item.strategy_slug, item.strategy_name]
    .filter((value): value is string => Boolean(value))
    .map((value) => value.trim().toLowerCase());
  return actual.some((value) => wanted.has(value));
}

/**
 * The embedded strategy payload and `/api/backtests/all` use different ids for
 * the same run (and sometimes different name spellings), so join on the stable
 * run identity first and fall back to strategy + period + symbol/timeframe +
 * trade count. A miss leaves the metrics null rather than inventing a match.
 */
function findMetadataForBacktest(
  detail: { slug: string; name: string },
  backtest: StrategyBacktestSource,
  metadata: readonly BacktestMetadataItem[],
): BacktestMetadataItem | null {
  const byId = metadata.find((item) => item.id === backtest.id);
  if (byId) return byId;
  const start = (backtest.backtest_start ?? "").slice(0, 10);
  const end = (backtest.backtest_end ?? "").slice(0, 10);
  const timeframe = backtest.timeframes.length === 1 ? backtest.timeframes[0] : "";
  return (
    metadata.find((item) => {
      if ((item.start_date ?? "").slice(0, 10) !== start) return false;
      if ((item.end_date ?? "").slice(0, 10) !== end) return false;
      if (item.trade_count !== backtest.trade_count) return false;
      if (timeframe && item.timeframe !== timeframe) return false;
      if (backtest.symbols.length === 1 && !item.symbols.includes(backtest.symbols[0])) {
        return false;
      }
      return strategyMetadataMatches(detail, backtest, item);
    }) ?? null
  );
}

export function buildStrategyBacktestRows(
  detail: Pick<StrategyDetail, "slug" | "name"> & {
    backtests: readonly StrategyBacktestSource[];
  },
  metadata: readonly BacktestMetadataItem[] | null | undefined,
): StrategyBacktestRow[] {
  const metadataList = metadata ?? [];
  return detail.backtests.map((backtest) => {
    const item = findMetadataForBacktest(detail, backtest, metadataList);
    const sharpe = isMeasured(backtest.sharpe)
      ? backtest.sharpe
      : isMeasured(item?.sharpe_ratio)
        ? item.sharpe_ratio
        : null;
    const psr = isMeasured(backtest.psr)
      ? backtest.psr
      : isMeasured(item?.psr)
        ? item.psr
        : null;
    const pValue = isMeasured(backtest.p_value)
      ? backtest.p_value
      : isMeasured(item?.p_value)
        ? item.p_value
        : null;
    const totalReturn = isMeasured(backtest.total_return)
      ? backtest.total_return
      : isMeasured(item?.total_return)
        ? item.total_return
        : null;
    const maxDrawdown = isMeasured(backtest.max_drawdown)
      ? backtest.max_drawdown
      : isMeasured(item?.max_drawdown)
        ? item.max_drawdown
        : null;
    return {
      id: backtest.id,
      metadataId: item?.id ?? null,
      title: backtest.title || backtest.id,
      notes: backtest.notes ?? "",
      strategySlug: backtest.strategy_slug || detail.slug,
      engine: backtest.engine,
      symbols: backtest.symbols ?? [],
      timeframes: backtest.timeframes ?? [],
      start: backtest.backtest_start ?? "",
      end: backtest.backtest_end ?? "",
      tradeCount: backtest.trade_count ?? 0,
      createdAt: backtest.created_at ?? "",
      sharpe,
      psr,
      pValue,
      totalReturn,
      maxDrawdown,
    };
  });
}

export function sortStrategyBacktests(
  backtests: readonly StrategyBacktestRow[],
  key: StrategyBacktestSortKey,
  direction: "asc" | "desc",
): StrategyBacktestRow[] {
  const directionFactor = direction === "asc" ? 1 : -1;
  return [...backtests].sort((left, right) => {
    switch (key) {
      case "sharpe":
        return compareMeasuredLast(left.sharpe, right.sharpe, directionFactor);
      case "psr":
        return compareMeasuredLast(left.psr, right.psr, directionFactor);
      case "pValue":
        return compareMeasuredLast(left.pValue, right.pValue, directionFactor);
      case "totalReturn":
        return compareMeasuredLast(left.totalReturn, right.totalReturn, directionFactor);
      case "maxDrawdown":
        return compareMeasuredLast(left.maxDrawdown, right.maxDrawdown, directionFactor);
      case "tradeCount":
        return compareMeasuredLast(left.tradeCount, right.tradeCount, directionFactor);
      case "created":
        return compareNullableDates(left.createdAt, right.createdAt, directionFactor);
      case "symbol":
        return left.symbols.join(", ").localeCompare(right.symbols.join(", "), undefined, {
          sensitivity: "base",
        }) * directionFactor;
      case "timeframe":
        return left.timeframes.join(", ").localeCompare(right.timeframes.join(", "), undefined, {
          sensitivity: "base",
        }) * directionFactor;
      default: {
        const exhaustive: never = key;
        return exhaustive;
      }
    }
  });
}

export function sortStrategies(
  strategies: readonly StrategyMeta[],
  key: StrategySortKey,
  direction: "asc" | "desc",
  bestSharpe: (strategy: StrategyMeta) => number | null = (strategy) =>
    strategyBestSharpe(strategy),
): StrategyMeta[] {
  const directionFactor = direction === "asc" ? 1 : -1;
  return [...strategies].sort((left, right) => {
    switch (key) {
      case "name":
        return left.name.localeCompare(right.name, undefined, { sensitivity: "base" }) * directionFactor;
      case "created":
        return compareNullableDates(left.created_at, right.created_at, directionFactor);
      case "backtests":
        return compareNullableNumbers(left.backtest_count, right.backtest_count, directionFactor);
      case "sharpe":
        return compareMeasuredLast(bestSharpe(left), bestSharpe(right), directionFactor);
      default: {
        const exhaustive: never = key;
        return exhaustive;
      }
    }
  });
}

export interface StrategyMatrixCell {
  /** Best measured Sharpe in the cell, or null when no run measured it. */
  sharpe: number | null;
  /** Backtest with that Sharpe, when one exists; otherwise the only run. */
  backtestId: string | null;
  /** Whether this cell has a run, even when its Sharpe is unmeasured. */
  hasRun: boolean;
}

export interface StrategyMatrix {
  symbols: string[];
  timeframes: string[];
  /** cells[symbolIndex][timeframeIndex] */
  cells: StrategyMatrixCell[][];
}

/**
 * Aggregates a strategy's backtests into a symbol x timeframe grid of the best
 * Sharpe. A run covering several symbols contributes its Sharpe to each symbol
 * at its timeframe; a cell with runs but no measured Sharpe keeps `hasRun` and
 * a null Sharpe. Cells without a run are all-null and `hasRun: false`.
 */
export function buildStrategyMatrix(
  backtests: readonly StrategyBacktestRow[],
): StrategyMatrix {
  const symbols = unique(backtests.flatMap((backtest) => backtest.symbols)).sort((a, b) =>
    a.localeCompare(b, undefined, { sensitivity: "base" }),
  );
  const timeframes = unique(
    backtests.flatMap((backtest) => backtest.timeframes),
  ).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));
  const cells = symbols.map((symbol) =>
    timeframes.map((timeframe) => {
      const candidates = backtests.filter(
        (backtest) =>
          backtest.symbols.includes(symbol) && backtest.timeframes.includes(timeframe),
      );
      if (candidates.length === 0) {
        return { sharpe: null, backtestId: null, hasRun: false };
      }
      const measured = candidates
        .filter((backtest) => isMeasured(backtest.sharpe))
        .sort((left, right) => (right.sharpe as number) - (left.sharpe as number));
      const best = measured[0];
      if (best) {
        return { sharpe: best.sharpe, backtestId: best.id, hasRun: true };
      }
      const fallback = candidates[0];
      return { sharpe: null, backtestId: fallback?.id ?? null, hasRun: true };
    }),
  );
  return { symbols, timeframes, cells };
}

/** Optimizations whose base backtest belongs to this strategy. */
export function filterOptimizationsForStrategy(
  optimizations: readonly OptimizationSummary[],
  backtestIds: readonly string[],
): OptimizationSummary[] {
  const ids = new Set(backtestIds);
  return optimizations.filter((optimization) => ids.has(optimization.base_backtest_id));
}

/**
 * Every id a strategy's backtest answers to: the embedded (legacy) id and the
 * canonical metadata id. Optimizations reference the canonical `native-...` id.
 */
export function strategyBacktestIds(
  rows: readonly Pick<StrategyBacktestRow, "id" | "metadataId">[],
): string[] {
  return rows.flatMap((row) => (row.metadataId ? [row.id, row.metadataId] : [row.id]));
}
