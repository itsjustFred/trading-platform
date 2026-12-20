/**
 * Query parameters that prefill `/backtests/new` from another page, e.g. the
 * matrix grid's "Run" cell: `?strategy=<slug>&symbol=<sym>&timeframe=<tf>`.
 *
 * Unknown timeframes are dropped rather than passed to the form, which would
 * then show a value the timeframe select cannot represent.
 */
import type { StrategyMeta } from "../api/types.ts";
import { BACKTEST_TIMEFRAMES, parseSymbolList } from "./backtestForm.ts";

export interface NewBacktestLink {
  /** As written in the link; resolve with `resolveStrategyKey` before use. */
  strategy: string;
  /** Comma-separated symbols, in the form's own input format. */
  symbols: string;
  /** "" when absent or not a timeframe the form offers. */
  timeframe: string;
}

export function parseNewBacktestLink(params: URLSearchParams): NewBacktestLink {
  const timeframe = (params.get("timeframe") ?? "").trim();
  return {
    strategy: (params.get("strategy") ?? "").trim(),
    symbols: parseSymbolList(params.get("symbol") ?? "").join(", "),
    timeframe: (BACKTEST_TIMEFRAMES as readonly string[]).includes(timeframe)
      ? timeframe
      : "",
  };
}

/**
 * The form selects a strategy by `file || slug` but the links carry the slug
 * the matrix runner wrote. Maps a link value onto the form's key; a value that
 * matches no strategy is kept as written so the form shows it unselected.
 */
export function resolveStrategyKey(
  value: string,
  strategies: readonly StrategyMeta[],
): string {
  if (!value) return "";
  const match = strategies.find(
    (strategy) =>
      strategy.file === value || strategy.slug === value || strategy.name === value,
  );
  return match ? match.file || match.slug : value;
}
