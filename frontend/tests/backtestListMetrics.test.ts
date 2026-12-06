import assert from "node:assert/strict";
import test from "node:test";

import type { BacktestMetadataItem } from "../src/api/types.ts";

function item(overrides: Partial<BacktestMetadataItem> = {}): BacktestMetadataItem {
  return {
    id: "bt-1",
    strategy_name: "s",
    symbols: ["EURUSD"],
    timeframe: "H1",
    total_return: 0.1,
    sharpe_ratio: 1.2,
    psr: 0.9,
    p_value: 0.03,
    cagr: 0.08,
    max_drawdown: 0.2,
    trade_count: 10,
    win_rate: 0.55,
    start_date: "2020-01-01",
    end_date: "2021-01-01",
    created_at: "2021-02-01T00:00:00Z",
    ...overrides,
  };
}

test("measuredOrNull keeps real zeros and drops every non-measurement", async () => {
  const { measuredOrNull } = await import("../src/lib/backtestListMetrics.ts");

  assert.equal(measuredOrNull(0), 0);
  assert.equal(measuredOrNull(-1.5), -1.5);
  assert.equal(measuredOrNull(null), null);
  assert.equal(measuredOrNull(undefined), null);
  assert.equal(measuredOrNull(Number.NaN), null);
  assert.equal(measuredOrNull(Number.POSITIVE_INFINITY), null);
});

test("listMetricsFor maps unmeasured metrics to null instead of zero", async () => {
  const { listMetricsFor } = await import("../src/lib/backtestListMetrics.ts");

  const unmeasured = listMetricsFor(
    item({ sharpe_ratio: null, psr: null, p_value: null, cagr: null, win_rate: null }),
  );
  assert.equal(unmeasured.sharpe, null);
  assert.equal(unmeasured.psr, null);
  assert.equal(unmeasured.pValue, null);
  assert.equal(unmeasured.cagr, null);
  assert.equal(unmeasured.winRate, null);

  const measured = listMetricsFor(item({ total_return: 0.1234, max_drawdown: -0.2 }));
  assert.equal(measured.totalReturn, 12.34);
  assert.equal(measured.maxDrawdown, 20);
});

test("bounds are computed from measured values only, never a phantom zero", async () => {
  const { boundsFromValues } = await import("../src/lib/backtestListMetrics.ts");
  const fallback = { min: -2, max: 3 };

  assert.deepEqual(boundsFromValues([null, 1, 2], fallback), { min: 1, max: 2 });
  assert.deepEqual(boundsFromValues([null, -1, 2], fallback), { min: -1, max: 2 });
  assert.deepEqual(boundsFromValues([null, null], fallback), fallback);
  assert.deepEqual(boundsFromValues([], fallback), fallback);
});

test("an unmeasured value never satisfies a narrowed numeric range", async () => {
  const { inNumericRange } = await import("../src/lib/backtestListMetrics.ts");

  // Range that spans zero: a null must not be treated as the 0 it spans.
  assert.equal(inNumericRange(null, { min: -2, max: 3 }), false);
  assert.equal(inNumericRange(0, { min: -2, max: 3 }), true);
  assert.equal(inNumericRange(null, { min: 0, max: 1 }), false);
});

test("default sliders hide nothing: rows with null metrics stay visible", async () => {
  const { passesNumericFilters, listMetricsFor } =
    await import("../src/lib/backtestListMetrics.ts");

  const bounds = {
    totalReturn: { min: -1000, max: 1000 },
    sharpe: { min: -2, max: 3 },
    psr: { min: 0, max: 1 },
    pValue: { min: 0, max: 1 },
    cagr: { min: -1000, max: 1000 },
    maxDrawdown: { min: 0, max: 1000 },
    winRate: { min: 0, max: 100 },
  };
  // filters === bounds is the default state after load.
  const unmeasured = listMetricsFor(
    item({ sharpe_ratio: null, psr: null, p_value: null, cagr: null, win_rate: null }),
  );
  assert.equal(passesNumericFilters(unmeasured, bounds, bounds), true);
  assert.equal(passesNumericFilters(listMetricsFor(item()), bounds, bounds), true);
});

test("a narrowed range excludes null rows and never treats them as 0", async () => {
  const { passesNumericFilters, listMetricsFor } =
    await import("../src/lib/backtestListMetrics.ts");

  const bounds = {
    totalReturn: { min: -1000, max: 1000 },
    sharpe: { min: -2, max: 3 },
    psr: { min: 0, max: 1 },
    pValue: { min: 0, max: 1 },
    cagr: { min: -1000, max: 1000 },
    maxDrawdown: { min: 0, max: 1000 },
    winRate: { min: 0, max: 100 },
  };
  // Sharpe narrowed to a band that contains 0: a null sharpe must still fail.
  const narrowed = { ...bounds, sharpe: { min: -0.5, max: 0.5 } };
  const nullSharpe = listMetricsFor(item({ sharpe_ratio: null }));
  assert.equal(passesNumericFilters(nullSharpe, narrowed, bounds), false);
  // A measured zero inside the narrowed band still passes.
  assert.equal(
    passesNumericFilters(listMetricsFor(item({ sharpe_ratio: 0 })), narrowed, bounds),
    true,
  );
  // Narrowing sharpe does not hide null rows on OTHER metrics that stay at default.
  const nullCagrOnly = listMetricsFor(item({ sharpe_ratio: 0.2, cagr: null }));
  assert.equal(passesNumericFilters(nullCagrOnly, narrowed, bounds), true);
});

test("sorting keeps unmeasured values last in both directions", async () => {
  const { compareMeasuredLast } = await import("../src/lib/backtestListMetrics.ts");

  // asc (direction 1): smallest first, null after every number.
  assert.ok(compareMeasuredLast(null, 0, 1) > 0);
  assert.ok(compareMeasuredLast(0, null, 1) < 0);
  assert.ok(compareMeasuredLast(-5, null, 1) < 0);
  // desc (direction -1): largest first, null still after every number.
  assert.ok(compareMeasuredLast(null, 0, -1) > 0);
  assert.ok(compareMeasuredLast(0, null, -1) < 0);
  assert.ok(compareMeasuredLast(5, null, -1) < 0);
  // two nulls tie; two numbers order by direction.
  assert.equal(compareMeasuredLast(null, null, 1), 0);
  assert.ok(compareMeasuredLast(1, 2, 1) < 0);
  assert.ok(compareMeasuredLast(1, 2, -1) > 0);
});

test("sortableMetric treats an unmeasured win rate as unmeasured, not as -1", async () => {
  const { sortableMetric } = await import("../src/lib/backtestListMetrics.ts");

  assert.equal(sortableMetric(item({ win_rate: null }), "win_rate"), null);
  assert.equal(sortableMetric(item({ win_rate: 0 }), "win_rate"), 0);
  // Sorting is scale-invariant: the raw measured value orders correctly and
  // no fraction/points guess is applied (G22).
  assert.equal(sortableMetric(item({ win_rate: 0.55 }), "win_rate"), 0.55);
  assert.equal(sortableMetric(item({ win_rate: 55 }), "win_rate"), 55);
  assert.equal(sortableMetric(item({ p_value: null }), "p_value"), null);
  assert.equal(sortableMetric(item({ sharpe_ratio: null }), "sharpe_ratio"), null);
});

test("a row with unmeasured return and drawdown is never ranked as a measured 0", async () => {
  const { listMetricsFor, sortableMetric, compareMeasuredLast } = await import(
    "../src/lib/backtestListMetrics.ts"
  );

  const ruined = item({ id: "ruined", total_return: null, max_drawdown: null });
  const measuredLoss = item({ id: "loss", total_return: -0.05, max_drawdown: 0.3 });

  const metrics = listMetricsFor(ruined);
  assert.equal(metrics.totalReturn, null);
  assert.equal(metrics.maxDrawdown, null);

  // Sorting total return ascending: the ruined run must not come before a loss.
  const returnAsc = compareMeasuredLast(
    sortableMetric(ruined, "total_return"),
    sortableMetric(measuredLoss, "total_return"),
    1,
  );
  assert.ok(returnAsc > 0, "unmeasured return must sort after a measured loss");

  // Sorting max drawdown ascending (best first): the ruined run must not be best.
  const drawdownAsc = compareMeasuredLast(
    sortableMetric(ruined, "max_drawdown"),
    sortableMetric(measuredLoss, "max_drawdown"),
    1,
  );
  assert.ok(drawdownAsc > 0, "unmeasured drawdown must sort after a measured one");
});
