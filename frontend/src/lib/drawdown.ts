import type { EquityChartPoint } from "../ui/charts/equitySeries.ts";

export type DrawdownUnit = "percent" | "dollar";

export const DRAWDOWN_UNIT_STORAGE_KEY = "tp.equityChart.drawdownUnit";

export interface DrawdownPoint {
  time: number;
  /** Running peak up to and including this point. */
  peak: number;
  /** <= 0. Percent points (-12.5 = -12.5%) or currency units, per `unit`. */
  value: number;
}

/**
 * Drawdown of an equity series against its running peak. `percent` is
 * `(equity / peak - 1) * 100`, `dollar` is `equity - peak`. The first point is
 * always 0; a non-positive peak yields 0 in percent mode (undefined ratio).
 * Input must already be sorted (see `normalizeEquitySeries`).
 */
export function drawdownSeries(
  points: ReadonlyArray<EquityChartPoint>,
  unit: DrawdownUnit,
): DrawdownPoint[] {
  const out: DrawdownPoint[] = [];
  let peak = Number.NEGATIVE_INFINITY;
  for (const point of points) {
    if (point.equity > peak) peak = point.equity;
    const gap = point.equity - peak;
    const value = unit === "dollar" ? gap : peak > 0 ? (gap / peak) * 100 : 0;
    out.push({ time: point.time, peak, value: value === 0 ? 0 : value });
  }
  return out;
}

/** Most negative drawdown value, or null for an empty series. */
export function maxDrawdown(series: ReadonlyArray<DrawdownPoint>): number | null {
  if (series.length === 0) return null;
  return series.reduce((worst, point) => Math.min(worst, point.value), 0);
}

export function parseDrawdownUnit(raw: string | null | undefined): DrawdownUnit {
  return raw === "dollar" ? "dollar" : "percent";
}

export function formatDrawdown(
  value: number,
  unit: DrawdownUnit,
  formatMoney: (value: number) => string,
): string {
  if (!Number.isFinite(value)) return "—";
  if (unit === "percent") return `${value.toFixed(2)}%`;
  return value < 0 ? `-${formatMoney(-value)}` : formatMoney(value);
}
