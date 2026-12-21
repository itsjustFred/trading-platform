/**
 * Points a sparkline draws, reduced to what its width can show.
 *
 * A live account's balance history runs to six figures of points; spreading
 * that into `Math.min(...)` overflows the call stack (the Live Hub crashed on
 * a 139k-point cTrader account), and drawing it costs far more than a 300 px
 * preview needs. The reduction keeps each bucket's lowest and highest value in
 * time order plus the first and last point, so the curve's extremes, start and
 * end survive.
 */
export type SparklineSeries = {
  values: number[];
  min: number;
  max: number;
};

export function sparklineSeries(data: readonly number[], width: number): SparklineSeries {
  const finite: number[] = [];
  for (const value of data) {
    if (Number.isFinite(value)) finite.push(Number(value));
  }
  const maxPoints = Math.max(2, Math.floor(width) * 2);
  const values = finite.length > maxPoints ? downsampleMinMax(finite, maxPoints) : finite;
  let min = Number.NaN;
  let max = Number.NaN;
  for (const value of values) {
    if (!(value >= min)) min = value;
    if (!(value <= max)) max = value;
  }
  return { values, min, max };
}

function downsampleMinMax(values: readonly number[], maxPoints: number): number[] {
  const last = values.length - 1;
  // First and last are kept on their own; every bucket contributes at most two.
  const bucketCount = Math.floor((maxPoints - 2) / 2);
  if (bucketCount === 0) return [values[0], values[last]];
  const step = (values.length - 2) / bucketCount;
  const kept: number[] = [values[0]];
  for (let bucket = 0; bucket < bucketCount; bucket += 1) {
    const start = 1 + Math.floor(bucket * step);
    const end = bucket === bucketCount - 1 ? last : 1 + Math.floor((bucket + 1) * step);
    if (start >= end) continue;
    let minIndex = start;
    let maxIndex = start;
    for (let index = start + 1; index < end; index += 1) {
      if (values[index] < values[minIndex]) minIndex = index;
      if (values[index] > values[maxIndex]) maxIndex = index;
    }
    if (minIndex === maxIndex) {
      kept.push(values[minIndex]);
    } else if (minIndex < maxIndex) {
      kept.push(values[minIndex], values[maxIndex]);
    } else {
      kept.push(values[maxIndex], values[minIndex]);
    }
  }
  kept.push(values[last]);
  return kept;
}
