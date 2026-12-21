import type { EquityChartPoint } from "../ui/charts/equitySeries.ts";

/** Well-known benchmarks listed right after the strategy's own symbols. */
export const COMMON_BENCHMARKS = [
  "SPY",
  "QQQ",
  "XAUUSD",
  "EURUSD",
  "GLD",
  "TLT",
  "IWM",
  "DIA",
] as const;

export interface BenchmarkOption {
  symbol: string;
  group: "Traded" | "Common" | "All";
}

export const MAX_BENCHMARK_RESULTS = 60;

/**
 * Options for the benchmark picker: the backtest's own symbols first, then
 * the common benchmarks, then everything else alphabetically. Only symbols
 * present in `available` (the backend's symbol list) are offered.
 */
export function orderBenchmarkSymbols(
  available: ReadonlyArray<string>,
  traded: ReadonlyArray<string>,
): BenchmarkOption[] {
  const have = new Set(available.map((s) => s.toUpperCase()));
  const seen = new Set<string>();
  const out: BenchmarkOption[] = [];
  const push = (symbol: string, group: BenchmarkOption["group"]) => {
    const key = symbol.trim().toUpperCase();
    if (!key || seen.has(key) || !have.has(key)) return;
    seen.add(key);
    out.push({ symbol: key, group });
  };
  traded.forEach((s) => push(s, "Traded"));
  COMMON_BENCHMARKS.forEach((s) => push(s, "Common"));
  [...have].sort((a, b) => a.localeCompare(b)).forEach((s) => push(s, "All"));
  return out;
}

/** Case-insensitive search: prefix matches rank before substring matches. */
export function filterBenchmarkOptions(
  options: ReadonlyArray<BenchmarkOption>,
  query: string,
  limit = MAX_BENCHMARK_RESULTS,
): BenchmarkOption[] {
  const q = query.trim().toUpperCase();
  if (!q) return options.slice(0, limit);
  const prefix: BenchmarkOption[] = [];
  const contains: BenchmarkOption[] = [];
  for (const option of options) {
    if (option.symbol.startsWith(q)) prefix.push(option);
    else if (option.symbol.includes(q)) contains.push(option);
  }
  return [...prefix, ...contains].slice(0, limit);
}

/** Total return of a series in percent, or null when it cannot be measured. */
export function benchmarkReturnPct(points: ReadonlyArray<EquityChartPoint>): number | null {
  if (points.length < 2) return null;
  const first = points[0].equity;
  const last = points[points.length - 1].equity;
  if (!Number.isFinite(first) || !Number.isFinite(last) || first <= 0) return null;
  return (last / first - 1) * 100;
}

export function formatSignedPct(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(1)}%`;
}

/** Date window (YYYY-MM-DD) covered by a series, "" when empty. */
export function seriesWindow(points: ReadonlyArray<EquityChartPoint>): { start: string; end: string } {
  if (points.length === 0) return { start: "", end: "" };
  const iso = (t: number) => new Date(t * 1000).toISOString().slice(0, 10);
  return { start: iso(points[0].time), end: iso(points[points.length - 1].time) };
}
