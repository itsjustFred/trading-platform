import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";

import { getBenchmark, getSymbols } from "../../api/client";
import { describeError } from "../../lib/errorMessage";
import { benchmarkReturnPct, orderBenchmarkSymbols, type BenchmarkOption } from "../../lib/benchmarkSelect";
import { toEquityPoints } from "../../lib/backtestDetail";
import type { EquityChartPoint } from "../../ui";

export interface BenchmarkState {
  options: BenchmarkOption[];
  points: EquityChartPoint[];
  /** Buy-and-hold return over the window in percent; null when unknown. */
  returnPct: number | null;
  loading: boolean;
  /** Inline message for a missing/failed benchmark, "" when fine. */
  error: string;
}

/**
 * Selectable buy-and-hold benchmark: the backend's symbol list (ordered with
 * `traded` first) plus the chosen symbol's close series over `start`..`end`
 * (YYYY-MM-DD, "" = unbounded).
 */
export function useBenchmark(
  symbol: string,
  start: string,
  end: string,
  traded: ReadonlyArray<string>,
): BenchmarkState {
  const symbolsQuery = useQuery({
    queryKey: ["symbols"],
    queryFn: getSymbols,
    staleTime: 10 * 60_000,
  });
  const available = symbolsQuery.data?.symbols;
  const tradedKey = traded.join("|");
  const options = useMemo(
    () => orderBenchmarkSymbols(available ?? [], tradedKey ? tradedKey.split("|") : []),
    [available, tradedKey],
  );

  const query = useQuery({
    queryKey: ["benchmark", symbol, start, end],
    queryFn: () => getBenchmark(symbol, start, end),
    enabled: Boolean(symbol),
    retry: false,
  });
  const points = useMemo(() => (symbol ? toEquityPoints(query.data?.equity) : []), [symbol, query.data]);
  const returnPct = useMemo(() => benchmarkReturnPct(points), [points]);

  let error = "";
  if (symbol && query.isError) {
    error = describeError(query.error, `Could not load ${symbol} benchmark`);
  } else if (symbol && query.isSuccess && points.length < 2) {
    error = `Not enough ${symbol} data in this window to draw a benchmark.`;
  }
  return { options, points, returnPct, loading: Boolean(symbol) && query.isFetching, error };
}
