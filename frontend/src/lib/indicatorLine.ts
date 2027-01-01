import { CHART_COLORS } from "../ui/charts/chartTheme.ts";

export type IndicatorLinePoint = {
  time: number;
  value: number | null;
  /** 1 (up) / -1 (down) for a line that switches sides, e.g. Supertrend. */
  direction?: 1 | -1;
};

export type StyledLinePoint = { time: number; value?: number; color?: string };

const INVISIBLE = "rgba(0,0,0,0)";

const hasValue = (point: IndicatorLinePoint | undefined): boolean =>
  point !== undefined && point.value !== null && Number.isFinite(point.value);

/** True for a line whose points say which side of the price it is on. */
export function isDirectional(points: readonly IndicatorLinePoint[]): boolean {
  return points.some((point) => point.direction !== undefined);
}

/**
 * Points for a lightweight-charts line that really breaks.
 *
 * The library joins the points on both sides of a gap. A point's colour applies
 * to the segment that starts there, so the last point before a gap or a change
 * of direction gets an invisible one and nothing is drawn across.
 */
export function styledLineData(points: readonly IndicatorLinePoint[]): StyledLinePoint[] {
  return points.map((point, index) => {
    if (point.value === null || !hasValue(point)) return { time: point.time };
    const next = points[index + 1];
    if (next !== undefined && (!hasValue(next) || next.direction !== point.direction)) {
      return { time: point.time, value: point.value, color: INVISIBLE };
    }
    if (point.direction === undefined) return { time: point.time, value: point.value };
    return {
      time: point.time,
      value: point.value,
      color: point.direction === 1 ? CHART_COLORS.success : CHART_COLORS.danger,
    };
  });
}

/**
 * A recorded series names the symbol it was computed on. Auto-detected series are computed on the replay's primary symbol only. On
 * another symbol's candles they would be another instrument's prices.
 */
export function indicatorFitsSymbol(
  indicator: { auto_detected?: boolean; style?: { symbol?: string } },
  symbol: string,
  primarySymbol: string | undefined,
): boolean {
  const recordedOn = indicator.style?.symbol;
  if (recordedOn) return symbol.toUpperCase() === recordedOn.toUpperCase();
  if (indicator.auto_detected !== true || !primarySymbol) return true;
  return symbol.toUpperCase() === primarySymbol.toUpperCase();
}
