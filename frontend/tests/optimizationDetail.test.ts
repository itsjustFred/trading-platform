import assert from "node:assert/strict";
import test from "node:test";

import type { OptimizationTrial, ThreeWayPayload } from "../src/api/types.ts";
import {
  buildComparisonRows,
  formatStatCell,
  optimizationPeriodLabel,
  singleDistinctX,
  numericParameterNames,
  overfittingState,
  parameterScatter,
  scoreScatter,
  shortSampleWarning,
} from "../src/lib/optimizationDetail.ts";

function trial(number: number, rawMetric: number | null | undefined, params: OptimizationTrial["params"]): OptimizationTrial {
  return {
    number,
    state: "COMPLETE",
    value: 0,
    params,
    effective_parameters: params,
    trade_count: 10,
    penalty_applied: false,
    raw_metric_value: rawMetric,
    train_stats: {},
  };
}

// Only the parts the comparison reads are populated; the rest of the payload is not used here.
function threeWay(overrides: {
  ranked: Array<{ rank: number; trial_number: number; validation_metric_value: number; params: OptimizationTrial["params"]; is_winner: boolean }>;
  tested: Array<{ number: number; validation_rank: number; test_rank: number; test_metric_value: number | null }>;
  passed?: boolean;
}): ThreeWayPayload {
  return {
    selection: {
      winner_trial_number: 0,
      score_source: "validation",
      target_metric: "sharpe_ratio",
      study_direction: "maximize",
      top_fraction: 0.1,
      top_set_size: overrides.ranked.length,
      n_selectable_trials: 0,
      n_unselectable_trials: 0,
      tie_break: "trial_number",
      ranked_top_set: overrides.ranked.map((entry) => ({ ...entry, validation_score: entry.validation_metric_value })),
    },
    test_distribution: {
      count: overrides.tested.length,
      share_profitable: 0,
      median_target_metric: 0,
      target_metric: "sharpe_ratio",
      spearman_validation_to_test: null,
      ranked_by_test: overrides.tested,
      note: "",
    },
    overfitting: {
      passed: overrides.passed ?? true,
      checks: {
        degradation: { value: null, threshold: 0.5, passed: true, computable: false },
        deflated_sharpe: { value: null, threshold: 0.9, passed: true, computable: false },
      },
      thresholds: {},
      reasons: [],
    },
  } as unknown as ThreeWayPayload;
}

test("comparison joins in-sample, validation and test by trial number, best validation rank first", () => {
  const rows = buildComparisonRows({
    top_trials: [trial(4, 1.9, { fast: 10 }), trial(7, 1.1, { fast: 20 })],
    three_way: threeWay({
      ranked: [
        { rank: 1, trial_number: 7, validation_metric_value: 0.8, params: { fast: 20 }, is_winner: true },
        { rank: 2, trial_number: 9, validation_metric_value: 0.5, params: { fast: 30 }, is_winner: false },
      ],
      tested: [
        { number: 9, validation_rank: 2, test_rank: 1, test_metric_value: 1.4 },
        { number: 7, validation_rank: 1, test_rank: 2, test_metric_value: 0.2 },
      ],
    }),
  });

  assert.deepEqual(
    rows.map((row) => [row.trial, row.inSample, row.validation, row.test, row.isWinner]),
    [
      [7, 1.1, 0.8, 0.2, true],
      [9, null, 0.5, 1.4, false],
      [4, 1.9, null, null, false],
    ],
  );
  assert.deepEqual(rows[1].params, { fast: 30 }, "params come from the validation set when top_trials lacks the trial");
});

test("without a three-way split rows are ordered by in-sample value, unknown last", () => {
  const rows = buildComparisonRows({
    top_trials: [trial(1, null, { fast: 1 }), trial(2, 0.4, { fast: 2 }), trial(3, 2.2, { fast: 3 })],
  });
  assert.deepEqual(rows.map((row) => row.trial), [3, 2, 1]);
  assert.equal(rows[2].inSample, null, "an unmeasured in-sample value stays null, not 0");
  assert.equal(rows.every((row) => row.validation === null && row.test === null), true);
});

test("the study objective never leaks in: only raw_metric_value is the in-sample score", () => {
  const withObjective = { ...trial(5, undefined, { fast: 5 }), value: 9.9 };
  const [row] = buildComparisonRows({ top_trials: [withObjective] });
  assert.equal(row.inSample, null);
});

test("non-finite and absent test values are null", () => {
  const rows = buildComparisonRows({
    top_trials: [trial(1, 1, {})],
    three_way: threeWay({
      ranked: [{ rank: 1, trial_number: 1, validation_metric_value: Number.NaN, params: {}, is_winner: true }],
      tested: [{ number: 1, validation_rank: 1, test_rank: 1, test_metric_value: null }],
    }),
  });
  assert.equal(rows[0].validation, null);
  assert.equal(rows[0].test, null);
});

test("numeric parameter names exclude categorical and boolean parameters", () => {
  const rows = buildComparisonRows({
    top_trials: [trial(1, 1, { fast: 10, mode: "ema", flag: true, window: 2.5 }), trial(2, 0.5, { fast: 12, mode: "sma", flag: false, window: 3 })],
  });
  assert.deepEqual(numericParameterNames(rows), ["fast", "window"]);
});

test("parameter scatter keeps only rows with a finite value on both axes", () => {
  const rows = buildComparisonRows({
    top_trials: [trial(1, 1, { fast: 10 }), trial(2, null, { fast: 12 }), trial(3, 2, { fast: "ema" })],
  });
  assert.deepEqual(parameterScatter(rows, "fast", "inSample"), [{ trial: 1, x: 10, y: 1, isWinner: false }]);
  assert.deepEqual(parameterScatter(rows, "missing", "inSample"), []);
});

test("score scatter pairs in-sample with validation or test", () => {
  const rows = buildComparisonRows({
    top_trials: [trial(1, 1, {}), trial(2, 2, {})],
    three_way: threeWay({
      ranked: [
        { rank: 1, trial_number: 1, validation_metric_value: 0.5, params: {}, is_winner: true },
        { rank: 2, trial_number: 2, validation_metric_value: 0.9, params: {}, is_winner: false },
      ],
      tested: [{ number: 2, validation_rank: 2, test_rank: 1, test_metric_value: 1.1 }],
    }),
  });
  assert.deepEqual(scoreScatter(rows, "validation").map((point) => [point.trial, point.x, point.y]), [
    [1, 1, 0.5],
    [2, 2, 0.9],
  ]);
  assert.deepEqual(scoreScatter(rows, "test").map((point) => [point.trial, point.y]), [[2, 1.1]]);
});

test("overfitting state is passed, flagged, or not computed without a three-way split", () => {
  assert.equal(overfittingState(undefined), "not-computed");
  assert.equal(overfittingState(threeWay({ ranked: [], tested: [], passed: true })), "passed");
  assert.equal(overfittingState(threeWay({ ranked: [], tested: [], passed: false })), "flagged");
});

test("stat cells format each stat family and show unknowns as null", () => {
  assert.equal(formatStatCell("total_pnl", 1234.5), "$1,234.50");
  assert.equal(formatStatCell("total_trades", 41.7), "42");
  assert.equal(formatStatCell("sharpe_ratio", 1.23456), "1.235");
  assert.equal(formatStatCell("sharpe_ratio", null), null);
  assert.equal(formatStatCell("sharpe_ratio", "1.2"), null);
  assert.equal(formatStatCell("sharpe_ratio", Number.NaN), null);
});

test("negative total_pnl puts the sign before the dollar sign", () => {
  assert.equal(formatStatCell("total_pnl", -3664.52), "-$3,664.52");
  assert.equal(formatStatCell("total_pnl", 5857.3), "$5,857.30");
});

test("optimizationPeriodLabel spans the holdout and names the splits", () => {
  const base = {
    train_period: { start: "2018-01-01T00:00:00+00:00", end: "2022-10-18" },
    test_period: { start: "2022-10-19", end: "2024-05-25T14:24:00+00:00" },
  };
  assert.equal(
    optimizationPeriodLabel({ ...base, three_way: { segments: { test: { end: "2025-12-31T23:59:59+00:00" } } } }),
    "2018-01-01 → 2025-12-31 (train / validation / test)",
  );
  assert.equal(optimizationPeriodLabel(base), "2018-01-01 → 2024-05-25 (train / test)");
});

test("singleDistinctX finds an unvaried parameter", () => {
  assert.equal(singleDistinctX([{ x: 20 }, { x: 20 }, { x: 20 }]), 20);
  assert.equal(singleDistinctX([{ x: 20 }, { x: 25 }]), null);
  assert.equal(singleDistinctX([]), null);
});

test("only the stats the backend names carry the short-sample warning", () => {
  assert.equal(shortSampleWarning("cagr", ["cagr", "p_value"]), "too few days");
  assert.equal(shortSampleWarning("total_pnl", ["cagr", "p_value"]), null);
  assert.equal(shortSampleWarning("cagr", []), null);
  // Results from before the field existed.
  assert.equal(shortSampleWarning("cagr", undefined), null);
});
