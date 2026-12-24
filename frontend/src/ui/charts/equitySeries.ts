export interface EquityChartPoint {
  /** Unix seconds. */
  time: number;
  equity: number;
}

/**
 * Sorted, de-duplicated (last value per time wins), finite points:
 * lightweight-charts throws on unsorted or duplicate times.
 */
export function normalizeEquitySeries(
  points: ReadonlyArray<Partial<EquityChartPoint>> | null | undefined,
): EquityChartPoint[] {
  if (!Array.isArray(points)) return [];
  const byTime = new Map<number, number>();
  for (const point of points) {
    const time = Number(point?.time);
    const equity = Number(point?.equity);
    if (Number.isFinite(time) && Number.isFinite(equity)) byTime.set(Math.trunc(time), equity);
  }
  return [...byTime.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([time, equity]) => ({ time, equity }));
}
