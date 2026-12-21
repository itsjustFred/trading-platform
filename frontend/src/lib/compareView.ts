/**
 * View model for the backtest comparison page: which metrics are shown and how
 * each is formatted, the equity overlay and trade-distribution series, and the
 * selection in the URL. Pure logic; the page only lays it out.
 */
import {
  requireMetricScale,
  toPercentPoints,
  type PercentScale,
} from "../api/metricScale.ts";
import type {
  BacktestCompareSide,
  BacktestsCompareResponse,
  EquityPoint,
} from "../api/types.ts";
import { compareRow, type CompareDirection } from "./compareStats.ts";
import { UNAVAILABLE_STAT_TEXT } from "./statFormat.ts";
import type { Tone } from "../ui/tone.ts";

export type CompareStatKey = keyof BacktestsCompareResponse["backtest1"]["stats"];

export type CompareMetric = {
  key: CompareStatKey;
  label: string;
  better: CompareDirection;
} & (
  | { format: "percent"; scale: PercentScale }
  | { format: "number" | "currency" | "integer" }
);

// /api/backtests/compare is NOT unit-homogeneous: total_return stays in the
// engine's fraction, the rest are normalized to percent points (see
// _backtest_compare_payload in viewer/main.py). Every percent row therefore
// states its own scale, resolved from the per-payload contract table so the
// page cannot drift from the payload it reads.
export const COMPARE_METRICS: readonly CompareMetric[] = [
  {
    key: "total_return",
    label: "Total return",
    better: "higher",
    format: "percent",
    scale: requireMetricScale("backtest_compare", "total_return"),
  },
  { key: "net_profit", label: "Net profit", better: "higher", format: "currency" },
  { key: "sharpe_ratio", label: "Sharpe", better: "higher", format: "number" },
  {
    key: "psr",
    label: "PSR",
    better: "higher",
    format: "percent",
    // This payload rescales psr by 100; the other payloads serve the fraction.
    scale: requireMetricScale("backtest_compare", "psr"),
  },
  { key: "p_value", label: "p-value", better: "lower", format: "number" },
  {
    key: "cagr",
    label: "CAGR",
    better: "higher",
    format: "percent",
    scale: requireMetricScale("backtest_compare", "cagr"),
  },
  {
    key: "max_drawdown",
    label: "Max drawdown",
    better: "lower",
    format: "percent",
    scale: requireMetricScale("backtest_compare", "max_drawdown"),
  },
  {
    key: "win_rate",
    label: "Win rate",
    better: "higher",
    format: "percent",
    scale: requireMetricScale("backtest_compare", "win_rate"),
  },
  { key: "trade_count", label: "Trades", better: "higher", format: "integer" },
];

function measured(value: number | null): number | null {
  return value === null || !Number.isFinite(value) ? null : value;
}

/** Percent cell for a metric whose scale is declared on the metric itself. */
function percentPointsOf(value: number, metric: CompareMetric): number | null {
  if (metric.format !== "percent") return null;
  return toPercentPoints(value, metric.scale);
}

/** A metric's raw value as a table cell. Unmeasured renders as a dash, never 0. */
export function formatCompareValue(value: number | null, metric: CompareMetric): string {
  const finite = measured(value);
  if (finite === null) return UNAVAILABLE_STAT_TEXT;
  switch (metric.format) {
    case "currency":
      return `$${finite.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
    case "percent": {
      const points = percentPointsOf(finite, metric);
      return points === null ? UNAVAILABLE_STAT_TEXT : `${points.toFixed(2)}%`;
    }
    case "integer":
      return Math.trunc(finite).toLocaleString("en-US");
    case "number":
      return finite.toFixed(3);
  }
}

/** A metric's difference (second minus first), signed. */
export function formatCompareDelta(delta: number | null, metric: CompareMetric): string {
  const finite = measured(delta);
  if (finite === null) return UNAVAILABLE_STAT_TEXT;
  switch (metric.format) {
    case "currency":
      return `${finite >= 0 ? "+" : "-"}$${Math.abs(finite).toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
    case "percent": {
      const points = percentPointsOf(finite, metric);
      if (points === null) return UNAVAILABLE_STAT_TEXT;
      return `${finite >= 0 ? "+" : ""}${points.toFixed(2)}%`;
    }
    case "integer":
      return `${finite >= 0 ? "+" : ""}${Math.trunc(finite)}`;
    case "number":
      return finite.toFixed(3);
  }
}

/** Neutral for an unmeasured or flat delta; otherwise good or bad by which side wins. */
export function compareDeltaTone(delta: number | null, betterSecond: boolean): Tone {
  if (delta === null || delta === 0) return "neutral";
  return betterSecond ? "success" : "danger";
}

/** One metric's row: both values, the delta, and the tone of the delta. */
export function compareMetricRow(
  first: BacktestCompareSide,
  second: BacktestCompareSide,
  metric: CompareMetric,
) {
  const row = compareRow(
    measured(first.stats[metric.key]),
    measured(second.stats[metric.key]),
    metric.better,
  );
  return { ...row, tone: compareDeltaTone(row.delta, row.betterSecond) };
}

export interface EquityOverlayRow {
  time: number;
  label: string;
  first?: number;
  second?: number;
}

export function formatChartDate(unixSeconds: number): string {
  if (!Number.isFinite(unixSeconds)) return "";
  return new Date(unixSeconds * 1000).toISOString().slice(0, 10);
}

/** Both equity curves on one time axis, sorted by time; a point missing on one side has no value. */
export function equityOverlayRows(
  first: readonly EquityPoint[],
  second: readonly EquityPoint[],
): EquityOverlayRow[] {
  const byTime = new Map<number, EquityOverlayRow>();
  for (const point of first) {
    const entry = byTime.get(point.time) ?? { time: point.time, label: formatChartDate(point.time) };
    entry.first = point.equity;
    byTime.set(point.time, entry);
  }
  for (const point of second) {
    const entry = byTime.get(point.time) ?? { time: point.time, label: formatChartDate(point.time) };
    entry.second = point.equity;
    byTime.set(point.time, entry);
  }
  return [...byTime.values()].sort((left, right) => left.time - right.time);
}

export interface DistributionRow {
  name: string;
  first: number;
  second: number;
}

export function tradeDistributionRows(
  first: BacktestCompareSide["trade_distribution"],
  second: BacktestCompareSide["trade_distribution"],
): DistributionRow[] {
  return [
    { name: "Winning trades", first: first.winning_trades, second: second.winning_trades },
    { name: "Losing trades", first: first.losing_trades, second: second.losing_trades },
    { name: "Total trades", first: first.total_trades, second: second.total_trades },
  ];
}

/** Ids from the query string, trimmed, with blanks dropped. */
export function parseCompareIds(raw: string): string[] {
  return raw
    .split(",")
    .map((entry) => entry.trim())
    .filter(Boolean);
}

export const COMPARE_SELECTION_ERROR = "Select exactly 2 backtests to compare.";
