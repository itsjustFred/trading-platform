import { useMemo } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";

import {
  getBacktestCapm,
  getBacktestEquity,
  getBacktestInfo,
  getBacktestStats,
  getBacktestTrades,
  getBenchmark,
} from "../../api/client";
import type { BacktestStats } from "../../api/types";
import { capmBenchmarkFor, toEquityPoints } from "../../lib/backtestDetail";

export const TRADE_PAGE_SIZE = 100;

/**
 * Data loading for the backtest detail page: info, stats, sampled equity,
 * the current trade page, the optional benchmark overlay and CAPM analysis.
 */
export function useBacktestDetailData(
  id: string | undefined,
  tradePage: number,
  benchmarkSymbol: string,
) {
  const infoQuery = useQuery({
    queryKey: ["backtest-info", id],
    queryFn: () => getBacktestInfo(id as string),
    enabled: Boolean(id),
  });
  const statsQuery = useQuery({
    queryKey: ["backtest-stats", id],
    queryFn: () => getBacktestStats(id as string),
    enabled: Boolean(id),
  });
  const equityQuery = useQuery({
    queryKey: ["backtest-equity", id],
    queryFn: () =>
      getBacktestEquity(id as string, { max_points: 4000, sampling: "minmax" }),
    enabled: Boolean(id),
  });
  const tradesQuery = useQuery({
    queryKey: ["backtest-trades", id, tradePage],
    queryFn: () =>
      getBacktestTrades(id as string, {
        offset: (tradePage - 1) * TRADE_PAGE_SIZE,
        limit: TRADE_PAGE_SIZE,
      }),
    enabled: Boolean(id),
    placeholderData: keepPreviousData,
  });

  const info = infoQuery.data ?? null;
  const stats: BacktestStats | null = statsQuery.data ?? null;
  const start = info?.timeframe?.start?.slice(0, 10) || "";
  const end = info?.timeframe?.end?.slice(0, 10) || "";

  const benchmarkQuery = useQuery({
    queryKey: ["benchmark", benchmarkSymbol, start, end],
    queryFn: () => getBenchmark(benchmarkSymbol, start, end),
    enabled: Boolean(benchmarkSymbol && info),
    retry: false,
  });
  // CAPM has its own benchmark (never the traded instrument by default), so it
  // is resolved here rather than taken from the equity overlay choice.
  const capmBenchmark = capmBenchmarkFor(benchmarkSymbol, info?.symbols ?? []);
  const capmQuery = useQuery({
    queryKey: ["backtest-capm", id, capmBenchmark],
    queryFn: () => getBacktestCapm(id as string, capmBenchmark),
    enabled: Boolean(id && info),
    retry: false,
  });

  const equityPoints = useMemo(
    () => toEquityPoints(equityQuery.data),
    [equityQuery.data],
  );
  const benchmarkPoints = useMemo(
    () => toEquityPoints(benchmarkQuery.data?.equity),
    [benchmarkQuery.data],
  );
  const trades = tradesQuery.data ?? [];

  return {
    infoQuery,
    statsQuery,
    equityQuery,
    tradesQuery,
    benchmarkQuery,
    capmQuery,
    capmBenchmark,
    info,
    stats,
    trades,
    equityPoints,
    benchmarkPoints,
    hasMoreTrades: trades.length >= TRADE_PAGE_SIZE,
  };
}
