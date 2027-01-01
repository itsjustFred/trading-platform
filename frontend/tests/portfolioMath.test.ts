import assert from "node:assert/strict";
import test from "node:test";

import {
  backtestFilterOptions,
  buildCreatePortfolioPayload,
  componentLabel,
  componentMaxDrawdownPoints,
  componentReturnPoints,
  componentSharpe,
  contributionChartData,
  correlationMatrixCell,
  correlationMatrixKeys,
  drawdownBasisNote,
  filterBacktests,
  mapPortfolioTradeRows,
  portfolioSummaryMetrics,
  summaryChips,
  summaryComponentCount,
  toChartPoints,
  tradeChartLink,
} from "../src/lib/portfolioMath.ts";
import type {
  BacktestMetadataItem,
  PortfolioContribution,
} from "../src/api/types.ts";

function approx(actual: number | null, expected: number, tolerance = 1e-6) {
  assert.ok(actual !== null, "expected a measured number");
  assert.ok(
    Math.abs(actual - expected) <= tolerance,
    `expected ${actual} to be within ${tolerance} of ${expected}`,
  );
}

const BACKTEST_A: BacktestMetadataItem = {
  id: "bt-a",
  strategy_name: "Trend",
  symbols: ["EURUSD"],
  timeframe: "1h",
  total_return: 0.2,
  sharpe_ratio: 1.5,
  psr: 0.9,
  p_value: 0.01,
  cagr: 0.1,
  max_drawdown: -0.05,
  trade_count: 40,
  win_rate: 0.55,
  start_date: "2024-01-01",
  end_date: "2025-01-01",
  created_at: "2025-01-02T00:00:00Z",
};

const BACKTEST_B: BacktestMetadataItem = {
  ...BACKTEST_A,
  id: "bt-b",
  strategy_name: "Breakout",
  symbols: ["GBPUSD", "USDJPY"],
  timeframe: "4h",
};

const BACKTEST_C: BacktestMetadataItem = {
  ...BACKTEST_A,
  id: "bt-c",
  strategy_name: "Trend",
  symbols: ["GBPUSD"],
  timeframe: "1d",
};

test("correlation matrix helpers keep unknown cells null and order component keys first", () => {
  const matrix = {
    b: { b: 1 },
    a: { a: 1, b: 0.25 },
    extra: { extra: 1 },
  };
  assert.deepEqual(
    correlationMatrixKeys(matrix, [
      { component_id: "a" },
      { component_id: "b" },
    ]),
    ["a", "b", "extra"],
  );
  approx(correlationMatrixCell(matrix, "a", "b"), 0.25);
  approx(correlationMatrixCell(matrix, "b", "a"), 0.25);
  assert.equal(correlationMatrixCell(matrix, "a", "missing"), null);
  assert.equal(correlationMatrixCell(null, "a", "b"), null);
});

test("component metrics keep absent values null", () => {
  assert.equal(componentReturnPoints({ return_contribution: 0.125 }), 12.5);
  assert.equal(componentReturnPoints({ return_contribution_pct: 7 }), 7);
  assert.equal(componentReturnPoints({}), null);
  assert.equal(componentSharpe({}, null), null);
  assert.equal(
    componentSharpe(
      { sharpe_ratio: 0.8 },
      { sharpe_ratio: 1.2 } as PortfolioContribution,
    ),
    1.2,
  );
  assert.equal(
    componentMaxDrawdownPoints({
      max_drawdown: -0.08,
    } as PortfolioContribution),
    8,
  );
  assert.equal(componentMaxDrawdownPoints(null), null);
});

test("portfolio list metrics use the portfolio_summary payload scales", () => {
  const metrics = portfolioSummaryMetrics({
    total_return: 0.1,
    cagr: 12.5,
    sharpe_ratio: 1.4,
    sharpe: 1.4,
    psr: 0.95,
    p_value: 0.02,
    max_drawdown_pct: 6.5,
    max_drawdown: 0.065,
    trade_count: 42,
  });
  assert.equal(metrics.totalReturn, 10);
  assert.equal(metrics.cagr, 12.5);
  assert.equal(metrics.sharpe, 1.4);
  assert.equal(metrics.psr, 95);
  assert.equal(metrics.pValue, 0.02);
  assert.equal(metrics.maxDrawdown, 6.5);
  assert.equal(metrics.trades, 42);

  const fallback = portfolioSummaryMetrics({
    total_return: null,
    cagr: null,
    sharpe: null,
    psr: null,
    p_value: null,
    max_drawdown_pct: null,
    max_drawdown: -0.05,
    trade_count: 0,
  });
  assert.equal(fallback.totalReturn, null);
  assert.equal(fallback.cagr, null);
  assert.equal(fallback.sharpe, null);
  assert.equal(fallback.psr, null);
  assert.equal(fallback.pValue, null);
  assert.equal(fallback.maxDrawdown, 5);
  assert.equal(fallback.trades, 0);
});

test("summary chips only read optional strategy/symbol fields when present", () => {
  assert.deepEqual(summaryChips({}), { strategies: [], symbols: [] });
  assert.deepEqual(
    summaryChips({
      strategies: [{ strategy_name: "Trend" }, "Breakout", "Trend"],
      symbols: ["eurusd", { symbol: "GBPUSD" }],
    } as never),
    { strategies: ["Trend", "Breakout"], symbols: ["eurusd", "GBPUSD"] },
  );
});

test("backtest filters and options cover strategy, symbol, timeframe and search", () => {
  const items = [BACKTEST_A, BACKTEST_B, BACKTEST_C];
  assert.deepEqual(
    filterBacktests(items, {}).map((item) => item.id),
    ["bt-a", "bt-b", "bt-c"],
  );
  assert.deepEqual(
    filterBacktests(items, { strategy: "Trend" }).map((item) => item.id),
    ["bt-a", "bt-c"],
  );
  assert.deepEqual(
    filterBacktests(items, { symbol: "gbpusd" }).map((item) => item.id),
    ["bt-b", "bt-c"],
  );
  assert.deepEqual(
    filterBacktests(items, { timeframe: "4h" }).map((item) => item.id),
    ["bt-b"],
  );
  assert.deepEqual(
    filterBacktests(items, { search: "bt-c" }).map((item) => item.id),
    ["bt-c"],
  );
  assert.deepEqual(backtestFilterOptions(items), {
    strategies: ["Breakout", "Trend"],
    symbols: ["EURUSD", "GBPUSD", "USDJPY"],
    timeframes: ["1d", "1h", "4h"],
  });
});

test("create payload maps selected backtests with default and explicit weights", () => {
  const result = buildCreatePortfolioPayload({
    name: "  Mix  ",
    accountCapital: "50000",
    selections: [
      { backtest: BACKTEST_A, weight: "1.0" },
      { backtest: BACKTEST_B, weight: "" },
      { backtest: BACKTEST_C, weight: 2.5 },
    ],
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.equal(result.payload.name, "Mix");
  assert.equal(result.payload.account_capital, 50000);
  assert.deepEqual(result.payload.components, [
    {
      backtest_id: "bt-a",
      strategy_name: "Trend",
      symbol: "EURUSD",
      timeframe: "1h",
      weight: 1,
      risk_config: {},
      settings: {},
    },
    {
      backtest_id: "bt-b",
      strategy_name: "Breakout",
      symbol: "GBPUSD",
      timeframe: "4h",
      weight: 1,
      risk_config: {},
      settings: {},
    },
    {
      backtest_id: "bt-c",
      strategy_name: "Trend",
      symbol: "GBPUSD",
      timeframe: "1d",
      weight: 2.5,
      risk_config: {},
      settings: {},
    },
  ]);
});

test("create payload reports inline validation errors", () => {
  const empty = buildCreatePortfolioPayload({
    name: " ",
    accountCapital: "0",
    selections: [],
  });
  assert.equal(empty.ok, false);
  if (empty.ok) return;
  assert.ok(empty.errors.name);
  assert.ok(empty.errors.accountCapital);
  assert.ok(empty.errors.components);

  const badWeight = buildCreatePortfolioPayload({
    name: "Mix",
    accountCapital: 100000,
    selections: [
      { backtest: BACKTEST_A, weight: "-1" },
      { backtest: BACKTEST_B, weight: "abc" },
    ],
  });
  assert.equal(badWeight.ok, false);
  if (badWeight.ok) return;
  assert.deepEqual(Object.keys(badWeight.errors.weights ?? {}).sort(), [
    "bt-a",
    "bt-b",
  ]);

  const duplicate = buildCreatePortfolioPayload({
    name: "Mix",
    accountCapital: 100000,
    selections: [
      { backtest: BACKTEST_A, weight: 1 },
      { backtest: BACKTEST_A, weight: 1 },
    ],
  });
  assert.equal(duplicate.ok, false);
  if (duplicate.ok) return;
  assert.match(duplicate.errors.components ?? "", /only be added once/);
});

test("contribution chart rows keep unmeasured values null", () => {
  const rows = contributionChartData([
    {
      group_value: "Trend (EURUSD 1h)",
      return_contribution: 0.12,
      drawdown_contribution: -0.03,
      pnl_total: 1200,
    },
    {
      group_value: "Empty",
      return_contribution: undefined,
      drawdown_contribution: undefined,
      pnl_total: undefined,
    },
  ]);
  assert.equal(rows[0].name, "Trend (EURUSD 1h)");
  assert.equal(rows[0].returnPct, 12);
  assert.equal(rows[0].drawdownPct, -3);
  assert.equal(rows[0].pnl, 1200);
  assert.equal(rows[1].returnPct, null);
  assert.equal(rows[1].drawdownPct, null);
  assert.equal(rows[1].pnl, null);
});

test("portfolio trades map to table rows and trade chart links", () => {
  const rows = mapPortfolioTradeRows([
    {
      id: "c1-1",
      time: "2026-01-02T03:04:05Z",
      strategy_name: "Trend",
      symbol: "eurusd",
      timeframe: "1h",
      direction: "long",
      pnl: 12.5,
      entry_price: 1.1,
      exit_price: 1.2,
    },
  ]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].id, "c1-1");
  assert.equal(rows[0].date, "2026-01-02");
  assert.equal(rows[0].time, "03:04:05");
  assert.equal(rows[0].strategy, "Trend (EURUSD, 1h)");
  assert.equal(rows[0].symbol, "EURUSD");
  assert.equal(rows[0].side, "long");
  assert.equal(rows[0].pnl, 12.5);
  assert.equal(rows[0].exitPrice, 1.2);
  assert.equal(rows[0].entryTime, "");
  assert.equal(rows[0].exitTime, "2026-01-02T03:04:05Z");
  assert.equal(
    tradeChartLink({ backtest_id: "bt-a", nr: 3 }),
    "/backtests/bt-a/trade/3",
  );
  assert.equal(tradeChartLink({ nr: 3 }), null);
  assert.equal(
    componentLabel({
      component_id: "c1",
      strategy_name: "Trend",
      symbol: "eurusd",
      timeframe: "1h",
    }),
    "Trend (EURUSD 1h)",
  );
});

test("chart points convert ISO times to unix seconds and drop invalid rows", () => {
  assert.deepEqual(
    toChartPoints([
      { time: "2026-01-01T00:00:00Z", equity: 100 },
      { time: "bad", equity: 101 },
      { time: "2026-01-02T00:00:00Z", equity: Number.NaN },
    ]),
    [{ time: Date.parse("2026-01-01T00:00:00Z") / 1000, equity: 100 }],
  );
});

test("the list reads the component count from strategy_count, the only field the list payload carries", () => {
  // The defect: the list payload sends `strategy_count` and no `strategies` or
  // `symbols`, so the column always showed "—" for every row.
  assert.equal(summaryComponentCount({ strategy_count: 3 }), 3);
  assert.equal(summaryComponentCount({ strategy_count: 0 }), 0);
});

test("a missing or non-finite component count is unknown, not zero", () => {
  assert.equal(summaryComponentCount({}), null);
  assert.equal(summaryComponentCount({ strategy_count: Number.NaN }), null);
  assert.equal(summaryComponentCount({ strategy_count: Number.POSITIVE_INFINITY }), null);
  assert.equal(summaryComponentCount({ strategy_count: -1 }), null);
});

test("portfolio trade rows carry entry and exit timestamps separately", () => {
  const [row] = mapPortfolioTradeRows([
    {
      id: "c1-1",
      time: "2018-05-01T00:00:00+00:00",
      entry_time_iso: "2018-03-25T00:00:00+00:00",
      exit_time_iso: "2018-05-01T00:00:00+00:00",
      symbol: "XAUUSD",
      direction: "LONG",
      pnl: -850.09,
      pnl_pct: -2.43,
      exit_reason: "signal",
      strategy: "s",
    },
  ]);
  assert.equal(row.entryTime, "2018-03-25T00:00:00+00:00");
  assert.equal(row.exitTime, "2018-05-01T00:00:00+00:00");
  assert.equal(row.pnlPct, -2.43);
  assert.equal(row.exitReason, "signal");
});

test("the drawdown note names what the figure was measured on", () => {
  const name = (id: string) => `<${id}>`;
  assert.equal(drawdownBasisNote(undefined, name), null);
  assert.equal(
    drawdownBasisNote({ basis: "bars", reasons: {} }, name)?.subtitle,
    "on bars, incl. open positions",
  );
  const daily = drawdownBasisNote(
    { basis: "daily", reasons: { c1: "no 1h price data for AAA" } },
    name,
  );
  assert.equal(daily?.subtitle, "daily closes only");
  assert.match(daily?.title ?? "", /\n<c1>: no 1h price data for AAA$/);
});
