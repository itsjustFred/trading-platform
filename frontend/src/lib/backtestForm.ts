/**
 * Pure form model for the New Backtest page (`/backtests/new`).
 *
 * Everything that turns the form's text inputs into the `POST /api/backtests/run`
 * payload lives here so it is unit-testable without React: defaults, the
 * leverage default by asset class, percent -> fraction conversion, the required
 * fee declaration and slippage shape, and the validation that refuses a run
 * before it reaches the API.
 *
 * Backend contract (`viewer/http_helpers.py::BacktestRunRequest`):
 * - `risk_per_trade_pct` is a fraction: `ge=0, lt=1`. The form edits it in
 *   percent, so 1 % is sent as 0.01.
 * - `fees` must be declared: `"zero"` or `{rate, flat_per_trade}` (rate is a
 *   fraction of notional per side). A run with no fee declaration at all is
 *   refused by the engine ("Missing fee/slippage config"). `parameters` may
 *   declare the fee instead, which is only offered when the strategy's own
 *   defaults carry a fee key.
 * - `slippage: "bps"` requires `slippage_bps`.
 */
import type {
  DataSymbolEntry,
  RunBacktestRequest,
  StrategyParameterValue,
} from "../api/types.ts";
import {
  buildBacktestRules,
  EMPTY_RULES_FORM,
  type BacktestRulesForm,
} from "./backtestRules.ts";

/** Canonical timeframe order from smallest to largest (matches shared/constants.py). */
export const TIMEFRAME_ORDER = [
  "tick",
  "s1",
  "1m",
  "5m",
  "15m",
  "30m",
  "1h",
  "4h",
  "1d",
  "1w",
] as const;

export type BacktestTimeframe = (typeof TIMEFRAME_ORDER)[number];

export const TIMEFRAME_LABELS: Record<string, string> = {
  tick: "Tick",
  s1: "1 Second",
  "1m": "1 Minute",
  "5m": "5 Minutes",
  "15m": "15 Minutes",
  "30m": "30 Minutes",
  "1h": "1 Hour",
  "4h": "4 Hours",
  "1d": "1 Day",
  "1w": "1 Week",
};

/** Backtest timeframes offered in the form. */
export const BACKTEST_TIMEFRAMES: readonly BacktestTimeframe[] = [
  "1m",
  "5m",
  "15m",
  "30m",
  "1h",
  "4h",
  "1d",
  "1w",
];

export const DEFAULT_TIMEFRAME = "1d";
export const DEFAULT_START_DATE = "2018-01-01";
export const DEFAULT_CAPITAL = "100000";
/** Required: the backend refuses runs without a risk-per-trade size. */
export const DEFAULT_RISK_PCT = "1";

export type FeesMode = "" | "zero" | "custom" | "strategy";
export type SlippageChoice = "" | "none" | "spread" | "bps" | "auto";

/**
 * Strategy parameter keys `resolve_fee_model` consumes as fee declarations
 * (`runner/fees.py`). An explicit `fees` field owns this whole group, so the
 * backend refuses a request that also lists any of them in `parameters`.
 */
export const FEE_PARAMETER_KEYS = [
  "fees",
  "fee_rate",
  "fee_flat_per_trade",
  "fee_model",
] as const;

/**
 * Strategy parameter keys `resolve_slippage_model` consumes as slippage
 * declarations (`runner/slippage.py::SLIPPAGE_COST_PARAM_KEYS`). An explicit
 * `slippage`/`slippage_bps` field conflicts with them in `parameters`.
 */
export const SLIPPAGE_PARAMETER_KEYS = [
  "slippage_model",
  "slippage",
  "slippage_bps",
  "slippage_default_bps",
  "slippage_defaults",
] as const;

const COST_PARAMETER_KEYS = new Set<string>([
  ...FEE_PARAMETER_KEYS,
  ...SLIPPAGE_PARAMETER_KEYS,
]);

/** True for reserve fee/slippage parameter keys owned by the cost fields. */
export function isCostParameterKey(key: string): boolean {
  return COST_PARAMETER_KEYS.has(key);
}

export type EquityResolution = "daily" | "full";

export interface BacktestFormState {
  /** Strategy identifier (the registry slug or relative file). */
  strategy: string;
  /** Comma-separated symbols, as typed in `SymbolInput`. */
  symbols: string;
  timeframe: string;
  /** ISO dates; blank means "open-ended" (backend default). */
  start: string;
  end: string;
  capital: string;
  /** Percent of equity, sent as a fraction. */
  riskPct: string;
  maxLeverage: string;
  /** Per-position notional multiple of equity; blank = bounded by leverage. */
  maxPositionPct: string;
  modelingResolution: string;
  feesMode: FeesMode;
  /** Percent of notional per side, sent as a fraction. */
  feeRatePct: string;
  /** Account currency per closed trade. */
  feeFlat: string;
  slippage: SlippageChoice;
  /** Basis points; required when `slippage === "bps"`. */
  slippageBps: string;
  parameters: Record<string, ParameterInput>;
  rules: BacktestRulesForm;
  /** Points of the equity curve to save; the metrics always use every bar. */
  equityResolution: EquityResolution;
  keepIndicators: boolean;
}

export type ParameterKind = "number" | "boolean" | "string" | "null";

export interface ParameterInput {
  kind: ParameterKind;
  value: string | boolean;
}

export interface BacktestFormDefaults {
  timeframe?: string;
  modelingResolution?: string;
}

export function createDefaultForm(defaults: BacktestFormDefaults = {}): BacktestFormState {
  const timeframe = defaults.timeframe ?? DEFAULT_TIMEFRAME;
  return {
    strategy: "",
    symbols: "",
    timeframe,
    start: DEFAULT_START_DATE,
    end: "",
    capital: DEFAULT_CAPITAL,
    riskPct: DEFAULT_RISK_PCT,
    maxLeverage: "1",
    maxPositionPct: "",
    modelingResolution: defaults.modelingResolution ?? defaultModelingResolution(timeframe),
    feesMode: "",
    feeRatePct: "",
    feeFlat: "",
    slippage: "",
    slippageBps: "",
    parameters: {},
    rules: EMPTY_RULES_FORM,
    equityResolution: "daily",
    keepIndicators: false,
  };
}

export function parseSymbolList(text: string): string[] {
  const seen = new Set<string>();
  const symbols: string[] = [];
  for (const raw of text.split(",")) {
    const symbol = raw.trim().toUpperCase();
    if (!symbol || seen.has(symbol)) continue;
    seen.add(symbol);
    symbols.push(symbol);
  }
  return symbols;
}

/**
 * Max leverage default by asset class of the chosen symbol
 * (`useSymbols().categories` keys are the lowercase category names the data
 * catalog infers: forex, indices, metals, energy, equity, etf, crypto, other).
 */
const LEVERAGE_BY_CATEGORY: Record<string, string> = {
  forex: "30",
  indices: "20",
  index: "20",
  commodities: "10",
  commodity: "10",
  metals: "10",
  energy: "10",
  equity: "5",
  equities: "5",
  stocks: "5",
  stock: "5",
  etf: "5",
  crypto: "2",
};

export function defaultLeverageForCategory(category: string | null | undefined): string {
  const key = String(category ?? "").trim().toLowerCase();
  return LEVERAGE_BY_CATEGORY[key] ?? "1";
}

/** The category whose symbol list contains `symbol`, matched case-insensitively. */
export function categoryForSymbol(
  categories: Record<string, string[]>,
  symbol: string,
): string | null {
  const wanted = symbol.trim().toUpperCase();
  if (!wanted) return null;
  for (const [category, symbols] of Object.entries(categories)) {
    if (symbols.some((entry) => entry.trim().toUpperCase() === wanted)) {
      return category;
    }
  }
  return null;
}

export function defaultLeverageForSymbol(
  symbol: string,
  categories: Record<string, string[]>,
): string {
  return defaultLeverageForCategory(categoryForSymbol(categories, symbol));
}

/** All timeframes at or finer than `mainTf` (the modal's modeling-resolution choices). */
export function modelingTimeframes(mainTf: string): BacktestTimeframe[] {
  const index = TIMEFRAME_ORDER.indexOf(mainTf as BacktestTimeframe);
  if (index < 0) return [];
  // Include the main timeframe itself plus every smaller one.
  return [...TIMEFRAME_ORDER.slice(0, index + 1)];
}

/**
 * Modeling resolution default: the MT5-style intrabar timeframe.
 *
 * `1m` when the symbol has `1m` data at or finer than the backtest timeframe,
 * otherwise the finest timeframe the symbol has, otherwise the backtest
 * timeframe itself (no intrabar modelling). Without availability information
 * the conservative choice is the backtest timeframe.
 */
export function defaultModelingResolution(
  mainTf: string,
  availableTimeframes?: readonly string[],
): string {
  const candidates = modelingTimeframes(mainTf);
  if (candidates.length === 0) return "";
  if (!availableTimeframes || availableTimeframes.length === 0) {
    return (candidates as readonly string[]).includes(mainTf) ? mainTf : "";
  }
  const available = new Set(availableTimeframes);
  const usable = candidates.filter((tf) => available.has(tf));
  if (usable.includes("1m")) return "1m";
  if (usable.length > 0) return usable[0] ?? mainTf;
  return (candidates as readonly string[]).includes(mainTf) ? mainTf : "";
}

export interface SymbolCoverage {
  /** Earliest available date (ISO) across the symbol's entries, or null. */
  start: string | null;
  /** Latest available date (ISO) across the symbol's entries, or null. */
  end: string | null;
  /** Every timeframe the data catalog has for the symbol. */
  timeframes: string[];
  /** Date range of the exact (symbol, timeframe) entry, when present. */
  timeframeStart: string | null;
  timeframeEnd: string | null;
}

function minIso(current: string | null, candidate: string | null | undefined): string | null {
  if (!candidate) return current;
  return current === null || candidate < current ? candidate : current;
}

function maxIso(current: string | null, candidate: string | null | undefined): string | null {
  if (!candidate) return current;
  return current === null || candidate > current ? candidate : current;
}

/** Coverage information for one symbol from `/api/data/category/{name}` entries. */
export function findSymbolCoverage(
  entries: readonly DataSymbolEntry[],
  symbol: string,
  timeframe: string,
): SymbolCoverage | null {
  const wanted = symbol.trim().toUpperCase();
  if (!wanted) return null;
  const matching = entries.filter((entry) => entry.symbol.trim().toUpperCase() === wanted);
  if (matching.length === 0) return null;
  let start: string | null = null;
  let end: string | null = null;
  const timeframes: string[] = [];
  for (const entry of matching) {
    start = minIso(start, entry.start);
    end = maxIso(end, entry.end);
    if (entry.timeframe && !timeframes.includes(entry.timeframe)) {
      timeframes.push(entry.timeframe);
    }
  }
  const exact = matching.find((entry) => entry.timeframe === timeframe);
  return {
    start,
    end,
    timeframes,
    timeframeStart: exact?.start ?? null,
    timeframeEnd: exact?.end ?? null,
  };
}

/** Normalise a catalog date/timestamp into the `YYYY-MM-DD` an input[type=date] takes. */
export function toDateInput(value: string | null | undefined): string {
  const trimmed = String(value ?? "").trim();
  if (!/^\d{4}-\d{2}-\d{2}/.test(trimmed)) return "";
  return trimmed.slice(0, 10);
}

/**
 * Warn when the requested period is outside the data catalog's coverage for the
 * primary symbol and timeframe. Returns null when covered or unknown.
 */
export function coverageWarning(
  symbol: string,
  timeframe: string,
  requestedStart: string,
  requestedEnd: string,
  coverage: SymbolCoverage | null,
): string | null {
  if (!coverage || !symbol || !timeframe) return null;
  const availableStart = coverage.timeframeStart;
  const availableEnd = coverage.timeframeEnd;
  if (!availableStart || !availableEnd) {
    const others = coverage.timeframes.filter((tf) => tf !== timeframe);
    const suffix = others.length > 0 ? ` Data exists for: ${others.join(", ")}.` : "";
    return `No ${timeframe} data for ${symbol}.${suffix}`;
  }
  const problems: string[] = [];
  if (requestedStart !== "" && requestedStart < availableStart) {
    problems.push(`starts before ${availableStart}`);
  }
  if (requestedEnd !== "" && requestedEnd > availableEnd) {
    problems.push(`ends after ${availableEnd}`);
  }
  if (problems.length === 0) return null;
  return `Requested range ${problems.join(" and ")} (available ${availableStart} → ${availableEnd}). The run may fail with missing data.`;
}

/** True when the strategy's default parameters already declare trading costs. */
export function hasStrategyFeeDefaults(
  parameters: Record<string, StrategyParameterValue> | null | undefined,
): boolean {
  if (!parameters) return false;
  return FEE_PARAMETER_KEYS.some((key) => {
    const value = parameters[key];
    return value !== undefined && value !== null;
  });
}

export function initialParameterInputs(
  defaults: Record<string, StrategyParameterValue> | null | undefined,
): Record<string, ParameterInput> {
  const inputs: Record<string, ParameterInput> = {};
  for (const [key, value] of Object.entries(defaults ?? {})) {
    if (typeof value === "number" && Number.isFinite(value)) {
      inputs[key] = { kind: "number", value: String(value) };
    } else if (typeof value === "boolean") {
      inputs[key] = { kind: "boolean", value };
    } else if (typeof value === "string") {
      inputs[key] = { kind: "string", value };
    } else {
      inputs[key] = { kind: "null", value: "" };
    }
  }
  return inputs;
}

/** Plain decimal only: `Number.parseFloat` alone would read "5abc" as 5. */
const DECIMAL = /^\+?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;

/** Strategy parameters may be negative (`entry_threshold: -0.05`), money and risk fields may not. */
function parseSignedDecimal(text: string): number | null {
  const trimmed = text.trim();
  if (!trimmed.startsWith("-")) return parseDecimal(trimmed);
  const magnitude = /^-[\d.]/.test(trimmed) ? parseDecimal(trimmed.slice(1)) : null;
  return magnitude === null ? null : -magnitude;
}

function parseDecimal(text: string): number | null {
  const trimmed = text.trim();
  if (trimmed === "" || !DECIMAL.test(trimmed)) return null;
  const value = Number(trimmed);
  return Number.isFinite(value) ? value : null;
}

export interface BacktestFormErrorMap {
  strategy?: string;
  symbols?: string;
  timeframe?: string;
  start?: string;
  end?: string;
  capital?: string;
  riskPct?: string;
  maxLeverage?: string;
  maxPositionPct?: string;
  modelingResolution?: string;
  fees?: string;
  feeRatePct?: string;
  feeFlat?: string;
  slippage?: string;
  slippageBps?: string;
  parameters?: Record<string, string>;
  rules?: string;
}

export type BacktestPayload = RunBacktestRequest;

export type BuildBacktestResult =
  | { ok: true; payload: BacktestPayload }
  | { ok: false; errors: BacktestFormErrorMap };

export interface BacktestBuildOptions {
  /** Allows `feesMode: "strategy"` (the strategy's parameters declare a fee). */
  strategyFeeDefaults?: boolean;
}

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

function isValidIsoDate(text: string): boolean {
  if (!ISO_DATE.test(text)) return false;
  const parsed = new Date(`${text}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === text;
}

function buildParameters(
  inputs: Record<string, ParameterInput>,
  replacedCostKeys: ReadonlySet<string>,
): { values: Record<string, number | string | boolean>; errors: Record<string, string> } {
  const values: Record<string, number | string | boolean> = {};
  const errors: Record<string, string> = {};
  for (const [key, input] of Object.entries(inputs)) {
    // A cost declared as an explicit request field replaces the strategy's
    // same-named cost parameter; sending both is a 422.
    if (replacedCostKeys.has(key)) continue;
    if (input.kind === "boolean") {
      values[key] = Boolean(input.value);
      continue;
    }
    const text = typeof input.value === "string" ? input.value : String(input.value);
    if (input.kind === "number") {
      const parsed = parseSignedDecimal(text);
      if (parsed === null) {
        errors[key] = `Parameter '${key}' must be a valid number`;
      } else {
        values[key] = parsed;
      }
    } else if (input.kind === "null") {
      if (text.trim() !== "") values[key] = text;
    } else {
      values[key] = text;
    }
  }
  return { values, errors };
}

function buildFees(
  form: BacktestFormState,
  allowStrategyDefault: boolean,
): { fees?: RunBacktestRequest["fees"]; errors: BacktestFormErrorMap } {
  const errors: BacktestFormErrorMap = {};
  if (form.feesMode === "zero") {
    return { fees: "zero", errors };
  }
  if (form.feesMode === "strategy" && allowStrategyDefault) {
    // Costs ride inside the strategy's own parameters: omit `fees`.
    return { fees: undefined, errors };
  }
  if (form.feesMode === "custom") {
    const rateText = form.feeRatePct.trim();
    const flatText = form.feeFlat.trim();
    let rate: number | undefined;
    let flat: number | undefined;
    if (rateText !== "") {
      const pct = parseDecimal(rateText);
      if (pct === null || pct < 0) {
        errors.feeRatePct = "Fee rate must be a number of 0 or more";
      } else {
        const fraction = pct / 100;
        if (pct > 0 && fraction <= 0) {
          errors.feeRatePct = "Fee rate is too small";
        } else {
          rate = fraction;
        }
      }
    }
    if (flatText !== "") {
      const parsed = parseDecimal(flatText);
      if (parsed === null || parsed < 0) {
        errors.feeFlat = "Flat fee must be a number of 0 or more";
      } else {
        flat = parsed;
      }
    }
    if (Object.keys(errors).length > 0) return { errors };
    if (rate === undefined && flat === undefined) {
      errors.fees = "Declare the trading costs: enter a fee rate or a flat fee per trade";
      return { errors };
    }
    const custom: { rate?: number; flat_per_trade?: number } = {};
    if (rate !== undefined) custom.rate = rate;
    if (flat !== undefined) custom.flat_per_trade = flat;
    return { fees: custom, errors };
  }
  errors.fees = "Declare the trading costs";
  return { errors };
}

/**
 * Validate the form and map it to the `POST /api/backtests/run` payload.
 * On failure returns per-field errors so the page can render them inline.
 */
export function buildBacktestPayload(
  form: BacktestFormState,
  options: BacktestBuildOptions = {},
): BuildBacktestResult {
  const errors: BacktestFormErrorMap = {};

  const strategy = form.strategy.trim();
  if (!strategy) errors.strategy = "Select a strategy";

  const symbols = parseSymbolList(form.symbols);
  if (symbols.length === 0) errors.symbols = "Enter at least one symbol";

  const timeframe = form.timeframe.trim();
  if (!(TIMEFRAME_ORDER as readonly string[]).includes(timeframe)) {
    errors.timeframe = "Select a timeframe";
  }

  const start = form.start.trim();
  const end = form.end.trim();
  if (start !== "" && !isValidIsoDate(start)) {
    errors.start = "Enter a valid start date";
  }
  if (end !== "" && !isValidIsoDate(end)) {
    errors.end = "Enter a valid end date";
  }
  if (!errors.start && !errors.end && start !== "" && end !== "" && start > end) {
    errors.end = "End date must be on or after the start date";
  }

  const capital = parseDecimal(form.capital);
  if (capital === null || capital <= 0) {
    errors.capital = "Starting capital must be a number greater than 0";
  }

  // Required risk per trade: percent in the UI, fraction in the payload
  // (backend bound: 0 <= risk_per_trade_pct < 1).
  const riskPercent = parseDecimal(form.riskPct);
  let riskFraction: number | undefined;
  if (riskPercent === null || riskPercent <= 0 || riskPercent >= 100) {
    errors.riskPct = "Risk per trade must be above 0 % and below 100 %";
  } else {
    riskFraction = riskPercent / 100;
    if (riskFraction <= 0) {
      errors.riskPct = "Risk per trade is too small";
    }
  }

  const maxLeverage = parseDecimal(form.maxLeverage);
  if (maxLeverage === null || maxLeverage <= 0) {
    errors.maxLeverage = "Max leverage must be a number greater than 0";
  }

  let maxPositionPct: number | undefined;
  if (form.maxPositionPct.trim() !== "") {
    const parsed = parseDecimal(form.maxPositionPct);
    if (parsed === null || parsed <= 0) {
      errors.maxPositionPct = "Max position must be a number greater than 0";
    } else {
      maxPositionPct = parsed;
    }
  }

  const modelingResolution = form.modelingResolution.trim();
  if (modelingResolution !== "" && timeframe !== "") {
    const allowed = modelingTimeframes(timeframe);
    if (allowed.length > 0 && !(allowed as readonly string[]).includes(modelingResolution)) {
      errors.modelingResolution = "Modeling resolution must not be coarser than the backtest timeframe";
    }
  }

  const replacedCostKeys = new Set<string>();
  if (form.feesMode === "zero" || form.feesMode === "custom") {
    for (const key of FEE_PARAMETER_KEYS) replacedCostKeys.add(key);
  }
  if (form.slippage !== "") {
    for (const key of SLIPPAGE_PARAMETER_KEYS) replacedCostKeys.add(key);
  }

  const parameters = buildParameters(form.parameters, replacedCostKeys);
  if (Object.keys(parameters.errors).length > 0) {
    errors.parameters = parameters.errors;
  }

  const fees = buildFees(form, Boolean(options.strategyFeeDefaults));
  if (Object.keys(fees.errors).length > 0) {
    errors.fees = fees.errors.fees;
    if (fees.errors.feeRatePct) errors.feeRatePct = fees.errors.feeRatePct;
    if (fees.errors.feeFlat) errors.feeFlat = fees.errors.feeFlat;
  }

  let slippageBps: number | undefined;
  if (form.slippage === "bps") {
    const parsed = parseDecimal(form.slippageBps);
    if (parsed === null || parsed < 0) {
      errors.slippageBps = "Enter the slippage in basis points (0 or more)";
    } else {
      slippageBps = parsed;
    }
  }

  const rules = buildBacktestRules(form.rules);
  const builtRules = rules.ok ? rules.rules : undefined;
  if (!rules.ok) {
    errors.rules = rules.error;
  }

  if (Object.keys(errors).length > 0) {
    return { ok: false, errors };
  }

  const payload: BacktestPayload = {
    strategy,
    engine: "native",
    symbols,
    timeframe,
    start,
    end,
    capital: capital as number,
    risk_per_trade_pct: riskFraction,
    max_leverage: maxLeverage as number,
    parameters: parameters.values,
  };
  if (modelingResolution !== "") payload.modeling_resolution = modelingResolution;
  if (maxPositionPct !== undefined) payload.max_position_pct = maxPositionPct;
  if (fees.fees !== undefined) payload.fees = fees.fees;
  if (form.slippage !== "") payload.slippage = form.slippage;
  if (slippageBps !== undefined) payload.slippage_bps = slippageBps;
  if (builtRules !== undefined) payload.rules = builtRules;
  if (form.equityResolution === "full") payload.equity_resolution = "full";
  if (form.keepIndicators) payload.keep_indicators = true;
  return { ok: true, payload };
}

/** Short money label for the sticky footer: 100000 -> "$100k". */
export function formatCapitalShort(text: string): string {
  const value = parseDecimal(text);
  if (value === null || value <= 0) return "$—";
  if (value >= 1_000_000) {
    const millions = value / 1_000_000;
    return `$${Number.isInteger(millions) ? millions : millions.toFixed(1).replace(/\.0$/, "")}M`;
  }
  if (value >= 1000) {
    const thousands = value / 1000;
    return `$${Number.isInteger(thousands) ? thousands : thousands.toFixed(1).replace(/\.0$/, "")}k`;
  }
  return `$${value}`;
}

/** Sticky-footer summary line: "NAS100 · 1h · 2018-01-01 → 2026-12-01 · $100k". */
export function formatBacktestSummary(form: BacktestFormState): string {
  const symbols = parseSymbolList(form.symbols);
  const symbolLabel =
    symbols.length === 0
      ? "No symbol"
      : symbols.length === 1
        ? (symbols[0] ?? "")
        : `${symbols[0]} +${symbols.length - 1}`;
  const timeframe = form.timeframe.trim() || "—";
  const start = form.start.trim() || "earliest";
  const end = form.end.trim() || "latest";
  return `${symbolLabel} · ${timeframe} · ${start} → ${end} · ${formatCapitalShort(form.capital)}`;
}
