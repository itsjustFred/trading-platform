import { useQuery } from "@tanstack/react-query";

import { getBacktestInfo } from "../../api/client";

/** Where "Run a base backtest first" goes, pre-filtered to the base run's strategy when known. */
export function baseRunLink(slug: string | undefined): string {
  return slug ? `/backtests/new?strategy=${encodeURIComponent(slug)}` : "/backtests/new";
}

/** Base-run details, loaded only once an id is selected. */
export function useBaseBacktestInfo(id: string) {
  return useQuery({
    queryKey: ["backtest-info", id],
    queryFn: () => getBacktestInfo(id),
    enabled: id.length > 0,
    staleTime: 300_000,
  });
}
