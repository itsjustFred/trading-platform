import assert from "node:assert/strict";
import test from "node:test";

import type { MatrixGridRow } from "../src/api/types.ts";
import {
  applyMatrixGridQuery,
  buildMatrixGrid,
  DEFAULT_MATRIX_GRID_QUERY,
  EMPTY_MATRIX_FILTERS,
  filterMatrixRows,
  formatGridMetric,
  formatGridPercent,
  formatRanking,
  gridCellTone,
  gridMetricValue,
  parseMatrixGridQuery,
  rankingTone,
  runBacktestHref,
  skippedEntriesLabel,
  sortMatrixRows,
  topRowsBy,
} from "../src/lib/matrixGrid.ts";

// Shaped like one entry of `rows` from GET /api/grid/all (viewer/routers/backtests.py).
function row(overrides: Partial<MatrixGridRow> = {}): MatrixGridRow {
  return {
    strategy: "donchian_breakout",
    status: "ok",
    symbol: "EURUSD",
    timeframe: "1h",
    run_id: "run-1",
    backtest_id: "bt-1",
    backtest_url: "/backtests/bt-1",
    trades_url: "/api/backtest/bt-1/trades",
    trades: [],
    total_trades: 42,
    total_pnl: 1250,
    net_profit_pct: 12.5,
    sharpe: 1.2,
    cagr: 0.08,
    max_drawdown_pct: -0.07,
    win_rate: 0.55,
    psr: 0.97,
    ...overrides,
  };
}

test("grid lines are strategy x asset and columns follow the canonical timeframe order", () => {
  const model = buildMatrixGrid([
    row({ symbol: "GBPUSD", timeframe: "1d", run_id: "a" }),
    row({ symbol: "EURUSD", timeframe: "1d", run_id: "b" }),
    row({ symbol: "EURUSD", timeframe: "5m", run_id: "c" }),
    row({ strategy: "alpha", symbol: "EURUSD", timeframe: "1d", run_id: "d" }),
  ]);

  assert.deepEqual(model.timeframes, ["5m", "1d"]);
  assert.deepEqual(
    model.lines.map((line) => `${line.strategy}/${line.symbol}`),
    ["alpha/EURUSD", "donchian_breakout/EURUSD", "donchian_breakout/GBPUSD"],
  );
});

test("an empty combination is a null cell, not a row with zeros", () => {
  const model = buildMatrixGrid([
    row({ symbol: "EURUSD", timeframe: "5m", run_id: "a" }),
    row({ symbol: "EURUSD", timeframe: "1d", run_id: "b" }),
    row({ symbol: "GBPUSD", timeframe: "1d", run_id: "c" }),
  ]);
  const gbp = model.lines.find((line) => line.symbol === "GBPUSD");

  assert.ok(gbp);
  assert.equal(gbp.cells[0].timeframe, "5m");
  assert.equal(gbp.cells[0].row, null);
  assert.equal(gbp.cells[1].row?.run_id, "c");
});

test("a duplicate combination keeps the ok run over a failed one", () => {
  const model = buildMatrixGrid([
    row({ run_id: "failed-run", status: "failed", sharpe: null }),
    row({ run_id: "ok-run", status: "ok", sharpe: 0.8 }),
  ]);

  assert.equal(model.lines[0].cells[0].row?.run_id, "ok-run");
});

test("an unmeasured Sharpe stays unknown: no value, neutral tone, dash text", () => {
  for (const sharpe of [null, undefined, Number.NaN, Number.POSITIVE_INFINITY]) {
    const value = gridMetricValue(row({ sharpe }), "sharpe");
    assert.equal(value, null);
    assert.equal(gridCellTone(value, "sharpe"), "neutral");
    assert.equal(formatGridMetric(value, "sharpe"), "—");
  }
});

test("Sharpe tone follows the shared tiers: >1 good, >0 weak, otherwise negative", () => {
  assert.equal(gridCellTone(1.2, "sharpe"), "success");
  assert.equal(gridCellTone(0.4, "sharpe"), "warning");
  assert.equal(gridCellTone(-0.1, "sharpe"), "danger");
  assert.equal(gridCellTone(0, "sharpe"), "danger");
});

test("PSR tone uses the shared 0.95 and 0.5 tiers and formats to three decimals", () => {
  assert.equal(gridCellTone(0.97, "psr"), "success");
  assert.equal(gridCellTone(0.6, "psr"), "warning");
  assert.equal(gridCellTone(0.2, "psr"), "danger");
  assert.equal(formatGridMetric(0.97, "psr"), "0.970");
});

test("drawdown is read on its declared fraction scale", () => {
  assert.equal(gridCellTone(-0.03, "max_drawdown_pct"), "success");
  assert.equal(gridCellTone(-0.1, "max_drawdown_pct"), "warning");
  assert.equal(gridCellTone(-0.3, "max_drawdown_pct"), "danger");
  assert.equal(formatGridMetric(-0.07, "max_drawdown_pct"), "-7.00%");
});

test("percent formatting follows the matrix_grid scale for each key", () => {
  // cagr and win_rate are fractions in the matrix_grid payload; net_profit_pct is points.
  assert.equal(formatGridPercent(0.08, "cagr"), "+8.00%");
  // A win rate is a share, not a signed change.
  assert.equal(formatGridPercent(0.55, "win_rate", 1), "55.0%");
  assert.equal(formatGridPercent(12.5, "net_profit_pct"), "+12.50%");
  assert.equal(formatGridPercent(null, "cagr"), "—");
  assert.equal(formatGridPercent(Number.NaN, "net_profit_pct"), "—");
});

test("a value that is unknown in one metric does not leak into another", () => {
  const unmeasured = row({ net_profit_pct: null, psr: null, sharpe: 0.5 });
  assert.equal(formatGridMetric(gridMetricValue(unmeasured, "net_profit_pct"), "net_profit_pct"), "—");
  assert.equal(formatGridMetric(gridMetricValue(unmeasured, "psr"), "psr"), "—");
  assert.equal(formatGridMetric(gridMetricValue(unmeasured, "sharpe"), "sharpe"), "0.50");
});

test("the empty-cell run link carries the query keys NewBacktestPage reads", () => {
  const href = runBacktestHref({
    strategy: "channel_breakout",
    symbol: "EUR/USD",
    timeframe: "1h",
  });

  const url = new URL(href, "http://localhost");
  assert.equal(url.pathname, "/backtests/new");
  assert.equal(url.searchParams.get("strategy"), "channel_breakout");
  assert.equal(url.searchParams.get("symbol"), "EUR/USD");
  assert.equal(url.searchParams.get("timeframe"), "1h");
});

test("sorting puts unmeasured values last in both directions", () => {
  const rows = [
    row({ run_id: "low", sharpe: 0.2 }),
    row({ run_id: "unknown", sharpe: null }),
    row({ run_id: "high", sharpe: 1.5 }),
  ];

  const desc = sortMatrixRows(rows, "sharpe", "desc").map((item) => item.run_id);
  const asc = sortMatrixRows(rows, "sharpe", "asc").map((item) => item.run_id);

  assert.deepEqual(desc, ["high", "low", "unknown"]);
  assert.deepEqual(asc, ["low", "high", "unknown"]);
});

test("timeframe sorts by the canonical order, not alphabetically", () => {
  const rows = [row({ timeframe: "1d", run_id: "d" }), row({ timeframe: "5m", run_id: "m" })];
  assert.deepEqual(
    sortMatrixRows(rows, "timeframe", "asc").map((item) => item.timeframe),
    ["5m", "1d"],
  );
});

test("top rankings leave out unmeasured rows instead of ranking them as zero", () => {
  const rows = [
    row({ run_id: "a", sharpe: 0.9 }),
    row({ run_id: "b", sharpe: null }),
    row({ run_id: "c", sharpe: 1.8 }),
  ];
  assert.deepEqual(
    topRowsBy(rows, "sharpe").map((item) => item.run_id),
    ["c", "a"],
  );
  assert.equal(rankingTone("sharpe", null), "neutral");
  assert.equal(formatRanking("cagr", null), "—");
});

test("filters combine strategy, status and a free-text match", () => {
  const rows = [
    row({ run_id: "run-eur", symbol: "EURUSD" }),
    row({ run_id: "run-gbp", symbol: "GBPUSD", status: "failed" }),
    row({ run_id: "run-other", strategy: "alpha", symbol: "EURUSD" }),
  ];

  assert.deepEqual(
    filterMatrixRows(rows, { ...EMPTY_MATRIX_FILTERS, strategy: "donchian_breakout" }).map((item) => item.run_id),
    ["run-eur", "run-gbp"],
  );
  assert.deepEqual(
    filterMatrixRows(rows, { ...EMPTY_MATRIX_FILTERS, status: "failed" }).map((item) => item.run_id),
    ["run-gbp"],
  );
  assert.deepEqual(
    filterMatrixRows(rows, { ...EMPTY_MATRIX_FILTERS, query: "  GBP " }).map((item) => item.run_id),
    ["run-gbp"],
  );
});

test("grid state round-trips through the URL and drops defaults", () => {
  const query = {
    ...DEFAULT_MATRIX_GRID_QUERY,
    view: "table" as const,
    metric: "psr" as const,
    sortKey: "net_profit_pct" as const,
    sortDir: "asc" as const,
    page: 3,
    filters: { ...EMPTY_MATRIX_FILTERS, strategy: "alpha", query: "eur" },
  };

  const written = applyMatrixGridQuery(new URLSearchParams("keep=1"), query);
  assert.equal(written.get("keep"), "1");
  assert.deepEqual(parseMatrixGridQuery(written), query);

  const defaults = applyMatrixGridQuery(new URLSearchParams(), DEFAULT_MATRIX_GRID_QUERY);
  assert.equal(defaults.toString(), "");
});

test("malformed URL state falls back to the defaults", () => {
  const parsed = parseMatrixGridQuery(
    new URLSearchParams("view=pie&metric=bogus&sort=nope&dir=up&page=-4"),
  );
  assert.equal(parsed.view, "grid");
  assert.equal(parsed.metric, "sharpe");
  assert.equal(parsed.sortKey, "sharpe");
  assert.equal(parsed.sortDir, "desc");
  assert.equal(parsed.page, 1);
});

test("a degenerate percent switches to exponent notation instead of a digit run", () => {
  assert.equal(formatGridPercent(3.1e21, "cagr"), "+3.10e+23%");
  assert.equal(formatGridPercent(-15000, "cagr"), "-1.50e+6%");
  assert.equal(formatGridPercent(9999.99, "cagr"), "+999999.00%");
});

test("skipped entries are named only when the run really refused some", () => {
  assert.equal(skippedEntriesLabel(row({ rejected_signals: 1204 })), "1,204 skipped");
  assert.equal(skippedEntriesLabel(row({ rejected_signals: 0 })), null);
  assert.equal(skippedEntriesLabel(row({ rejected_signals: null })), null);
  assert.equal(skippedEntriesLabel(row()), null);
});
