/**
 * Filtering for the base-backtest picker on the "New optimization" form.
 *
 * Matching is a case-insensitive substring test on each field, so "ema" finds
 * "EMA Cross" and "btc" finds "BTCUSDT". An empty field matches everything.
 */
import type { BacktestMetadataItem } from "../api/types.ts";

export interface BaseBacktestFilter {
  strategy: string;
  symbol: string;
  timeframe: string;
}

function normalise(text: string): string {
  return text.trim().toLowerCase();
}

function matchesText(needle: string, haystack: readonly string[]): boolean {
  if (needle === "") {
    return true;
  }
  return haystack.some((value) => normalise(value).includes(needle));
}

/** Matching runs, newest first. The input array is not modified. */
export function filterBaseBacktests(
  items: readonly BacktestMetadataItem[],
  filter: BaseBacktestFilter,
): BacktestMetadataItem[] {
  const strategy = normalise(filter.strategy);
  const symbol = normalise(filter.symbol);
  const timeframe = normalise(filter.timeframe);

  return items
    .filter(
      (item) =>
        matchesText(strategy, [item.strategy_name, item.strategy_slug ?? ""])
        && matchesText(symbol, item.symbols)
        && matchesText(timeframe, [item.timeframe]),
    )
    .sort((left, right) => right.created_at.localeCompare(left.created_at));
}

/** `YYYY-MM-DD → YYYY-MM-DD` from the run's ISO start and end timestamps. */
export function shortPeriod(start: string, end: string): string {
  const from = start.slice(0, 10);
  const to = end.slice(0, 10);
  if (!from && !to) {
    return "—";
  }
  return `${from || "?"} → ${to || "?"}`;
}
