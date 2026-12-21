import assert from "node:assert/strict";
import test from "node:test";

import type { BacktestCompareSide, BacktestCompareStats } from "../src/api/types.ts";
import {
  COMPARE_METRICS,
  compareMetricRow,
  equityOverlayRows,
  formatCompareDelta,
  formatCompareValue,
  parseCompareIds,
  tradeDistributionRows,
  type CompareMetric,
} from "../src/lib/compareView.ts";

function metric(key: string): CompareMetric {
  const found = COMPARE_METRICS.find((item) => item.key === key);
  assert.ok(found, `${key} is a compare metric`);
  return found;
}

function side(stats: Partial<BacktestCompareStats>): BacktestCompareSide {
  return {
    id: "bt",
    name: "bt",
    strategy_name: "s",
    engine: "native",
    symbols: ["EURUSD"],
    timeframe: "1h",
    stats: {
      total_return: null,
      net_profit: null,
      sharpe_ratio: null,
      psr: null,
      p_value: null,
      cagr: null,
      max_drawdown: null,
      win_rate: null,
      trade_count: 0,
      ...stats,
    },
    equity_curve: [],
    trade_distribution: { winning_trades: 0, losing_trades: 0, total_trades: 0 },
  } as BacktestCompareSide;
}

test("an unmeasured compare value renders as a dash, never as zero", () => {
  for (const key of ["net_profit", "sharpe_ratio", "cagr", "max_drawdown", "p_value"]) {
    assert.equal(formatCompareValue(null, metric(key)), "—", key);
    assert.equal(formatCompareValue(Number.NaN, metric(key)), "—", key);
    assert.equal(formatCompareDelta(null, metric(key)), "—", key);
  }
});

test("percent metrics follow their declared payload scale", () => {
  // total_return is served as a fraction by backtest_compare; the unit is declared, not guessed.
  assert.equal(formatCompareValue(0.1234, metric("total_return")), "12.34%");
  // The scale is read from the declared table, so a fraction and points are not confused.
  const psr = metric("psr");
  assert.equal(psr.format, "percent");
  assert.equal(formatCompareValue(0.8, psr), psr.scale === "points" ? "0.80%" : "80.00%");
});

test("a delta is signed and a currency delta keeps its sign", () => {
  assert.equal(formatCompareDelta(-250, metric("net_profit")), "-$250.00");
  assert.equal(formatCompareDelta(12.5, metric("net_profit")), "+$12.50");
  assert.equal(formatCompareDelta(3, metric("trade_count")), "+3");
});

test("a measured pair gets a tone from which side is better", () => {
  const first = side({ sharpe_ratio: 1 });
  const second = side({ sharpe_ratio: 1.5 });
  assert.equal(compareMetricRow(first, second, metric("sharpe_ratio")).tone, "success");
  assert.equal(compareMetricRow(second, first, metric("sharpe_ratio")).tone, "danger");
});

test("a lower-is-better metric is judged the other way round", () => {
  const first = side({ max_drawdown: 0.1 });
  const second = side({ max_drawdown: 0.05 });
  assert.equal(compareMetricRow(first, second, metric("max_drawdown")).tone, "success");
});

test("an unavailable side has no delta and no tone", () => {
  const row = compareMetricRow(side({ cagr: null }), side({ cagr: 0.2 }), metric("cagr"));
  assert.equal(row.delta, null);
  assert.equal(row.tone, "neutral");
});

test("a flat delta is neutral", () => {
  const row = compareMetricRow(side({ sharpe_ratio: 2 }), side({ sharpe_ratio: 2 }), metric("sharpe_ratio"));
  assert.equal(row.tone, "neutral");
});

test("the equity overlay joins both curves on one sorted time axis", () => {
  const rows = equityOverlayRows(
    [
      { time: 1704067200, equity: 100 },
      { time: 1704153600, equity: 110 },
    ],
    [
      { time: 1704153600, equity: 90 },
      { time: 1703980800, equity: 95 },
    ],
  );

  assert.deepEqual(
    rows.map((row) => [row.label, row.first ?? null, row.second ?? null]),
    [
      ["2023-12-31", null, 95],
      ["2024-01-01", 100, null],
      ["2024-01-02", 110, 90],
    ],
  );
});

test("the trade distribution lists winners, losers and the total for both sides", () => {
  const rows = tradeDistributionRows(
    { winning_trades: 4, losing_trades: 6, total_trades: 10 },
    { winning_trades: 1, losing_trades: 2, total_trades: 3 },
  );
  assert.deepEqual(rows.map((row) => [row.name, row.first, row.second]), [
    ["Winning trades", 4, 1],
    ["Losing trades", 6, 2],
    ["Total trades", 10, 3],
  ]);
});

test("ids from the URL are trimmed and blanks dropped", () => {
  assert.deepEqual(parseCompareIds(" a , ,b,"), ["a", "b"]);
  assert.deepEqual(parseCompareIds(""), []);
});
