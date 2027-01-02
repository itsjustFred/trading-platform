import assert from "node:assert/strict";
import test from "node:test";

import type { OptimizationTargetMetric } from "../src/api/types.ts";
import {
  buildOptimizationRequest,
  buildParameterDrafts,
  buildParameterRanges,
  buildSplit,
  buildTuningFields,
  DEFAULT_SPLIT_FORM,
  defaultTuningForm,
  describeTuningBounds,
  draftForParameter,
  parseFiniteNumber,
  TARGET_METRIC_OPTIONS,
  TUNING_NUMBER_FIELDS,
  targetMetricDirectionHint,
  type OptimizationFormState,
  type ParameterDraft,
  type TuningForm,
} from "../src/lib/optimizationForm.ts";

// Every objective spelling runner/optimizer.py::TARGET_METRIC_ALIASES accepts.
const BACKEND_ACCEPTED_METRICS: readonly OptimizationTargetMetric[] = [
  "sharpe",
  "sharpe_ratio",
  "sortino",
  "sortino_ratio",
  "calmar",
  "calmar_ratio",
  "net_profit",
  "total_pnl",
  "cagr",
  "win_rate",
  "profit_factor",
  "psr",
  "p_value",
  "total_return",
];

type NumericDraft = Extract<ParameterDraft, { enabled: boolean }>;

function numericDraft(overrides: Partial<NumericDraft> = {}): NumericDraft {
  return {
    kind: "int",
    currentValue: 10,
    enabled: true,
    min: "5",
    max: "20",
    step: "",
    ...overrides,
  };
}

function formState(overrides: Partial<OptimizationFormState> = {}): OptimizationFormState {
  return {
    baseBacktestId: "bt-2026-01-01_abc",
    targetMetric: "sharpe",
    nTrials: "100",
    split: DEFAULT_SPLIT_FORM,
    parameters: { fast: numericDraft() },
    tuning: defaultTuningForm(),
    ...overrides,
  };
}

function tuningWith(numbers: Partial<TuningForm["numbers"]>, riskAdjust = true): TuningForm {
  const base = defaultTuningForm();
  return { risk_adjust_objective: riskAdjust, numbers: { ...base.numbers, ...numbers } };
}

test("parameter drafts: whole numbers start as int, fractions as float, strings as categorical", () => {
  assert.deepEqual(draftForParameter(14), {
    kind: "int",
    currentValue: 14,
    enabled: false,
    min: "",
    max: "",
    step: "",
  });
  assert.equal(draftForParameter(0.5).kind, "float");
  assert.deepEqual(draftForParameter("ema"), {
    kind: "categorical",
    currentValue: "ema",
    choices: [],
  });
  assert.deepEqual(draftForParameter(true), { kind: "bool", currentValue: true, mode: "vary" });
  assert.deepEqual(draftForParameter(null), { kind: "unsupported", currentValue: null });
});

test("buildParameterDrafts keeps every base parameter", () => {
  const drafts = buildParameterDrafts({ fast: 10, mode: "ema", flag: false, gap: null });
  assert.deepEqual(Object.keys(drafts).sort(), ["fast", "flag", "gap", "mode"]);
  assert.equal(drafts.mode.kind, "categorical");
});

test("a numeric parameter is only optimised when enabled", () => {
  const off = buildParameterRanges({ fast: numericDraft({ enabled: false }) });
  assert.deepEqual(off.ranges, {});
  assert.deepEqual(off.errors, { parameter_ranges: "Choose at least one parameter to optimize." });

  const on = buildParameterRanges({ fast: numericDraft() });
  assert.deepEqual(on.errors, {});
  assert.deepEqual(on.ranges, { fast: { type: "int", min: 5, max: 20 } });
});

test("int ranges send an optional whole-number step and reject fractions", () => {
  const stepped = buildParameterRanges({ fast: numericDraft({ step: "5" }) });
  assert.deepEqual(stepped.ranges.fast, { type: "int", min: 5, max: 20, step: 5 });

  const fractionalMin = buildParameterRanges({ fast: numericDraft({ min: "5.5" }) });
  assert.equal(fractionalMin.errors["parameter.fast"], "Min and max must be whole numbers for an int parameter.");
  assert.equal(fractionalMin.ranges.fast, undefined);

  const fractionalStep = buildParameterRanges({ fast: numericDraft({ step: "0.5" }) });
  assert.equal(fractionalStep.errors["parameter.fast"], "Step must be a whole number for an int parameter.");
});

test("float ranges keep decimal bounds and step; step must be positive", () => {
  const float = numericDraft({ kind: "float", currentValue: 0.5, min: "0.1", max: "0.9", step: "0.1" });
  assert.deepEqual(buildParameterRanges({ p: float }).ranges, {
    p: { type: "float", min: 0.1, max: 0.9, step: 0.1 },
  });

  const zeroStep = buildParameterRanges({ p: { ...float, step: "0" } });
  assert.equal(zeroStep.errors["parameter.p"], "Step must be greater than 0.");

  const notANumber = buildParameterRanges({ p: { ...float, step: "abc" } });
  assert.equal(notANumber.errors["parameter.p"], "Step must be a number.");
});

test("min must be strictly below max and both must be numbers", () => {
  const inverted = buildParameterRanges({ p: numericDraft({ min: "20", max: "5" }) });
  assert.match(inverted.errors["parameter.p"] ?? "", /Min must be below max/);

  const equal = buildParameterRanges({ p: numericDraft({ min: "7", max: "7" }) });
  assert.match(equal.errors["parameter.p"] ?? "", /Min must be below max/);

  const blank = buildParameterRanges({ p: numericDraft({ max: "  " }) });
  assert.equal(blank.errors["parameter.p"], "Enter a maximum value.");

  const hex = buildParameterRanges({ p: numericDraft({ min: "0x10" }) });
  assert.equal(hex.errors["parameter.p"], "Enter a minimum value.");
});

test("bool parameters are categorical: vary sweeps both values, pinned sends one choice", () => {
  const vary = buildParameterRanges({ flag: { kind: "bool", currentValue: true, mode: "vary" } });
  assert.deepEqual(vary.ranges.flag, { type: "categorical", choices: [true, false] });

  const alwaysTrue = buildParameterRanges({ flag: { kind: "bool", currentValue: false, mode: "true" } });
  assert.deepEqual(alwaysTrue.ranges.flag, { type: "categorical", choices: [true] });

  const alwaysFalse = buildParameterRanges({ flag: { kind: "bool", currentValue: true, mode: "false" } });
  assert.deepEqual(alwaysFalse.ranges.flag, { type: "categorical", choices: [false] });
});

test("categorical parameters use trimmed, de-duplicated choices; none selected means not optimised", () => {
  const picked = buildParameterRanges({
    mode: { kind: "categorical", currentValue: "ema", choices: [" ema ", "sma", "ema", ""] },
  });
  assert.deepEqual(picked.ranges.mode, { type: "categorical", choices: ["ema", "sma"] });

  const none = buildParameterRanges({
    mode: { kind: "categorical", currentValue: "ema", choices: [] },
    fast: numericDraft({ enabled: false }),
  });
  assert.deepEqual(none.ranges, {});
  assert.deepEqual(Object.keys(none.errors), ["parameter_ranges"]);
});

test("unsupported parameters are never optimised and never block the run", () => {
  const result = buildParameterRanges({
    gap: { kind: "unsupported", currentValue: null },
    fast: numericDraft(),
  });
  assert.deepEqual(Object.keys(result.ranges), ["fast"]);
  assert.deepEqual(result.errors, {});
});

test("split defaults to 60/20/20 and is sent as fractions", () => {
  const result = buildSplit(DEFAULT_SPLIT_FORM);
  assert.deepEqual(result, {
    split: { train_split_pct: 0.6, validation_split_pct: 0.2, test_split_pct: 0.2 },
    errors: {},
  });
});

test("split must sum to 100 and train must stay within 10..95", () => {
  const off = buildSplit({ train: "60", validation: "20", test: "10" });
  assert.equal(off.split, undefined);
  assert.equal(off.errors["split.total"], "Train + validation + test must equal 100% (now 90%).");

  const tooSmall = buildSplit({ train: "5", validation: "45", test: "50" });
  assert.equal(tooSmall.errors["split.train"], "Train must be between 10% and 95%.");

  const tooBig = buildSplit({ train: "96", validation: "2", test: "2" });
  assert.equal(tooBig.errors["split.train"], "Train must be between 10% and 95%.");

  const noTest = buildSplit({ train: "80", validation: "20", test: "0" });
  assert.equal(noTest.errors["split.test"], "Test must be above 0%.");
});

test("thirds split sums to 100 despite binary float noise", () => {
  const result = buildSplit({ train: "33.3", validation: "33.3", test: "33.4" });
  assert.deepEqual(result.errors, {});
  assert.ok(result.split);
});

test("parseFiniteNumber accepts plain decimals only", () => {
  assert.equal(parseFiniteNumber(" 12.5 "), 12.5);
  assert.equal(parseFiniteNumber("-3"), -3);
  assert.equal(parseFiniteNumber(".5"), 0.5);
  assert.equal(parseFiniteNumber("0x10"), null);
  assert.equal(parseFiniteNumber(""), null);
  assert.equal(parseFiniteNumber("1e400"), null);
  assert.equal(parseFiniteNumber("NaN"), null);
});

test("objective list offers each backend metric once and only p_value is minimised", () => {
  const values = TARGET_METRIC_OPTIONS.map((option) => option.value);
  assert.equal(new Set(values).size, values.length);
  assert.equal(TARGET_METRIC_OPTIONS.length, 10);
  for (const value of values) {
    assert.ok(BACKEND_ACCEPTED_METRICS.includes(value), `${value} is not accepted by the backend`);
  }
  const lower = TARGET_METRIC_OPTIONS.filter((option) => option.direction === "lower");
  assert.deepEqual(lower.map((option) => option.value), ["p_value"]);
  assert.equal(targetMetricDirectionHint("p_value"), "lower is better");
  assert.equal(targetMetricDirectionHint("sharpe"), "higher is better");
});

test("tuning defaults are not sent; only changed knobs are", () => {
  assert.deepEqual(buildTuningFields(defaultTuningForm()), { errors: {}, fields: {} });

  const changed = buildTuningFields(
    tuningWith({ embargo_days: "3", walk_forward_splits: "5", min_deflated_sharpe: "0.9" }, false),
  );
  assert.deepEqual(changed.errors, {});
  assert.deepEqual(changed.fields, {
    risk_adjust_objective: false,
    embargo_days: 3,
    walk_forward_splits: 5,
  });
});

test("a search runs one backtest at a time unless the operator asks for more", () => {
  assert.equal(defaultTuningForm().numbers.max_workers, "1");
  assert.deepEqual(buildTuningFields(tuningWith({ max_workers: "4" })).fields, { max_workers: 4 });
});

test("blank tuning fields fall back to the backend default instead of erroring", () => {
  const result = buildTuningFields(tuningWith({ drawdown_penalty_weight: "  " }));
  assert.deepEqual(result, { errors: {}, fields: {} });
});

test("tuning bounds mirror OptimizationConfig and reject out-of-range values inline", () => {
  const cases: Array<[Partial<TuningForm["numbers"]>, string]> = [
    [{ walk_forward_splits: "21" }, "walk_forward_splits"],
    [{ walk_forward_splits: "2.5" }, "walk_forward_splits"],
    [{ embargo_pct: "0.5" }, "embargo_pct"],
    [{ test_top_fraction: "0" }, "test_top_fraction"],
    [{ min_deflated_sharpe: "1.01" }, "min_deflated_sharpe"],
    [{ min_trades_for_full_credit: "0" }, "min_trades_for_full_credit"],
    [{ drawdown_penalty_weight: "-1" }, "drawdown_penalty_weight"],
    [{ min_oos_daily_observations: "abc" }, "min_oos_daily_observations"],
    [{ max_workers: "0" }, "max_workers"],
    [{ max_workers: "65" }, "max_workers"],
  ];
  for (const [numbers, key] of cases) {
    const result = buildTuningFields(tuningWith(numbers));
    assert.ok(result.errors[`tuning.${key}`], `expected an error for ${key}`);
    assert.equal(result.fields[key as keyof typeof result.fields], undefined);
  }
});

test("bounds text matches the spec for every tuning knob", () => {
  const byKey = Object.fromEntries(TUNING_NUMBER_FIELDS.map((spec) => [spec.key, spec]));
  assert.equal(describeTuningBounds(byKey.embargo_pct), "a number ≥ 0 and ≤ 0.4");
  assert.equal(describeTuningBounds(byKey.test_top_fraction), "a number > 0 and ≤ 1");
  assert.equal(describeTuningBounds(byKey.embargo_days), "a whole number ≥ 0");
  assert.equal(TUNING_NUMBER_FIELDS.length, 10);
});

test("a valid form builds the full request with only changed tuning knobs", () => {
  const result = buildOptimizationRequest(
    formState({
      parameters: {
        fast: numericDraft({ step: "5" }),
        mode: { kind: "categorical", currentValue: "ema", choices: ["ema", "sma"] },
        flag: { kind: "bool", currentValue: true, mode: "vary" },
      },
      targetMetric: "p_value",
      nTrials: "250",
      split: { train: "70", validation: "15", test: "15" },
      tuning: tuningWith({ min_trades_for_full_credit: "50" }),
    }),
  );
  assert.deepEqual(result, {
    ok: true,
    request: {
      base_backtest_id: "bt-2026-01-01_abc",
      target_metric: "p_value",
      n_trials: 250,
      train_split_pct: 0.7,
      validation_split_pct: 0.15,
      test_split_pct: 0.15,
      parameter_ranges: {
        fast: { type: "int", min: 5, max: 20, step: 5 },
        mode: { type: "categorical", choices: ["ema", "sma"] },
        flag: { type: "categorical", choices: [true, false] },
      },
      min_trades_for_full_credit: 50,
    },
  });
});

test("the request carries no optimization_mode or symbol_universes; the backend defaults apply", () => {
  const result = buildOptimizationRequest(formState());
  assert.equal(result.ok, true);
  if (result.ok) {
    assert.equal("optimization_mode" in result.request, false);
    assert.equal("symbol_universes" in result.request, false);
  }
});

test("invalid forms report every problem keyed by field, not just the first", () => {
  const result = buildOptimizationRequest(
    formState({
      baseBacktestId: "",
      nTrials: "0",
      split: { train: "60", validation: "20", test: "30" },
      parameters: { fast: numericDraft({ enabled: false }) },
      tuning: tuningWith({ walk_forward_splits: "99" }),
    }),
  );
  assert.equal(result.ok, false);
  if (!result.ok) {
    assert.deepEqual(Object.keys(result.errors).sort(), [
      "base_backtest_id",
      "n_trials",
      "parameter_ranges",
      "split.total",
      "tuning.walk_forward_splits",
    ]);
  }
});

test("base backtest ids must be a safe single path segment", () => {
  for (const bad of ["../etc", "a/b", "..", ".", "has space"]) {
    const result = buildOptimizationRequest(formState({ baseBacktestId: bad }));
    assert.equal(result.ok, false, bad);
  }
  const good = buildOptimizationRequest(formState({ baseBacktestId: "run_1.2-x" }));
  assert.equal(good.ok, true);
});

test("trials must be a whole number of at least 1", () => {
  for (const bad of ["0", "1.5", "abc", ""]) {
    const result = buildOptimizationRequest(formState({ nTrials: bad }));
    assert.equal(result.ok, false, bad);
  }
});

test("buildParameterRanges returns no errors when there are no drafts at all", () => {
  const result = buildParameterRanges({});
  assert.deepEqual(result.ranges, {});
  assert.deepEqual(result.errors, { parameter_ranges: "Choose at least one parameter to optimize." });
});

test("cost parameters are not offered for sweeping", () => {
  // Sweeping fees or slippage would just pick the cheapest cost model.
  const drafts = buildParameterDrafts({
    breakout: 20,
    fees: "zero",
    fee_rate: 0.0001,
    slippage_bps: 1,
  });
  assert.deepEqual(Object.keys(drafts), ["breakout"]);
});
