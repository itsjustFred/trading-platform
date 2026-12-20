import assert from "node:assert/strict";
import test from "node:test";

import {
  backtestFilterOptions,
  buildCreatePortfolioPayload,
  componentCorrelationToPortfolio,
  componentLabel,
  componentMaxDrawdownPoints,
  componentReturnPoints,
  componentSharpe,
  contributionChartData,
  correlationMatrixCell,
  correlationMatrixKeys,
  correlationToPortfolioFromMatrix,
  equityCorrelation,
  equityDailyReturns,
  filterBacktests,
  mapPortfolioTradeRows,
  portfolioSummaryMetrics,
  summaryChips,
  toChartPoints,
  tradeChartLink,
} from "../src/lib/portfolioMath.ts";
import type {
  BacktestMetadataItem,
  PortfolioComponent,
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

test("daily returns are keyed by UTC date and collapse duplicate days", () => {
  const returns = equityDailyReturns([
    { time: "2026-01-01T00:00:00Z", equity: 100 },
    { time: "2026-01-01T12:00:00Z", equity: 110 },
    { time: "2026-01-02T00:00:00Z", equity: 121 },
    { time: "2026-01-03T00:00:00Z", equity: 121 },
  ]);
  assert.equal(returns.size, 2);
  approx(returns.get("2026-01-02") ?? null, 0.1);
  approx(returns.get("2026-01-03") ?? null, 0);
});

test("equity correlation is 1 for identical and -1 for opposite returns", () => {
  const up = [
    { time: "2026-01-01", equity: 100 },
    { time: "2026-01-02", equity: 110 },
    { time: "2026-01-03", equity: 99 },
    { time: "2026-01-04", equity: 108.9 },
  ];
  const down = [
    { time: "2026-01-01", equity: 100 },
    { time: "2026-01-02", equity: 90 },
    { time: "2026-01-03", equity: 99 },
    { time: "2026-01-04", equity: 89.1 },
  ];
  approx(equityCorrelation(up, up), 1);
  approx(equityCorrelation(up, down), -1);
});

test("equity correlation is null when a series is flat or misaligned", () => {
  const flat = [
    { time: "2026-01-01", equity: 100 },
    { time: "2026-01-02", equity: 100 },
    { time: "2026-01-03", equity: 100 },
  ];
  const up = [
    { time: "2026-01-01", equity: 100 },
    { time: "2026-01-02", equity: 110 },
    { time: "2026-01-03", equity: 121 },
  ];
  const shifted = [
    { time: "2026-02-01", equity: 100 },
    { time: "2026-02-02", equity: 110 },
    { time: "2026-02-03", equity: 121 },
  ];
  assert.equal(equityCorrelation(flat, up), null);
  assert.equal(equityCorrelation(up, shifted), null);
  assert.equal(equityCorrelation([], up), null);
});

test("component correlation uses component equity when the payload has it", () => {
  const equity = [
    { time: "2026-01-01", equity: 100 },
    { time: "2026-01-02", equity: 110 },
    { time: "2026-01-03", equity: 99 },
  ];
  const component = {
    component_id: "c1",
    strategy_name: "Trend",
    symbol: "EURUSD",
    timeframe: "1h",
    weight: 1,
    equity,
  } as Partial<PortfolioComponent> & { equity: typeof equity };
  approx(
    componentCorrelationToPortfolio({
      component,
      components: [component],
      combinedEquity: equity,
      correlationMatrix: {},
    }),
    1,
  );
});

test("component correlation falls back to the correlation matrix", () => {
  const matrix = {
    a: { a: 1, b: 0.5 },
    b: { a: 0.5, b: 1 },
  };
  const components = [
    { component_id: "a", weight: 1 },
    { component_id: "b", weight: 1 },
  ];
  approx(
    correlationToPortfolioFromMatrix(matrix, "a", new Map([["a", 1], ["b", 1]])),
    Math.sqrt(3) / 2,
  );
  approx(
    componentCorrelationToPortfolio({
      component: { component_id: "a" },
      components,
      combinedEquity: [],
      correlationMatrix: matrix,
    }),
    Math.sqrt(3) / 2,
  );
  // A direct portfolio cell wins over the derived value.
  approx(
    correlationToPortfolioFromMatrix(
      { a: { a: 1, portfolio: 0.7 } },
      "a",
      new Map(),
    ),
    0.7,
  );
  assert.equal(
    componentCorrelationToPortfolio({
      component: { component_id: "missing" },
      components,
      combinedEquity: [],
      correlationMatrix: matrix,
    }),
    null,
  );
  assert.equal(
    componentCorrelationToPortfolio({
      component: { component_id: "a" },
      components,
      combinedEquity: [],
      correlationMatrix: {},
    }),
    null,
  );
});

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
