import { keepPreviousData, useQuery } from "@tanstack/react-query";

import {
  getBacktestEquityPreviews,
  getBacktestMatrix,
  getBacktestsAll,
} from "../../api/client";
import type { BacktestMetadataItem } from "../../api/types";

/** Shared key so every mutation on this page refreshes the one list. */
export const BACKTESTS_ALL_QUERY_KEY = ["backtests-all"] as const;

function normalizeRow(row: BacktestMetadataItem): BacktestMetadataItem {
  return { ...row, symbols: Array.isArray(row.symbols) ? row.symbols : [] };
}

/** The full, unpaged metadata list. Filtering and paging happen in the page. */
export function useBacktestsList() {
  return useQuery({
    queryKey: BACKTESTS_ALL_QUERY_KEY,
    queryFn: async () => {
      const rows = await getBacktestsAll();
      return (rows ?? []).map(normalizeRow);
    },
  });
}

/**
 * Equity previews for the rows on screen only. Previews of a page are cached
 * per id set, and the previous page's previews stay on screen while the next
 * batch loads. A failed batch leaves the sparkline slot as "no preview".
 */
export function useBacktestPreviews(ids: readonly string[]) {
  return useQuery({
    queryKey: ["backtest-equity-previews", ids.join(",")],
    queryFn: () => getBacktestEquityPreviews([...ids], 48),
    enabled: ids.length > 0,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
    placeholderData: keepPreviousData,
  });
}

/** The matrix summary, fetched only while the maintenance menu is open. */
export function useBacktestMatrixSummary(enabled: boolean) {
  return useQuery({
    queryKey: ["backtest-matrix-summary"],
    queryFn: () => getBacktestMatrix(),
    enabled,
    retry: false,
    staleTime: 60_000,
  });
}
