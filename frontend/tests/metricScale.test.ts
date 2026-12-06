import assert from "node:assert/strict";
import test from "node:test";

test("metric scale contract converts fractions and points explicitly", async () => {
  const { toPercentPoints, metricScale } = await import(
    "../src/api/metricScale.ts"
  );

  assert.equal(metricScale("backtest_stats", "win_rate"), "points");
  assert.equal(metricScale("backtest_stats", "psr"), "fraction");

  assert.equal(toPercentPoints(0.1234, "fraction"), 12.34);
  assert.equal(toPercentPoints(12.34, "points"), 12.34);
  assert.equal(toPercentPoints(null, "fraction"), null);
  assert.equal(toPercentPoints(Number.NaN, "points"), null);
});

test("the declared payload scales convert fractions and points explicitly", async () => {
  const { toPercentPointsForKey } = await import("../src/api/metricScale.ts");

  // backtest_list serves canonical stats: win_rate is a fraction there and
  // percent points in backtest_stats. Sorting/filtering only needs the
  // declared scale, never a magnitude guess.
  assert.equal(
    toPercentPointsForKey("backtest_list", "win_rate", 0.625),
    62.5,
  );
  assert.equal(
    toPercentPointsForKey("backtest_stats", "win_rate", 62.5),
    62.5,
  );
});

test("formatPercentPoints renders signed percent strings", async () => {
  const { formatPercentPoints } = await import("../src/api/metricScale.ts");

  assert.equal(formatPercentPoints(12.341), "+12.34%");
  assert.equal(formatPercentPoints(-3.5), "-3.50%");
  assert.equal(formatPercentPoints(null), "N/A");
});

test("total_return is a fraction and net_profit_pct stays in points", async () => {
  // The backend writes total_return as E_end / E_start - 1 (runner/stats.py) and
  // net_profit_pct as percent points. Rendering either with the other's scale is
  // the 100x bug: 0.03125 read as points is "+0.03%", read as a points value
  // with a second *100 is "+312.50%".
  const { metricScale, requireMetricScale, toPercentPointsForKey } = await import(
    "../src/api/metricScale.ts"
  );

  assert.equal(metricScale("backtest_stats", "total_return"), "fraction");
  assert.equal(metricScale("backtest_stats", "net_profit_pct"), "points");
  assert.equal(requireMetricScale("backtest_stats", "total_return"), "fraction");
  assert.equal(requireMetricScale("backtest_stats", "net_profit_pct"), "points");

  assert.equal(
    toPercentPointsForKey("backtest_stats", "total_return", 0.03125),
    3.125,
  );
  assert.equal(
    toPercentPointsForKey("backtest_stats", "total_return", -0.125),
    -12.5,
  );
  assert.equal(
    toPercentPointsForKey("backtest_stats", "net_profit_pct", 3.125),
    3.125,
  );
  assert.equal(toPercentPointsForKey("backtest_stats", "total_return", null), null);
  assert.equal(
    toPercentPointsForKey("backtest_stats", "total_return", Number.NaN),
    null,
  );
});

test("the unit belongs to the payload, not to the key", async () => {
  // The defect this table exists for: win_rate is percent points in the stats
  // payload and a fraction in the list payload, so one flat scale cannot serve
  // both and a page that binds the wrong one renders 100x off.
  const { requireMetricScale, toPercentPointsForKey } = await import(
    "../src/api/metricScale.ts"
  );

  assert.equal(requireMetricScale("backtest_stats", "win_rate"), "points");
  assert.equal(requireMetricScale("backtest_list", "win_rate"), "fraction");
  assert.equal(
    toPercentPointsForKey("backtest_stats", "win_rate", 62.5),
    62.5,
  );
  assert.equal(toPercentPointsForKey("backtest_list", "win_rate", 0.625), 62.5);

  // cagr and max_drawdown split the same way, and psr is points in exactly one
  // payload (the compare payload) and a fraction everywhere else.
  assert.equal(requireMetricScale("backtest_stats", "cagr"), "points");
  assert.equal(requireMetricScale("backtest_list", "cagr"), "fraction");
  assert.equal(requireMetricScale("backtest_compare", "max_drawdown"), "points");
  assert.equal(requireMetricScale("backtest_list", "max_drawdown"), "fraction");
  assert.equal(requireMetricScale("backtest_compare", "psr"), "points");
  assert.equal(requireMetricScale("portfolio_combined_stats", "psr"), "fraction");

  // An optimization panel reads the same three keys as fractions.
  assert.equal(
    requireMetricScale("optimization_panel_stats", "cagr"),
    "fraction",
  );
  assert.equal(
    requireMetricScale("optimization_panel_stats", "win_rate"),
    "fraction",
  );

  // The portfolio's own two payloads disagree about cagr and win_rate, which is
  // why PortfolioDetailPage must name the payload it reads.
  assert.equal(
    requireMetricScale("portfolio_combined_stats", "cagr"),
    "fraction",
  );
  assert.equal(requireMetricScale("portfolio_summary", "cagr"), "points");
  assert.equal(
    requireMetricScale("portfolio_combined_stats", "win_rate"),
    "fraction",
  );
  assert.equal(requireMetricScale("portfolio_summary", "win_rate"), "points");
});

test("matrix_grid cells match the artifact producer's units", async () => {
  // scripts/generate_matrix_grid_overview.py serves runner/backtest_grid.py
  // canonical stats unscaled: net_profit_pct is total_return * 100 (percent
  // points) while win_rate, cagr, max_drawdown_pct and psr stay canonical
  // fractions / 0-1 ratios. tests/test_backtest_grid.py pins the producer
  // half of this contract; a unit drift on either side renders the
  // strategy-selection grid 100x off with no error.
  const { requireMetricScale } = await import("../src/api/metricScale.ts");

  assert.equal(requireMetricScale("matrix_grid", "net_profit_pct"), "points");
  assert.equal(requireMetricScale("matrix_grid", "win_rate"), "fraction");
  assert.equal(requireMetricScale("matrix_grid", "cagr"), "fraction");
  assert.equal(requireMetricScale("matrix_grid", "max_drawdown_pct"), "fraction");
  assert.equal(requireMetricScale("matrix_grid", "psr"), "fraction");
});

test("every percent key the grid formatter binds is declared for matrix_grid", async () => {
  // MatrixGridPage.formatGridPercent routes these keys through the declared
  // matrix_grid scales; a key bound without a declared cell would render "—"
  // for a value the artifact does serve.
  const { metricScale } = await import("../src/api/metricScale.ts");

  for (const key of [
    "net_profit_pct",
    "max_drawdown_pct",
    "win_rate",
    "cagr",
  ] as const) {
    assert.notEqual(
      metricScale("matrix_grid", key),
      undefined,
      `${key} must have a declared matrix_grid scale`,
    );
  }
});

test("live_account_stats cells match the live_stats producer's units", async () => {
  // viewer/live_stats.py computes win_rate already in percent and drawdown as
  // ((peak - balance) / peak) * 100 - percent points, not fractions. A drift
  // to canonical fractions would render live figures 100x off.
  const { requireMetricScale } = await import("../src/api/metricScale.ts");

  assert.equal(requireMetricScale("live_account_stats", "win_rate"), "points");
  assert.equal(
    requireMetricScale("live_account_stats", "max_drawdown_pct"),
    "points",
  );
});

test("reading a key a payload does not emit is a hard error", async () => {
  // The two ways out are both wrong: `undefined` falls back to "points" in
  // StatCard, and a guessed unit renders 100x off. Throwing keeps the wiring
  // bug where it was introduced.
  const { requireMetricScale, metricScale, toPercentPointsForKey } = await import(
    "../src/api/metricScale.ts"
  );

  assert.equal(metricScale("backtest_stats", "max_drawdown"), undefined);
  assert.throws(
    () => requireMetricScale("backtest_stats", "max_drawdown"),
    /backtest_stats does not emit max_drawdown/,
  );
  assert.throws(
    () => toPercentPointsForKey("live_account_stats", "cagr", 0.1),
    /live_account_stats does not emit cagr/,
  );
});

test("every payload declares every key, and every cell is a decision", async () => {
  const {
    PERCENT_METRIC_KEYS,
    PERCENT_METRIC_SCALES_BY_PAYLOAD,
    METRIC_PAYLOADS,
  } = await import("../src/api/metricScale.ts");

  for (const payload of METRIC_PAYLOADS) {
    const table = PERCENT_METRIC_SCALES_BY_PAYLOAD[payload] as Record<
      string,
      string
    >;
    for (const key of PERCENT_METRIC_KEYS) {
      const cell = table[key];
      assert.ok(
        cell === "fraction" || cell === "points" || cell === "not-applicable",
        `${payload}.${key} must declare "fraction", "points" or ` +
          `"not-applicable", got ${String(cell)}`,
      );
    }
    // A key no payload emits cannot be held to a unit, so it must not be
    // declared.
    assert.equal(
      Object.hasOwn(table, "total_return_raw"),
      false,
      "total_return_raw is emitted by no payload; drop it or add the producer",
    );
  }
  assert.deepEqual(
    [...METRIC_PAYLOADS].sort(),
    [
      "backtest_compare",
      "backtest_list",
      "backtest_page",
      "backtest_stats",
      "live_account_stats",
      "matrix_grid",
      "optimization_panel_stats",
      "portfolio_combined_stats",
      "portfolio_contributions",
      "portfolio_summary",
    ],
    "a new payload must be added here so the contract test probes it",
  );
});
