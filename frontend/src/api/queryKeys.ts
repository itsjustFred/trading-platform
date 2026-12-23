/**
 * Query keys shared across pages. Every query over `GET /api/backtests/all`
 * sits under `BACKTESTS_ALL_QUERY_KEY`, so one invalidation (after a run, a
 * delete or a rename) refreshes the Backtests list and every page that reads
 * the same metadata (Strategies, Optimizations, the base-backtest picker).
 */
export const BACKTESTS_ALL_QUERY_KEY = ["backtests-all"] as const;

/** The Backtests page list (rows normalised for the table). */
export const BACKTEST_LIST_QUERY_KEY = [...BACKTESTS_ALL_QUERY_KEY, "list"] as const;

/** The raw metadata the Strategies and Optimizations pages enrich from. */
export const BACKTEST_METADATA_QUERY_KEY = [...BACKTESTS_ALL_QUERY_KEY, "metadata"] as const;
