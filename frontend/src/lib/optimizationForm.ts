/**
 * Pure mapping from the "New optimization" form to an `OptimizationRunRequest`.
 *
 * The backend (`runner/optimizer.py::OptimizationConfig`) validates the same
 * bounds again; this module refuses bad input inline so the run is never sent
 * with a value the operator did not see. Form state is kept as text where the
 * user types a number, so "30" and "" can be told apart.
 *
 * Parameter kinds:
 * - int / float: optimised only when `enabled`; otherwise the base run's value is used.
 * - bool: no bool type exists on the backend, so it is a categorical
 *   `[true, false]` (vary) or a one-choice categorical (pinned).
 * - categorical (strings): optimised over the selected choices; none selected = not optimised.
 * - unsupported (null and other values): never optimised.
 */
import { isCostParameterKey } from "./backtestForm.ts";
import type {
  OptimizationParameterRange,
  OptimizationRunRequest,
  OptimizationTargetMetric,
  StrategyParameterValue,
} from "../api/types.ts";

export interface TargetMetricOption {
  value: OptimizationTargetMetric;
  label: string;
  /** Which way the objective is improved. `p_value` is the only "lower" metric. */
  direction: "higher" | "lower";
}

/** One canonical spelling per objective the backend accepts. */
export const TARGET_METRIC_OPTIONS: readonly TargetMetricOption[] = [
  { value: "sharpe", label: "Sharpe ratio", direction: "higher" },
  { value: "sortino", label: "Sortino ratio", direction: "higher" },
  { value: "calmar", label: "Calmar ratio", direction: "higher" },
  { value: "net_profit", label: "Net profit", direction: "higher" },
  { value: "total_return", label: "Total return", direction: "higher" },
  { value: "cagr", label: "CAGR", direction: "higher" },
  { value: "win_rate", label: "Win rate", direction: "higher" },
  { value: "profit_factor", label: "Profit factor", direction: "higher" },
  { value: "psr", label: "Probabilistic Sharpe (PSR)", direction: "higher" },
  { value: "p_value", label: "p-value", direction: "lower" },
];

export function targetMetricDirectionHint(metric: OptimizationTargetMetric): string {
  const option = TARGET_METRIC_OPTIONS.find((item) => item.value === metric);
  if (option?.direction === "lower") {
    return "lower is better";
  }
  return "higher is better";
}

export type BoolChoiceMode = "true" | "false" | "vary";
export type NumericKind = "int" | "float";

export type NumericParameterDraft = {
  kind: NumericKind;
  currentValue: number;
  enabled: boolean;
  min: string;
  max: string;
  step: string;
};

export type ParameterDraft =
  | NumericParameterDraft
  | { kind: "bool"; currentValue: boolean; mode: BoolChoiceMode }
  | { kind: "categorical"; currentValue: string; choices: string[] }
  | { kind: "unsupported"; currentValue: StrategyParameterValue };

/** Starting draft for one base-run parameter. Whole-number values start as `int`. */
export function draftForParameter(value: StrategyParameterValue): ParameterDraft {
  if (typeof value === "number") {
    return {
      kind: Number.isInteger(value) ? "int" : "float",
      currentValue: value,
      enabled: false,
      min: "",
      max: "",
      step: "",
    };
  }
  if (typeof value === "boolean") {
    return { kind: "bool", currentValue: value, mode: "vary" };
  }
  if (typeof value === "string") {
    return { kind: "categorical", currentValue: value, choices: [] };
  }
  return { kind: "unsupported", currentValue: value };
}

/**
 * Sweepable parameters of the base run. Fee and slippage keys are left out:
 * sweeping them would only pick the cheapest cost model. They keep the base
 * run's value.
 */
export function buildParameterDrafts(
  parameters: Record<string, StrategyParameterValue>,
): Record<string, ParameterDraft> {
  return Object.fromEntries(
    Object.entries(parameters)
      .filter(([name]) => !isCostParameterKey(name))
      .map(([name, value]) => [name, draftForParameter(value)]),
  );
}

/** Plain decimal only: `Number()` alone would also read "0x10" or "" as a number. */
const DECIMAL = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;

export function parseFiniteNumber(text: string): number | null {
  const trimmed = text.trim();
  if (!DECIMAL.test(trimmed)) {
    return null;
  }
  const value = Number(trimmed);
  return Number.isFinite(value) ? value : null;
}

type RangeOutcome =
  | { kind: "skip" }
  | { kind: "error"; error: string }
  | { kind: "range"; range: OptimizationParameterRange };

function numericRange(draft: NumericParameterDraft): RangeOutcome {
  const min = parseFiniteNumber(draft.min);
  if (min === null) {
    return { kind: "error", error: "Enter a minimum value." };
  }
  const max = parseFiniteNumber(draft.max);
  if (max === null) {
    return { kind: "error", error: "Enter a maximum value." };
  }
  if (min >= max) {
    return { kind: "error", error: "Min must be below max. Turn off Optimize to keep the base value." };
  }
  if (draft.kind === "int" && (!Number.isInteger(min) || !Number.isInteger(max))) {
    return { kind: "error", error: "Min and max must be whole numbers for an int parameter." };
  }

  let step: number | undefined;
  if (draft.step.trim()) {
    const parsedStep = parseFiniteNumber(draft.step);
    if (parsedStep === null) {
      return { kind: "error", error: "Step must be a number." };
    }
    if (parsedStep <= 0) {
      return { kind: "error", error: "Step must be greater than 0." };
    }
    if (draft.kind === "int" && !Number.isInteger(parsedStep)) {
      return { kind: "error", error: "Step must be a whole number for an int parameter." };
    }
    step = parsedStep;
  }

  return {
    kind: "range",
    range: {
      type: draft.kind,
      min,
      max,
      ...(step === undefined ? {} : { step }),
    },
  };
}

function rangeForDraft(draft: ParameterDraft): RangeOutcome {
  switch (draft.kind) {
    case "unsupported":
      return { kind: "skip" };
    case "bool": {
      if (draft.mode === "vary") {
        return { kind: "range", range: { type: "categorical", choices: [true, false] } };
      }
      return {
        kind: "range",
        range: { type: "categorical", choices: [draft.mode === "true"] },
      };
    }
    case "categorical": {
      const choices = [...new Set(draft.choices.map((choice) => choice.trim()).filter(Boolean))];
      if (choices.length === 0) {
        return { kind: "skip" };
      }
      return { kind: "range", range: { type: "categorical", choices } };
    }
    case "int":
    case "float": {
      if (!draft.enabled) {
        return { kind: "skip" };
      }
      return numericRange(draft);
    }
  }
}

export interface ParameterRangesResult {
  ranges: Record<string, OptimizationParameterRange>;
  /** Keyed `parameter.<name>`, or `parameter_ranges` when nothing is optimised. */
  errors: Record<string, string>;
}

export function buildParameterRanges(
  drafts: Record<string, ParameterDraft>,
): ParameterRangesResult {
  const ranges: Record<string, OptimizationParameterRange> = {};
  const errors: Record<string, string> = {};

  for (const [name, draft] of Object.entries(drafts)) {
    const outcome = rangeForDraft(draft);
    if (outcome.kind === "range") {
      ranges[name] = outcome.range;
    } else if (outcome.kind === "error") {
      errors[`parameter.${name}`] = outcome.error;
    }
  }

  if (Object.keys(ranges).length === 0 && Object.keys(errors).length === 0) {
    errors.parameter_ranges = "Choose at least one parameter to optimize.";
  }
  return { ranges, errors };
}

/** Advanced numeric knobs, keyed like the backend fields. Text so blanks are visible. */
export type TuningKey =
  | "min_trades_for_full_credit"
  | "drawdown_penalty_weight"
  | "embargo_days"
  | "embargo_pct"
  | "walk_forward_splits"
  | "test_top_fraction"
  | "max_train_validation_degradation"
  | "min_deflated_sharpe"
  | "min_oos_daily_observations"
  | "max_workers";

export interface TuningNumberSpec {
  key: TuningKey;
  label: string;
  integer: boolean;
  min: number;
  max: number;
  minExclusive: boolean;
  /** `OptimizationConfig` default; sent only when the operator changes it. */
  fallback: number;
  help: string;
}

/**
 * Bounds and defaults mirror `runner/optimizer.py::OptimizationConfig`.
 * `min_oos_daily_observations` defaults to `runner/portfolio_optimizer.py::MIN_OOS_DAILY_OBSERVATIONS`.
 */
export const TUNING_NUMBER_FIELDS: readonly TuningNumberSpec[] = [
  {
    key: "min_trades_for_full_credit",
    label: "Min trades for full credit",
    integer: true,
    min: 1,
    max: Number.POSITIVE_INFINITY,
    minExclusive: false,
    fallback: 30,
    help: "Trade count below which a raw objective is haircut for sparsity.",
  },
  {
    key: "drawdown_penalty_weight",
    label: "Drawdown penalty weight",
    integer: false,
    min: 0,
    max: Number.POSITIVE_INFINITY,
    minExclusive: false,
    fallback: 1,
    help: "How hard drawdown reduces a raw objective. 0 turns the penalty off.",
  },
  {
    key: "embargo_days",
    label: "Embargo days",
    integer: true,
    min: 0,
    max: Number.POSITIVE_INFINITY,
    minExclusive: false,
    fallback: 1,
    help: "Days dropped between train and test so trades across the split cannot leak.",
  },
  {
    key: "embargo_pct",
    label: "Embargo %",
    integer: false,
    min: 0,
    max: 0.4,
    minExclusive: false,
    fallback: 0,
    help: "Extra fraction of the window dropped at the train/test boundary (0 to 0.4).",
  },
  {
    key: "walk_forward_splits",
    label: "Walk-forward folds",
    integer: true,
    min: 1,
    max: 20,
    minExclusive: false,
    fallback: 3,
    help: "Sequential folds reported as a robustness check (1 to 20).",
  },
  {
    key: "test_top_fraction",
    label: "Test top fraction",
    integer: false,
    min: 0,
    max: 1,
    minExclusive: true,
    fallback: 0.1,
    help: "Share of trials, ranked by validation, that are also scored on test (>0 to 1).",
  },
  {
    key: "max_train_validation_degradation",
    label: "Max train→validation degradation",
    integer: false,
    min: 0,
    max: Number.POSITIVE_INFINITY,
    minExclusive: false,
    fallback: 0.5,
    help: "Relative drop from train to validation that flags overfitting (0.5 = 50%).",
  },
  {
    key: "min_deflated_sharpe",
    label: "Min deflated Sharpe",
    integer: false,
    min: 0,
    max: 1,
    minExclusive: true,
    fallback: 0.9,
    help: "Probability the selected Sharpe is not selection luck (>0 to 1).",
  },
  {
    key: "min_oos_daily_observations",
    label: "Min OOS daily observations",
    integer: true,
    min: 1,
    max: Number.POSITIVE_INFINITY,
    minExclusive: false,
    fallback: 20,
    help: "Distinct OOS trading days needed before out-of-sample stats are trusted.",
  },
  {
    key: "max_workers",
    label: "Backtests at the same time",
    integer: true,
    min: 1,
    max: 64,
    minExclusive: false,
    fallback: 1,
    help:
      "1 is off. More is faster with the same result, but takes processor cores and memory from "
      + "everything else here. Never more than the machine has room for.",
  },
];

export interface TuningForm {
  risk_adjust_objective: boolean;
  numbers: Record<TuningKey, string>;
}

export function defaultTuningForm(): TuningForm {
  return {
    risk_adjust_objective: true,
    numbers: Object.fromEntries(
      TUNING_NUMBER_FIELDS.map((spec) => [spec.key, String(spec.fallback)]),
    ) as Record<TuningKey, string>,
  };
}

export function describeTuningBounds(spec: TuningNumberSpec): string {
  const kind = spec.integer ? "a whole number" : "a number";
  const lower = spec.minExclusive ? `> ${spec.min}` : `≥ ${spec.min}`;
  if (!Number.isFinite(spec.max)) {
    return `${kind} ${lower}`;
  }
  return `${kind} ${lower} and ≤ ${spec.max}`;
}

export interface TuningResult {
  /** Only the knobs that differ from the backend default. */
  fields: Pick<OptimizationRunRequest, TuningKey | "risk_adjust_objective">;
  errors: Record<string, string>;
}

export function buildTuningFields(form: TuningForm): TuningResult {
  const fields: TuningResult["fields"] = {};
  const errors: Record<string, string> = {};

  if (!form.risk_adjust_objective) {
    fields.risk_adjust_objective = false;
  }

  for (const spec of TUNING_NUMBER_FIELDS) {
    const text = form.numbers[spec.key];
    if (!text.trim()) {
      continue;
    }
    const value = parseFiniteNumber(text);
    const inBounds =
      value !== null
      && (spec.minExclusive ? value > spec.min : value >= spec.min)
      && value <= spec.max
      && (!spec.integer || Number.isInteger(value));
    if (value === null || !inBounds) {
      errors[`tuning.${spec.key}`] = `${spec.label} must be ${describeTuningBounds(spec)}.`;
      continue;
    }
    if (value !== spec.fallback) {
      fields[spec.key] = value;
    }
  }

  return { fields, errors };
}

export interface SplitForm {
  /** Percent of the window, as typed (e.g. "60"). */
  train: string;
  validation: string;
  test: string;
}

export const DEFAULT_SPLIT_FORM: SplitForm = { train: "60", validation: "20", test: "20" };

export interface SplitResult {
  train_split_pct: number;
  validation_split_pct: number;
  test_split_pct: number;
}

const SPLIT_SUM_TOLERANCE_PCT = 1e-6;

export function buildSplit(form: SplitForm): { split?: SplitResult; errors: Record<string, string> } {
  const errors: Record<string, string> = {};
  const train = parseFiniteNumber(form.train);
  const validation = parseFiniteNumber(form.validation);
  const test = parseFiniteNumber(form.test);

  if (train === null) {
    errors["split.train"] = "Enter the train percentage.";
  } else if (train < 10 || train > 95) {
    errors["split.train"] = "Train must be between 10% and 95%.";
  }
  if (validation === null) {
    errors["split.validation"] = "Enter the validation percentage.";
  } else if (validation <= 0) {
    errors["split.validation"] = "Validation must be above 0%.";
  }
  if (test === null) {
    errors["split.test"] = "Enter the test percentage.";
  } else if (test <= 0) {
    errors["split.test"] = "Test must be above 0%.";
  }

  if (train !== null && validation !== null && test !== null) {
    const total = train + validation + test;
    if (Math.abs(total - 100) > SPLIT_SUM_TOLERANCE_PCT) {
      errors["split.total"] = `Train + validation + test must equal 100% (now ${Number(total.toFixed(4))}%).`;
    }
  }

  if (Object.keys(errors).length > 0 || train === null || validation === null || test === null) {
    return { errors };
  }
  return {
    split: {
      train_split_pct: train / 100,
      validation_split_pct: validation / 100,
      test_split_pct: test / 100,
    },
    errors,
  };
}

export interface OptimizationFormState {
  baseBacktestId: string;
  targetMetric: OptimizationTargetMetric;
  nTrials: string;
  split: SplitForm;
  parameters: Record<string, ParameterDraft>;
  tuning: TuningForm;
}

export type OptimizationFormResult =
  | { ok: true; request: OptimizationRunRequest }
  | { ok: false; errors: Record<string, string> };

/** Safe single path segment, the same rule the backend applies to `base_backtest_id`. */
const SAFE_BACKTEST_ID = /^[A-Za-z0-9._-]+$/;

export function buildOptimizationRequest(state: OptimizationFormState): OptimizationFormResult {
  const errors: Record<string, string> = {};

  if (!state.baseBacktestId) {
    errors.base_backtest_id = "Pick a base backtest.";
  } else if (
    !SAFE_BACKTEST_ID.test(state.baseBacktestId)
    || state.baseBacktestId === "."
    || state.baseBacktestId === ".."
  ) {
    errors.base_backtest_id = "The base backtest id has characters that cannot be used.";
  }

  const trials = parseFiniteNumber(state.nTrials);
  if (trials === null || !Number.isInteger(trials) || trials < 1) {
    errors.n_trials = "Trials must be a whole number of at least 1.";
  }

  const split = buildSplit(state.split);
  Object.assign(errors, split.errors);

  const ranges = buildParameterRanges(state.parameters);
  Object.assign(errors, ranges.errors);

  const tuning = buildTuningFields(state.tuning);
  Object.assign(errors, tuning.errors);

  if (Object.keys(errors).length > 0 || !split.split || trials === null) {
    return { ok: false, errors };
  }

  return {
    ok: true,
    request: {
      base_backtest_id: state.baseBacktestId,
      target_metric: state.targetMetric,
      n_trials: trials,
      train_split_pct: split.split.train_split_pct,
      validation_split_pct: split.split.validation_split_pct,
      test_split_pct: split.split.test_split_pct,
      parameter_ranges: ranges.ranges,
      ...tuning.fields,
    },
  };
}
