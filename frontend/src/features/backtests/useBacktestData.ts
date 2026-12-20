import { useQuery } from "@tanstack/react-query";

import { getDataCategory, getDataCheck } from "../../api/client";
import { useSymbols } from "../../api/queries";
import { useDebouncedValue } from "../../hooks/useDebouncedValue";
import {
  categoryForSymbol,
  findSymbolCoverage,
  type SymbolCoverage,
} from "../../lib/backtestForm";

// Availability checks run one request per symbol; debounced so typing a symbol
// list does not fire N requests per keystroke.
const AVAILABILITY_CHECK_DEBOUNCE_MS = 400;

export interface BacktestDataStatus {
  /** Symbol -> asset-class category from `/api/symbols`. */
  categories: Record<string, string[]>;
  /** Category of the primary symbol, if known. */
  category: string | null;
  /** Data catalog coverage of the primary symbol, once the category loaded. */
  coverage: SymbolCoverage | null;
  coverageLoading: boolean;
  /** A debounced availability check is in flight. */
  checking: boolean;
  /** Symbols whose requested range is not fully available. */
  missingSymbols: string[];
  /** Warning text when any symbol lacks data for the requested range. */
  warning: string | null;
  /** Availability-check failure text (the check is advisory; the run may still work). */
  checkError: string | null;
}

/**
 * Fetch what the form needs to know about the data: asset-class categories for
 * the leverage default, catalog coverage (available range and timeframes) for
 * the end-date default and modeling-resolution default, and the debounced
 * per-symbol availability check.
 */
export function useBacktestData(
  symbols: string[],
  timeframe: string,
  start: string,
  end: string,
): BacktestDataStatus {
  const symbolsQuery = useSymbols();
  const categories = symbolsQuery.data?.categories ?? {};
  const primarySymbol = symbols[0] ?? "";
  const category = categoryForSymbol(categories, primarySymbol);

  const categoryQuery = useQuery({
    queryKey: ["data-category", category],
    queryFn: () => getDataCategory(category as string),
    enabled: Boolean(category),
    staleTime: 60_000,
  });

  const coverage = primarySymbol
    ? findSymbolCoverage(categoryQuery.data?.symbols ?? [], primarySymbol, timeframe)
    : null;

  // Debounce the joined key so a freshly built array every render does not
  // restart the timer; only a changed symbol list starts a new availability check.
  const symbolsKey = symbols.join(",");
  const debouncedKey = useDebouncedValue(symbolsKey, AVAILABILITY_CHECK_DEBOUNCE_MS);
  const debouncedSymbols = debouncedKey ? debouncedKey.split(",") : [];
  const checkQuery = useQuery({
    queryKey: ["data-check", debouncedKey, timeframe, start, end],
    queryFn: async () => {
      const results = await Promise.all(
        debouncedSymbols.map(async (symbol) => ({
          symbol,
          ...(await getDataCheck(symbol, timeframe, start, end)),
        })),
      );
      return results;
    },
    enabled: debouncedSymbols.length > 0 && Boolean(timeframe),
    staleTime: 30_000,
  });

  const missingSymbols = (checkQuery.data ?? [])
    .filter((entry) => !entry.available)
    .map((entry) => entry.symbol);

  let warning: string | null = null;
  if (missingSymbols.length > 0) {
    const preview = missingSymbols.slice(0, 3).join(", ");
    const suffix = missingSymbols.length > 3 ? `, +${missingSymbols.length - 3} more` : "";
    warning = `Data not available for ${preview}${suffix} on ${timeframe} in this range (it will be downloaded first, ~2min per symbol).`;
  }

  const checkError =
    checkQuery.isError && checkQuery.error instanceof Error && checkQuery.error.message.trim() !== ""
      ? checkQuery.error.message
      : checkQuery.isError
        ? "Could not check data availability"
        : null;

  return {
    categories,
    category,
    coverage,
    coverageLoading: categoryQuery.isFetching,
    checking: checkQuery.isFetching,
    missingSymbols,
    warning,
    checkError,
  };
}
