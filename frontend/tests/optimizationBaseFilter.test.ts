import assert from "node:assert/strict";
import test from "node:test";

import type { BacktestMetadataItem } from "../src/api/types.ts";
import { filterBaseBacktests, shortPeriod } from "../src/lib/optimizationBaseFilter.ts";

function run(overrides: Partial<BacktestMetadataItem>): BacktestMetadataItem {
  return {
    id: "bt-1",
    strategy_name: "EMA Cross",
    strategy_slug: "ema_cross",
    symbols: ["EURUSD"],
    timeframe: "1h",
    total_return: null,
    sharpe_ratio: null,
    psr: null,
    p_value: null,
    cagr: null,
    max_drawdown: null,
    trade_count: 0,
    win_rate: null,
    start_date: "2024-01-01T00:00:00",
    end_date: "2024-06-30T00:00:00",
    created_at: "2024-07-01T00:00:00",
    ...overrides,
  };
}

const RUNS = [
  run({ id: "old", created_at: "2024-01-01T00:00:00" }),
  run({ id: "btc", strategy_name: "Donchian", strategy_slug: "donchian", symbols: ["BTCUSDT", "ETHUSDT"], timeframe: "4h", created_at: "2024-09-01T00:00:00" }),
  run({ id: "newest", strategy_name: "EMA Cross", strategy_slug: "ema_cross", symbols: ["EURUSD"], timeframe: "1d", created_at: "2024-12-01T00:00:00" }),
];

test("an empty filter keeps every run, newest first", () => {
  const ids = filterBaseBacktests(RUNS, { strategy: "", symbol: "", timeframe: "" }).map((item) => item.id);
  assert.deepEqual(ids, ["newest", "btc", "old"]);
});

test("strategy matches name or slug, case-insensitively", () => {
  const byName = filterBaseBacktests(RUNS, { strategy: "ema cross", symbol: "", timeframe: "" });
  assert.deepEqual(byName.map((item) => item.id), ["newest", "old"]);

  const bySlug = filterBaseBacktests(RUNS, { strategy: "DONCH", symbol: "", timeframe: "" });
  assert.deepEqual(bySlug.map((item) => item.id), ["btc"]);
});

test("symbol matches any symbol of a multi-symbol run", () => {
  const ids = filterBaseBacktests(RUNS, { strategy: "", symbol: "eth", timeframe: "" }).map((item) => item.id);
  assert.deepEqual(ids, ["btc"]);
});

test("timeframe is a substring match on the run timeframe", () => {
  const ids = filterBaseBacktests(RUNS, { strategy: "", symbol: "", timeframe: "1" }).map((item) => item.id);
  assert.deepEqual(ids, ["newest", "old"]);
});

test("filters combine and whitespace is ignored", () => {
  const ids = filterBaseBacktests(RUNS, { strategy: "  ema ", symbol: "EUR", timeframe: "1d" }).map(
    (item) => item.id,
  );
  assert.deepEqual(ids, ["newest"]);
});

test("filtering does not reorder or mutate the input", () => {
  const before = RUNS.map((item) => item.id);
  filterBaseBacktests(RUNS, { strategy: "", symbol: "", timeframe: "" });
  assert.deepEqual(RUNS.map((item) => item.id), before);
});

test("shortPeriod keeps the date part and marks a missing side", () => {
  assert.equal(shortPeriod("2024-01-01T00:00:00", "2024-06-30T23:59:00"), "2024-01-01 → 2024-06-30");
  assert.equal(shortPeriod("", ""), "—");
  assert.equal(shortPeriod("2024-01-01", ""), "2024-01-01 → ?");
});
