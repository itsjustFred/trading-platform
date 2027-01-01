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
  return sortedSeries(points) ?? sortedByMap(points);
}

/**
 * The result in one pass while the times never go back, as in every stored curve;
 * `null` at the first one that does. A Map of 200,000 points costs over 100 ms, and a render needs several.
 */
function sortedSeries(points: ReadonlyArray<Partial<EquityChartPoint>>): EquityChartPoint[] | null {
  const series: EquityChartPoint[] = [];
  let last = Number.NEGATIVE_INFINITY;
  for (const point of points) {
    const time = Number(point?.time);
    const equity = Number(point?.equity);
    if (!Number.isFinite(time) || !Number.isFinite(equity)) continue;
    // `+ 0` turns -0 into 0, like a Map key.
    const second = Math.trunc(time) + 0;
    if (second < last) return null;
    if (second === last) series[series.length - 1].equity = equity;
    else series.push({ time: second, equity });
    last = second;
  }
  return series;
}

function sortedByMap(points: ReadonlyArray<Partial<EquityChartPoint>>): EquityChartPoint[] {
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
