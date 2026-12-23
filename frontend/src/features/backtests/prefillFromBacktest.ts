import type {
  BacktestInfo,
  StrategyMeta,
  StrategyParameterValue,
} from "../../api/types.ts";
import { rulesFormFromRuleSet } from "../../lib/backtestRules.ts";
import {
  isCostParameterKey,
  modelingTimeframes,
  type BacktestFormState,
  type ParameterInput,
  type SlippageChoice,
} from "../../lib/backtestForm.ts";

export interface BacktestPrefill {
  patch: Partial<BacktestFormState>;
  /** Values from the old run's parameters, overlaid on the strategy defaults. */
  parameterOverrides: Record<string, StrategyParameterValue>;
  /** True when `patch.maxLeverage` came from the run (don't overwrite with the default). */
  leveragePrefilled: boolean;
  /** True when `patch.modelingResolution` came from the run. */
  modelingPrefilled: boolean;
  /**
   * True when the old run had rules the backend could not rebuild (a legacy
   * multi-symbol rule block); the rule fields are left empty and the form
   * must say so rather than silently re-run rule-free.
   */
  rulesUnrecoverable: boolean;
  /**
   * True when the rule fields were rebuilt from a legacy run's resolved
   * per-symbol values; they approximate the original configuration.
   */
  rulesRebuilt: boolean;
}

function finiteNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function fractionToPercentText(value: unknown): string | undefined {
  const fraction = finiteNumber(value);
  if (fraction === undefined || fraction < 0) return undefined;
  // 0.01 * 100 is 1.0000000000000002 in binary floating point; trim that noise.
  return String(Number((fraction * 100).toPrecision(12)));
}

function positiveNumberText(value: unknown): string | undefined {
  const number = finiteNumber(value);
  if (number === undefined || number <= 0) return undefined;
  return String(number);
}

function nonNegativeNumberText(value: unknown): string | undefined {
  const number = finiteNumber(value);
  if (number === undefined || number < 0) return undefined;
  return String(number);
}

function textOf(value: string | null | undefined): string {
  return typeof value === "string" ? value.trim() : "";
}

function matchStrategy(info: BacktestInfo, strategies: StrategyMeta[]): StrategyMeta | undefined {
  const candidates = [info.strategy_file, info.strategy_slug, info.strategy, info.strategy_display_name]
    .map(textOf)
    .filter(Boolean);
  return strategies.find((strategy) =>
    candidates.some(
      (candidate) =>
        candidate === strategy.file ||
        candidate === strategy.slug ||
        candidate === strategy.name,
    ),
  );
}

/**
 * Best-effort "re-run with these settings" mapping from `GET /api/backtest/{id}/info`.
 *
 * The recorded rule set (`info.rules`) is mapped back onto the rule fields.
 * Fees and slippage are recovered from the run's recorded parameters when the
 * engine cost keys are present.
 */
export function prefillFromBacktest(
  info: BacktestInfo,
  strategies: StrategyMeta[],
): BacktestPrefill {
  const patch: Partial<BacktestFormState> = {};
  const matched = matchStrategy(info, strategies);
  const strategyIdentifier = matched
    ? matched.file || matched.slug
    : textOf(info.strategy_file) || textOf(info.strategy_slug) || textOf(info.strategy);
  if (strategyIdentifier) patch.strategy = strategyIdentifier;

  const symbols = Array.isArray(info.symbols) ? info.symbols.map(textOf).filter(Boolean) : [];
  if (symbols.length > 0) patch.symbols = symbols.join(", ");

  const timeframe = textOf(info.data_timeframe);
  if (timeframe) patch.timeframe = timeframe;

  const rangeStart = textOf(info.timeframe?.start).slice(0, 10);
  const rangeEnd = textOf(info.timeframe?.end).slice(0, 10);
  if (rangeStart) patch.start = rangeStart;
  if (rangeEnd) patch.end = rangeEnd;

  const capital = positiveNumberText(info.initial_capital);
  if (capital) patch.capital = capital;

  const riskConfig = info.risk_config;
  const riskPct = fractionToPercentText(riskConfig?.risk_per_trade_pct);
  if (riskPct) patch.riskPct = riskPct;

  let leveragePrefilled = false;
  const leverage = positiveNumberText(riskConfig?.max_leverage);
  if (leverage) {
    patch.maxLeverage = leverage;
    leveragePrefilled = true;
  }

  const maxPosition = positiveNumberText(riskConfig?.max_position_exposure_pct);
  patch.maxPositionPct = maxPosition ?? "";

  let modelingPrefilled = false;
  const recordedModeling = textOf(riskConfig?.modeling_resolution);
  if (recordedModeling && timeframe) {
    const allowed = modelingTimeframes(timeframe);
    if ((allowed as readonly string[]).includes(recordedModeling)) {
      patch.modelingResolution = recordedModeling;
      modelingPrefilled = true;
    }
  }

  if (info.rules && Object.keys(info.rules).length > 0) {
    patch.rules = rulesFormFromRuleSet(info.rules);
  }

  const rawParameters = info.parameters as Record<string, unknown> | null | undefined;
  const parameterOverrides: Record<string, StrategyParameterValue> = {};
  if (rawParameters) {
    for (const [key, value] of Object.entries(rawParameters)) {
      if (isCostParameterKey(key)) continue;
      if (
        typeof value === "number" ||
        typeof value === "string" ||
        typeof value === "boolean" ||
        value === null
      ) {
        parameterOverrides[key] = value;
      }
    }

    const feeRate = nonNegativeNumberText(rawParameters.fee_rate);
    const feeFlat = nonNegativeNumberText(rawParameters.fee_flat_per_trade);
    if (feeRate !== undefined || feeFlat !== undefined) {
      patch.feesMode = "custom";
      if (feeRate !== undefined) patch.feeRatePct = fractionToPercentText(Number(feeRate));
      if (feeFlat !== undefined) patch.feeFlat = feeFlat;
    } else if (typeof rawParameters.fees === "string" && rawParameters.fees.trim().toLowerCase() === "zero") {
      patch.feesMode = "zero";
    } else if (
      rawParameters.fee_model !== undefined &&
      rawParameters.fee_model !== null
    ) {
      // The strategy's own parameter declared the fee; re-run with its default.
      patch.feesMode = "strategy";
    }

    const slippage = textOf(typeof rawParameters.slippage === "string" ? rawParameters.slippage : "");
    const recordedBps = nonNegativeNumberText(rawParameters.slippage_bps);
    if (slippage === "bps" || (slippage === "" && recordedBps !== undefined)) {
      if (recordedBps !== undefined) {
        patch.slippage = "bps";
        patch.slippageBps = recordedBps;
      }
    } else if (["none", "zero", "spread", "auto"].includes(slippage)) {
      patch.slippage = (slippage === "zero" ? "none" : slippage) as SlippageChoice;
    }
  }

  return {
    patch,
    parameterOverrides,
    leveragePrefilled,
    modelingPrefilled,
    rulesUnrecoverable: info.rules_unrecoverable === true,
    rulesRebuilt: info.rules_rebuilt === true,
  };
}

/**
 * Overlay the old run's parameter values onto the selected strategy's default
 * inputs. Only keys the strategy declares are overlaid, and only when the value
 * is compatible with the default's type.
 */
export function overlayParameterPrefill(
  inputs: Record<string, ParameterInput>,
  overrides: Record<string, StrategyParameterValue> | null | undefined,
): Record<string, ParameterInput> {
  if (!overrides) return inputs;
  const merged: Record<string, ParameterInput> = { ...inputs };
  for (const [key, input] of Object.entries(inputs)) {
    if (!(key in overrides)) continue;
    const value = overrides[key];
    if (input.kind === "number" && typeof value === "number" && Number.isFinite(value)) {
      merged[key] = { kind: "number", value: String(value) };
    } else if (input.kind === "boolean" && typeof value === "boolean") {
      merged[key] = { kind: "boolean", value };
    } else if (input.kind === "string" && typeof value === "string") {
      merged[key] = { kind: "string", value };
    } else if (input.kind === "null" && value !== null) {
      merged[key] = { kind: "null", value: String(value) };
    }
  }
  return merged;
}
