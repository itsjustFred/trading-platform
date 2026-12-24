/**
 * Data shaping for the optimization detail page.
 *
 * Three sources feed one comparison table, joined by trial number:
 * - `top_trials[].raw_metric_value`: the in-sample (train) value of the raw target metric.
 * - `three_way.selection.ranked_top_set`: the validation value and validation rank.
 * - `three_way.test_distribution.ranked_by_test`: the test value and test rank.
 *
 * Every value stays in the raw target-metric unit. The study objective can be
 * risk-adjusted, and mixing it with the raw validation or test value would
 * compare two different quantities, so the objective is never used here.
 * Unmeasured values are `null`, never 0.
 */
import { toPercentPointsForKey } from "../api/metricScale.ts";
import type {
  OptimizationDetail,
  OptimizationStatValue,
  StrategyParameterValue,
  ThreeWayPayload,
} from "../api/types.ts";
import { measuredOrNull } from "./backtestListMetrics.ts";
import { formatUsd } from "./statFormat.ts";

export interface ComparisonRow {
  trial: number;
  /** Raw target metric on the train window (in-sample). */
  inSample: number | null;
  /** Raw target metric on the validation window. Three-way runs only. */
  validation: number | null;
  /** Raw target metric on the untouched holdout. Three-way runs only. */
  test: number | null;
  validationRank: number | null;
  testRank: number | null;
  isWinner: boolean;
  params: Record<string, StrategyParameterValue>;
}

type ComparisonSource = Pick<OptimizationDetail, "top_trials"> & { three_way?: ThreeWayPayload | null };

/** Trials that appear in either source, best validation rank first; unranked trials follow by in-sample value. */
export function buildComparisonRows(source: ComparisonSource): ComparisonRow[] {
  const rows = new Map<number, ComparisonRow>();

  const rowFor = (trial: number): ComparisonRow => {
    const existing = rows.get(trial);
    if (existing) return existing;
    const created: ComparisonRow = {
      trial,
      inSample: null,
      validation: null,
      test: null,
      validationRank: null,
      testRank: null,
      isWinner: false,
      params: {},
    };
    rows.set(trial, created);
    return created;
  };

  for (const trial of source.top_trials) {
    const row = rowFor(trial.number);
    row.inSample = measuredOrNull(trial.raw_metric_value);
    row.params = trial.params;
  }

  for (const entry of source.three_way?.selection.ranked_top_set ?? []) {
    const row = rowFor(entry.trial_number);
    row.validation = measuredOrNull(entry.validation_metric_value);
    row.validationRank = entry.rank;
    row.isWinner = entry.is_winner;
    if (Object.keys(row.params).length === 0) {
      row.params = entry.params;
    }
  }

  for (const entry of source.three_way?.test_distribution.ranked_by_test ?? []) {
    const row = rowFor(entry.number);
    row.test = measuredOrNull(entry.test_metric_value);
    row.testRank = entry.test_rank;
  }

  return [...rows.values()].sort((left, right) => {
    if (left.validationRank !== null || right.validationRank !== null) {
      if (left.validationRank === null) return 1;
      if (right.validationRank === null) return -1;
      return left.validationRank - right.validationRank || left.trial - right.trial;
    }
    if (left.inSample === null || right.inSample === null) {
      if (left.inSample === null && right.inSample === null) return left.trial - right.trial;
      return left.inSample === null ? 1 : -1;
    }
    return right.inSample - left.inSample || left.trial - right.trial;
  });
}

export type ScatterSource = "inSample" | "validation" | "test";

export interface ScatterPoint {
  trial: number;
  x: number;
  y: number;
  isWinner: boolean;
}

/** Parameter names that hold a finite number in at least one row, A to Z. */
export function numericParameterNames(rows: readonly ComparisonRow[]): string[] {
  const names = new Set<string>();
  for (const row of rows) {
    for (const [name, value] of Object.entries(row.params)) {
      if (typeof value === "number" && Number.isFinite(value)) {
        names.add(name);
      }
    }
  }
  return [...names].sort((left, right) => left.localeCompare(right));
}

/** Points for "parameter value vs score". Rows without a finite value on either axis are left out. */
export function parameterScatter(
  rows: readonly ComparisonRow[],
  parameter: string,
  source: ScatterSource,
): ScatterPoint[] {
  const points: ScatterPoint[] = [];
  for (const row of rows) {
    const x = row.params[parameter];
    const y = row[source];
    if (typeof x === "number" && Number.isFinite(x) && y !== null) {
      points.push({ trial: row.trial, x, y, isWinner: row.isWinner });
    }
  }
  return points;
}

/** Points for "in-sample vs validation" or "in-sample vs test". */
export function scoreScatter(rows: readonly ComparisonRow[], against: "validation" | "test"): ScatterPoint[] {
  const points: ScatterPoint[] = [];
  for (const row of rows) {
    const y = row[against];
    if (row.inSample !== null && y !== null) {
      points.push({ trial: row.trial, x: row.inSample, y, isWinner: row.isWinner });
    }
  }
  return points;
}

export type OverfittingState = "passed" | "flagged" | "not-computed";

/** The overfitting verdict in one word. Absent for runs without a three-way split. */
export function overfittingState(threeWay: ThreeWayPayload | null | undefined): OverfittingState {
  if (!threeWay) return "not-computed";
  return threeWay.overfitting.passed ? "passed" : "flagged";
}

/**
 * A stat for the stats panels. Percent-scale stats are converted to points
 * through the payload's declared scale; a non-finite value is unknown (`null`,
 * which the caller shows as "—"), never 0.
 */
export function formatStatCell(key: string, value: OptimizationStatValue): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return null;
  }
  if (key === "total_pnl") {
    return formatUsd(value, 2);
  }
  if (key === "cagr" || key === "win_rate" || key === "max_drawdown_pct") {
    const points = toPercentPointsForKey("optimization_panel_stats", key, value);
    return points == null ? null : `${points.toFixed(2)}%`;
  }
  if (key === "total_trades") {
    return value.toFixed(0);
  }
  return value.toFixed(3);
}

/**
 * The full period an optimization covers, with its splits named. A three-way
 * run's legacy `test_period` is the validation segment, so the holdout end comes
 * from `three_way.segments.test`; a two-way run is train + test.
 */
export function optimizationPeriodLabel(optimization: {
  train_period: { start: string; end: string };
  test_period: { start: string; end: string };
  three_way?: { segments: { test: { end: string } } } | null;
}): string {
  const start = optimization.train_period.start.slice(0, 10);
  const holdoutEnd = optimization.three_way?.segments.test.end ?? optimization.test_period.end;
  const end = holdoutEnd.slice(0, 10);
  const splits = optimization.three_way ? "train / validation / test" : "train / test";
  return `${start || "?"} → ${end || "?"} (${splits})`;
}

/** The single x value when every point shares it (a parameter the run did not vary), else `null`. */
export function singleDistinctX(points: readonly { x: number }[]): number | null {
  if (points.length === 0) return null;
  const first = points[0].x;
  return points.every((point) => point.x === first) ? first : null;
}

/** Warning next to an out-of-sample stat measured on too few days, or null when it needs none. */
export function shortSampleWarning(
  key: string,
  shortSampleMetrics: readonly string[] | null | undefined,
): string | null {
  return shortSampleMetrics?.includes(key) ? "too few days" : null;
}
