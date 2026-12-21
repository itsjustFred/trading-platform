import assert from "node:assert/strict";
import test from "node:test";

import type {
  BacktestMetadataItem,
  BacktestSummary,
  OptimizationSummary,
  StrategyMeta,
} from "../src/api/types.ts";
import {
  buildStrategyBacktestRows,
  buildStrategyMatrix,
  filterOptimizationsForStrategy,
  filterStrategies,
  sortStrategyBacktests,
  sortStrategies,
  strategyBacktestIds,
  strategyBestSharpe,
  strategyLabels,
} from "../src/lib/strategyList.ts";
import type { StrategyBacktestRow, StrategyFilters } from "../src/lib/strategyList.ts";

function strategy(overrides: Partial<StrategyMeta> = {}): StrategyMeta {
  return {
    slug: "trend",
    name: "Trend Following",
    version: "1.0.0",
    file: "trend/trend.py",
    created_at: "2024-01-01T00:00:00Z",
    source_url: "",
    notes: "",
    tags: { type: ["trend"], source: "github", asset_class: ["equities"], complexity: "low" },
    type: ["trend"],
    source: "github",
    asset_class: ["equities"],
    complexity: "low",
    engine: "native",
    parameters: {},
    backtest_count: 2,
    best_sharpe: null,
    ...overrides,
  };
}

function backtest(overrides: Partial<BacktestSummary> = {}): BacktestSummary {
  return {
    id: "bt-1",
    title: "Trend Following",
    notes: "",
    strategy_slug: "trend",
    engine: "native",
    symbols: ["EURUSD"],
    timeframes: ["1h"],
    backtest_start: "2020-01-01",
    backtest_end: "2021-01-01",
    trade_count: 10,
    total_pnl: 100,
    win_rate: 50,
    created_at: "2024-02-01T00:00:00Z",
    ...overrides,
  };
}

function metadata(overrides: Partial<BacktestMetadataItem> = {}): BacktestMetadataItem {
  return {
    id: "bt-1",
    strategy_name: "Trend Following",
    strategy_slug: "trend",
    symbols: ["EURUSD"],
    timeframe: "1h",
    total_return: 0.12,
    sharpe_ratio: 1.25,
    psr: 0.91,
    p_value: 0.02,
    cagr: 0.08,
    max_drawdown: 0.15,
    trade_count: 10,
    win_rate: 0.5,
    start_date: "2020-01-01",
    end_date: "2021-01-01",
    created_at: "2024-02-01T00:00:00Z",
    ...overrides,
  };
}

function filters(overrides: Partial<StrategyFilters> = {}): StrategyFilters {
  return {
    search: "",
    types: [],
    sources: [],
    assetClasses: [],
    complexities: [],
    hasBacktests: false,
    ...overrides,
  };
}

test("strategyLabels extracts type, source, asset class and complexity with distinct tones", () => {
  const labels = strategyLabels(strategy());
  assert.deepEqual(
    labels.map((label) => [label.kind, label.value]),
    [
      ["type", "trend"],
      ["source", "github"],
      ["asset_class", "equities"],
      ["complexity", "low"],
    ],
  );
  assert.equal(labels[0]?.tone, "info");
  assert.equal(labels[1]?.tone, "neutral");
  assert.equal(labels[2]?.tone, "success");
  assert.equal(labels[3]?.tone, "warning");
});

test("strategyLabels falls back to tags and omits missing labels", () => {
  const labels = strategyLabels(
    strategy({ type: [], source: "", asset_class: [], complexity: "", tags: { type: ["momentum"], source: "discord", asset_class: ["crypto"], complexity: "complex" } }),
  );
  assert.deepEqual(
    labels.map((label) => [label.kind, label.value]),
    [
      ["type", "momentum"],
      ["source", "discord"],
      ["asset_class", "crypto"],
      ["complexity", "complex"],
    ],
  );
  assert.deepEqual(strategyLabels(strategy({ type: [], source: "", asset_class: [], complexity: "", tags: {} })), []);
});

test("filterStrategies searches identity and labels, case-insensitively", () => {
  const rows = [
    strategy({ slug: "trend", name: "Trend Following", source: "github", engine: "native" }),
    strategy({ slug: "grid", name: "Grid Bot", source: "discord", engine: "mt5", asset_class: ["fx"], complexity: "high" }),
  ];
  assert.equal(filterStrategies(rows, filters({ search: "GRID" })).length, 1);
  assert.equal(filterStrategies(rows, filters({ search: "mt5" })).length, 1);
  assert.equal(filterStrategies(rows, filters({ search: "no-such-strategy" })).length, 0);
});

test("filterStrategies combines label kinds with AND and values within a kind with OR", () => {
  const rows = [
    strategy({ slug: "a", type: ["trend"], source: "github", asset_class: ["equities"], complexity: "low" }),
    strategy({ slug: "b", type: ["trend"], source: "discord", asset_class: ["fx"], complexity: "low" }),
    strategy({ slug: "c", type: ["grid"], source: "github", asset_class: ["fx"], complexity: "high" }),
  ];
  assert.deepEqual(
    filterStrategies(rows, filters({ types: ["trend"], sources: ["github"] })).map((row) => row.slug),
    ["a"],
  );
  assert.deepEqual(
    filterStrategies(rows, filters({ types: ["trend", "grid"], sources: ["github"] })).map((row) => row.slug),
    ["a", "c"],
  );
  assert.deepEqual(
    filterStrategies(rows, filters({ assetClasses: ["fx"], complexities: ["low"] })).map((row) => row.slug),
    ["b"],
  );
  assert.equal(filterStrategies(rows, filters({ hasBacktests: true })).length, 3);
  assert.equal(
    filterStrategies([strategy({ slug: "empty", backtest_count: 0 })], filters({ hasBacktests: true })).length,
    0,
  );
});

test("sortStrategies sorts name, created, backtests and Sharpe with unknowns last", () => {
  const rows = [
    strategy({ slug: "b", name: "Beta", created_at: "2024-01-01T00:00:00Z", backtest_count: 5, best_sharpe: 0.5 }),
    strategy({ slug: "a", name: "Alpha", created_at: "2023-01-01T00:00:00Z", backtest_count: 2, best_sharpe: null }),
    strategy({ slug: "c", name: "Gamma", created_at: "2025-01-01T00:00:00Z", backtest_count: 9, best_sharpe: 2 }),
  ];
  assert.deepEqual(
    sortStrategies(rows, "name", "asc").map((row) => row.slug),
    ["a", "b", "c"],
  );
  assert.deepEqual(
    sortStrategies(rows, "created", "desc").map((row) => row.slug),
    ["c", "b", "a"],
  );
  assert.deepEqual(
    sortStrategies(rows, "backtests", "asc").map((row) => row.slug),
    ["a", "b", "c"],
  );
  assert.deepEqual(
    sortStrategies(rows, "sharpe", "desc").map((row) => row.slug),
    ["c", "b", "a"],
  );
  assert.deepEqual(
    sortStrategies(rows, "sharpe", "asc").map((row) => row.slug),
    ["b", "c", "a"],
  );
});

test("strategyBestSharpe prefers a measured payload value and uses the index otherwise", () => {
  const index = new Map([["trend", 3]]);
  assert.equal(strategyBestSharpe(strategy({ best_sharpe: 1.5 }), index), 1.5);
  assert.equal(strategyBestSharpe(strategy({ best_sharpe: null }), index), 3);
  assert.equal(strategyBestSharpe(strategy({ best_sharpe: null })), null);
  assert.equal(strategyBestSharpe(strategy({ best_sharpe: Number.NaN }), index), 3);
});

test("buildStrategyBacktestRows joins metadata by id and keeps unknowns null", () => {
  const rows = buildStrategyBacktestRows(
    { slug: "trend", backtests: [backtest(), backtest({ id: "bt-2", symbols: ["GBPUSD"], timeframes: ["4h"] })] },
    [metadata()],
  );
  assert.equal(rows.length, 2);
  assert.equal(rows[0]?.sharpe, 1.25);
  assert.equal(rows[0]?.psr, 0.91);
  assert.equal(rows[0]?.pValue, 0.02);
  assert.equal(rows[0]?.totalReturn, 0.12);
  assert.equal(rows[0]?.maxDrawdown, 0.15);
  assert.equal(rows[1]?.sharpe, null);
  assert.equal(rows[1]?.psr, null);
  assert.equal(rows[1]?.pValue, null);
  assert.equal(rows[1]?.totalReturn, null);
  assert.equal(rows[1]?.maxDrawdown, null);
  assert.equal(rows[0]?.tradeCount, 10);
});

test("sortStrategyBacktests keeps unmeasured metrics last in both directions", () => {
  const rows: StrategyBacktestRow[] = [
    {
      id: "a",
      title: "A",
      notes: "",
      strategySlug: "trend",
      engine: "native",
      symbols: ["EURUSD"],
      timeframes: ["1h"],
      start: "2020-01-01",
      end: "2021-01-01",
      tradeCount: 3,
      createdAt: "2024-01-01T00:00:00Z",
      sharpe: 1,
      psr: null,
      pValue: 0.01,
      totalReturn: 0.1,
      maxDrawdown: 0.2,
    },
    {
      id: "b",
      title: "B",
      notes: "",
      strategySlug: "trend",
      engine: "native",
      symbols: ["EURUSD"],
      timeframes: ["1h"],
      start: "2020-01-01",
      end: "2021-01-01",
      tradeCount: 4,
      createdAt: "2024-01-02T00:00:00Z",
      sharpe: null,
      psr: null,
      pValue: null,
      totalReturn: null,
      maxDrawdown: null,
    },
  ];
  assert.deepEqual(
    sortStrategyBacktests(rows, "sharpe", "desc").map((row) => row.id),
    ["a", "b"],
  );
  assert.deepEqual(
    sortStrategyBacktests(rows, "sharpe", "asc").map((row) => row.id),
    ["a", "b"],
  );
  assert.deepEqual(
    sortStrategyBacktests(rows, "created", "asc").map((row) => row.id),
    ["a", "b"],
  );
});

test("buildStrategyMatrix keeps the best Sharpe per cell and marks missing cells", () => {
  const rows: StrategyBacktestRow[] = [
    {
      id: "bt-a",
      title: "A",
      notes: "",
      strategySlug: "trend",
      engine: "native",
      symbols: ["EURUSD"],
      timeframes: ["1h"],
      start: "2020-01-01",
      end: "2021-01-01",
      tradeCount: 3,
      createdAt: "2024-01-01T00:00:00Z",
      sharpe: 1,
      psr: null,
      pValue: null,
      totalReturn: null,
      maxDrawdown: null,
    },
    {
      id: "bt-b",
      title: "B",
      notes: "",
      strategySlug: "trend",
      engine: "native",
      symbols: ["EURUSD"],
      timeframes: ["1h"],
      start: "2020-01-01",
      end: "2021-01-01",
      tradeCount: 4,
      createdAt: "2024-01-02T00:00:00Z",
      sharpe: 2,
      psr: null,
      pValue: null,
      totalReturn: null,
      maxDrawdown: null,
    },
    {
      id: "bt-c",
      title: "C",
      notes: "",
      strategySlug: "trend",
      engine: "native",
      symbols: ["GBPUSD"],
      timeframes: ["4h"],
      start: "2020-01-01",
      end: "2021-01-01",
      tradeCount: 5,
      createdAt: "2024-01-03T00:00:00Z",
      sharpe: null,
      psr: null,
      pValue: null,
      totalReturn: null,
      maxDrawdown: null,
    },
  ];
  const matrix = buildStrategyMatrix(rows);
  assert.deepEqual(matrix.symbols, ["EURUSD", "GBPUSD"]);
  assert.deepEqual(matrix.timeframes, ["1h", "4h"]);
  assert.deepEqual(matrix.cells[0]?.[0], { sharpe: 2, backtestId: "bt-b", hasRun: true });
  assert.deepEqual(matrix.cells[0]?.[1], { sharpe: null, backtestId: null, hasRun: false });
  assert.deepEqual(matrix.cells[1]?.[0], { sharpe: null, backtestId: null, hasRun: false });
  assert.deepEqual(matrix.cells[1]?.[1], { sharpe: null, backtestId: "bt-c", hasRun: true });
});

test("filterOptimizationsForStrategy keeps only optimizations on the strategy's backtests", () => {
  const optimizations: OptimizationSummary[] = [
    { id: "opt-1", filename: "a.json", created_at: "2024-01-01T00:00:00Z", base_backtest_id: "bt-1", target_metric: "sharpe", n_trials: 10, train_split_pct: 70, best_value: 2, best_params: {}, effective_best_parameters: {}, train_period: { start: "2020-01-01", end: "2021-01-01" }, test_period: { start: "2021-01-01", end: "2022-01-01" }, train_stats: {}, test_stats: {} },
    { id: "opt-2", filename: "b.json", created_at: "2024-01-02T00:00:00Z", base_backtest_id: "other", target_metric: "sharpe", n_trials: 10, train_split_pct: 70, best_value: 1, best_params: {}, effective_best_parameters: {}, train_period: { start: "2020-01-01", end: "2021-01-01" }, test_period: { start: "2021-01-01", end: "2022-01-01" }, train_stats: {}, test_stats: {} },
  ];
  assert.deepEqual(
    filterOptimizationsForStrategy(optimizations, ["bt-1"]).map((optimization) => optimization.id),
    ["opt-1"],
  );
});
test("optimizations on the canonical metadata id are found from the legacy strategy-detail id", () => {
  const detail = {
    slug: "donchian",
    name: "Donchian",
    backtests: [
      {
        id: "donchian_20261220_221211",
        title: "Donchian",
        strategy_slug: "donchian",
        engine: "native",
        symbols: ["EURUSD"],
        timeframes: ["1d"],
        backtest_start: "2020-01-01",
        backtest_end: "2024-01-01",
        trade_count: 46,
        created_at: "2026-12-20T22:12:11Z",
      },
    ],
  } as unknown as Parameters<typeof buildStrategyBacktestRows>[0];
  const metadata = [
    { id: "native-donchian-20261220-221210", strategy_slug: "donchian", strategy_name: "Donchian", symbols: ["EURUSD"], timeframe: "1d", start_date: "2020-01-01", end_date: "2024-01-01", trade_count: 46 },
  ] as unknown as Parameters<typeof buildStrategyBacktestRows>[1];
  const rows = buildStrategyBacktestRows(detail, metadata);
  assert.equal(rows[0]?.metadataId, "native-donchian-20261220-221210");
  const optimizations = [
    { id: "opt-1", base_backtest_id: "native-donchian-20261220-221210" },
    { id: "opt-2", base_backtest_id: "other" },
  ] as unknown as OptimizationSummary[];
  assert.deepEqual(
    filterOptimizationsForStrategy(optimizations, strategyBacktestIds(rows)).map((o) => o.id),
    ["opt-1"],
  );
});
