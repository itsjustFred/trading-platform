/**
 * Structured risk-settings form logic for the new live deployment page.
 *
 * The backend accepts a free-form `settings` object whose keys are validated
 * by several live/risk modules (`risk/config.py::RiskConfig`,
 * `risk/live.py`, `live_runner/loss_breaker.py`,
 * `live_runner/pre_submit_caps.py`, `live_runner/broker_reconciliation.py`).
 * This module turns the form state into that object:
 *
 * - fields the user left empty are omitted (the backend default applies);
 * - fields the backend stores as fractions are entered as percent and
 *   converted to fractions;
 * - the optional "Advanced (JSON)" object is merged first, so a structured
 *   field always wins over the same key typed in the JSON box;
 * - values are checked against the same bounds the backend enforces, so a
 *   typo is reported inline before the request is sent.
 */

export type DeploymentSettingsForm = {
  autoTradingEnabled: string;
  maxOpenPerSymbol: string;
  maxRiskPerTradePct: string;
  maxTotalExposurePct: string;
  maxPositions: string;
  maxDeploymentPositions: string;
  maxNotionalPerTrade: string;
  defaultSlAtrMultiplier: string;
  fallbackStopPct: string;
  allowFallbackStop: string;
  rejectMissingStop: string;
  allowShort: string;
  lossBreakerEnabled: string;
  lossBreakerDailyLossPct: string;
  lossBreakerMaxDrawdownPct: string;
  maxEntryDeviationSlPct: string;
  maxEntryQuoteAgeSeconds: string;
  preSubmitMaxQty: string;
  preSubmitMaxNotionalEquityPct: string;
  preSubmitMaxPriceDeviationPct: string;
  preSubmitMaxRiskMultiple: string;
  brokerReconciliationEnabled: string;
  brokerReconciliationIntervalSeconds: string;
  brokerReconciliationQtyTolerance: string;
  brokerReconciliationConsecutiveMismatches: string;
  advancedJson: string;
};

export type DeploymentSettingsErrors = Partial<
  Record<keyof DeploymentSettingsForm, string>
>;

export type DeploymentSettingsBuildResult =
  | { ok: true; settings: Record<string, unknown> }
  | { ok: false; errors: DeploymentSettingsErrors };

export const EMPTY_DEPLOYMENT_SETTINGS_FORM: DeploymentSettingsForm = {
  autoTradingEnabled: "",
  maxOpenPerSymbol: "",
  maxRiskPerTradePct: "",
  maxTotalExposurePct: "",
  maxPositions: "",
  maxDeploymentPositions: "",
  maxNotionalPerTrade: "",
  defaultSlAtrMultiplier: "",
  fallbackStopPct: "",
  allowFallbackStop: "",
  rejectMissingStop: "",
  allowShort: "",
  lossBreakerEnabled: "",
  lossBreakerDailyLossPct: "",
  lossBreakerMaxDrawdownPct: "",
  maxEntryDeviationSlPct: "",
  maxEntryQuoteAgeSeconds: "",
  preSubmitMaxQty: "",
  preSubmitMaxNotionalEquityPct: "",
  preSubmitMaxPriceDeviationPct: "",
  preSubmitMaxRiskMultiple: "",
  brokerReconciliationEnabled: "",
  brokerReconciliationIntervalSeconds: "",
  brokerReconciliationQtyTolerance: "",
  brokerReconciliationConsecutiveMismatches: "",
  advancedJson: "",
};

/**
 * Backend defaults shown as input placeholders (display units, i.e. percent
 * where the input is a percentage). Kept next to the builder so the
 * placeholder and the bound can never drift apart silently.
 */
export const DEPLOYMENT_SETTINGS_DEFAULTS = {
  maxOpenPerSymbol: "1",
  maxRiskPerTradePct: "1",
  maxTotalExposurePct: "5",
  maxPositions: "5",
  maxDeploymentPositions: "Account cap",
  maxNotionalPerTrade: "1.0",
  defaultSlAtrMultiplier: "2.0",
  fallbackStopPct: "2",
  lossBreakerDailyLossPct: "5",
  lossBreakerMaxDrawdownPct: "20",
  maxEntryDeviationSlPct: "25",
  maxEntryQuoteAgeSeconds: "10",
  preSubmitMaxQty: "No cap",
  preSubmitMaxNotionalEquityPct: "Broker max leverage",
  preSubmitMaxPriceDeviationPct: "2",
  preSubmitMaxRiskMultiple: "2.0",
  brokerReconciliationIntervalSeconds: "300",
  brokerReconciliationQtyTolerance: "0.000000001",
  brokerReconciliationConsecutiveMismatches: "2",
} as const;

type NumericFieldSpec = {
  formKey: keyof DeploymentSettingsForm;
  settingKey: string;
  /** Bounds are expressed in the input's display unit. */
  min?: number;
  minExclusive?: boolean;
  max?: number;
  maxExclusive?: boolean;
  integer?: boolean;
  /** Input is a percentage of a backend fraction: divide by 100. */
  percentToFraction?: boolean;
};

const NUMERIC_FIELDS: readonly NumericFieldSpec[] = [
  {
    formKey: "maxOpenPerSymbol",
    settingKey: "internal_max_open_per_symbol",
    min: 1,
    max: 5,
    integer: true,
  },
  {
    formKey: "maxRiskPerTradePct",
    settingKey: "max_risk_per_trade",
    min: 0,
    minExclusive: true,
    max: 100,
    percentToFraction: true,
  },
  {
    formKey: "maxTotalExposurePct",
    settingKey: "max_total_exposure",
    min: 0,
    minExclusive: true,
    max: 100,
    percentToFraction: true,
  },
  {
    formKey: "maxPositions",
    settingKey: "max_positions",
    min: 1,
    integer: true,
  },
  {
    formKey: "maxDeploymentPositions",
    settingKey: "max_deployment_positions",
    min: 1,
    integer: true,
  },
  {
    formKey: "maxNotionalPerTrade",
    settingKey: "max_notional_per_trade",
    min: 0,
    minExclusive: true,
  },
  {
    formKey: "defaultSlAtrMultiplier",
    settingKey: "default_sl_atr_multiplier",
    min: 0,
    minExclusive: true,
  },
  {
    formKey: "fallbackStopPct",
    settingKey: "fallback_stop_pct",
    min: 0,
    minExclusive: true,
    max: 100,
    maxExclusive: true,
    percentToFraction: true,
  },
  {
    formKey: "lossBreakerDailyLossPct",
    settingKey: "loss_breaker_daily_loss_fraction",
    min: 0,
    minExclusive: true,
    max: 100,
    percentToFraction: true,
  },
  {
    formKey: "lossBreakerMaxDrawdownPct",
    settingKey: "loss_breaker_max_drawdown_fraction",
    min: 0,
    minExclusive: true,
    max: 100,
    percentToFraction: true,
  },
  {
    formKey: "maxEntryDeviationSlPct",
    settingKey: "max_entry_deviation_sl_fraction",
    min: 0,
    max: 100,
    percentToFraction: true,
  },
  {
    formKey: "maxEntryQuoteAgeSeconds",
    settingKey: "max_entry_quote_age_seconds",
    min: 0,
    minExclusive: true,
  },
  {
    formKey: "preSubmitMaxQty",
    settingKey: "pre_submit_max_qty",
    min: 0,
    minExclusive: true,
  },
  {
    formKey: "preSubmitMaxNotionalEquityPct",
    settingKey: "pre_submit_max_notional_equity_fraction",
    min: 0,
    minExclusive: true,
    percentToFraction: true,
  },
  {
    formKey: "preSubmitMaxPriceDeviationPct",
    settingKey: "pre_submit_max_price_deviation_fraction",
    min: 0,
    minExclusive: true,
    percentToFraction: true,
  },
  {
    formKey: "preSubmitMaxRiskMultiple",
    settingKey: "pre_submit_max_risk_multiple",
    min: 0,
    minExclusive: true,
  },
  {
    formKey: "brokerReconciliationIntervalSeconds",
    settingKey: "broker_reconciliation_interval_seconds",
    min: 30,
    max: 86_400,
    integer: true,
  },
  {
    formKey: "brokerReconciliationQtyTolerance",
    settingKey: "broker_reconciliation_qty_tolerance",
    min: 0,
    max: 1,
  },
  {
    formKey: "brokerReconciliationConsecutiveMismatches",
    settingKey: "broker_reconciliation_consecutive_mismatches",
    min: 1,
    max: 10,
    integer: true,
  },
];

const BOOLEAN_FIELDS: ReadonlyArray<{
  formKey: keyof DeploymentSettingsForm;
  settingKey: string;
}> = [
  { formKey: "autoTradingEnabled", settingKey: "internal_runner_enabled" },
  { formKey: "allowFallbackStop", settingKey: "allow_fallback_stop" },
  { formKey: "rejectMissingStop", settingKey: "reject_missing_stop" },
  { formKey: "allowShort", settingKey: "allow_short" },
  { formKey: "lossBreakerEnabled", settingKey: "loss_breaker_enabled" },
  {
    formKey: "brokerReconciliationEnabled",
    settingKey: "broker_reconciliation_enabled",
  },
];

/** Keys the structured form owns; the UI uses this to warn about JSON overlaps. */
export const STRUCTURED_SETTINGS_KEYS: ReadonlySet<string> = new Set([
  ...NUMERIC_FIELDS.map((spec) => spec.settingKey),
  ...BOOLEAN_FIELDS.map((spec) => spec.settingKey),
]);

/** Percent input -> backend fraction, rounded to drop binary float noise. */
export function percentToFraction(percent: number): number {
  return Number((percent / 100).toPrecision(12));
}

function isPercentField(spec: NumericFieldSpec): boolean {
  return spec.percentToFraction === true;
}

function rangeMessage(spec: NumericFieldSpec): string {
  const suffix = isPercentField(spec) ? "%" : "";
  const lower =
    spec.min === undefined
      ? null
      : `${spec.minExclusive ? "greater than" : "at least"} ${spec.min}${suffix}`;
  const upper =
    spec.max === undefined
      ? null
      : `${spec.maxExclusive ? "less than" : "at most"} ${spec.max}${suffix}`;
  if (lower && upper) {
    return `Must be ${lower} and ${upper}.`;
  }
  if (lower) {
    return `Must be ${lower}.`;
  }
  if (upper) {
    return `Must be ${upper}.`;
  }
  return "Enter a valid number.";
}

type ParsedNumber =
  | { kind: "empty" }
  | { kind: "invalid" }
  | { kind: "value"; value: number };

function parseNumberInput(raw: string): ParsedNumber {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { kind: "empty" };
  }
  const value = Number(trimmed);
  if (!Number.isFinite(value)) {
    return { kind: "invalid" };
  }
  return { kind: "value", value };
}

function violatesBounds(spec: NumericFieldSpec, value: number): boolean {
  if (spec.min !== undefined) {
    if (spec.minExclusive ? !(value > spec.min) : !(value >= spec.min)) {
      return true;
    }
  }
  if (spec.max !== undefined) {
    if (spec.maxExclusive ? !(value < spec.max) : !(value <= spec.max)) {
      return true;
    }
  }
  return false;
}

function parseAdvancedJson(raw: string): {
  settings: Record<string, unknown>;
  error?: string;
} {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { settings: {} };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return { settings: {}, error: "Advanced JSON is not valid JSON." };
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { settings: {}, error: "Advanced JSON must be a JSON object." };
  }
  return { settings: { ...(parsed as Record<string, unknown>) } };
}

/**
 * Build the `settings` payload from the form. Structured fields overwrite
 * same-named keys from Advanced JSON; empty fields are omitted.
 */
export function buildDeploymentSettings(
  form: DeploymentSettingsForm,
): DeploymentSettingsBuildResult {
  const errors: DeploymentSettingsErrors = {};
  const advanced = parseAdvancedJson(form.advancedJson);
  if (advanced.error) {
    errors.advancedJson = advanced.error;
  }
  const settings: Record<string, unknown> = { ...advanced.settings };

  for (const spec of NUMERIC_FIELDS) {
    const parsed = parseNumberInput(form[spec.formKey]);
    if (parsed.kind === "empty") {
      continue;
    }
    if (parsed.kind === "invalid") {
      errors[spec.formKey] = "Enter a number.";
      continue;
    }
    if (spec.integer && !Number.isInteger(parsed.value)) {
      errors[spec.formKey] = "Enter a whole number.";
      continue;
    }
    if (violatesBounds(spec, parsed.value)) {
      errors[spec.formKey] = rangeMessage(spec);
      continue;
    }
    settings[spec.settingKey] = isPercentField(spec)
      ? percentToFraction(parsed.value)
      : parsed.value;
  }

  for (const spec of BOOLEAN_FIELDS) {
    const raw = form[spec.formKey].trim();
    if (!raw) {
      continue;
    }
    if (raw === "true") {
      settings[spec.settingKey] = true;
    } else if (raw === "false") {
      settings[spec.settingKey] = false;
    } else {
      errors[spec.formKey] = "Choose default, enabled or disabled.";
    }
  }

  if (Object.keys(errors).length > 0) {
    return { ok: false, errors };
  }
  return { ok: true, settings };
}

const TRUTHY_SETTINGS = new Set(["1", "true", "yes", "on"]);

/**
 * Whether the backend's strategy runner will trade this deployment. Without
 * the explicit opt-in an ACTIVE deployment stays inert; the accepted spellings
 * follow `live_runner/internal_strategy_runner.py::_internal_runner_opted_in`.
 */
export function willTradeAutomatically(form: DeploymentSettingsForm): boolean {
  if (form.autoTradingEnabled.trim()) {
    return form.autoTradingEnabled.trim() === "true";
  }
  const value = parseAdvancedJson(form.advancedJson).settings.internal_runner_enabled;
  if (typeof value !== "string" && typeof value !== "boolean" && typeof value !== "number") {
    return false;
  }
  return TRUTHY_SETTINGS.has(String(value).trim().toLowerCase());
}

/** Comma-separated symbol input -> deduplicated uppercase symbol list. */
export function parseSymbolList(raw: string): string[] {
  const seen = new Set<string>();
  const symbols: string[] = [];
  for (const part of raw.split(",")) {
    const symbol = part.trim().toUpperCase();
    if (symbol && !seen.has(symbol)) {
      seen.add(symbol);
      symbols.push(symbol);
    }
  }
  return symbols;
}

type ValidationDetailItem = {
  loc?: unknown;
  msg?: unknown;
};

function formatDetailItem(item: unknown): string | null {
  if (typeof item === "string") {
    return item.trim() || null;
  }
  if (item && typeof item === "object") {
    const detail = item as ValidationDetailItem;
    const msg = typeof detail.msg === "string" ? detail.msg.trim() : "";
    if (!msg) {
      return null;
    }
    if (Array.isArray(detail.loc)) {
      const location = detail.loc
        .filter((part) => part !== "body")
        .map((part) => String(part))
        .join(".");
      return location ? `${location}: ${msg}` : msg;
    }
    return msg;
  }
  return null;
}

/**
 * Human-readable message for a failed create call. FastAPI sends 400 errors
 * with a string `detail` and 422 validation errors with an array of
 * `{loc, msg}` objects; `ApiError.detail` carries either shape.
 */
export function describeDeploymentSubmitError(
  error: unknown,
  fallback: string,
): string {
  if (error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail.trim()) {
      return detail.trim();
    }
    if (Array.isArray(detail)) {
      const parts = detail
        .map(formatDetailItem)
        .filter((part): part is string => part !== null);
      if (parts.length > 0) {
        return parts.join("; ");
      }
    }
    if (detail && typeof detail === "object" && "message" in detail) {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message.trim()) {
        return message.trim();
      }
    }
  }
  if (error instanceof Error && error.message.trim()) {
    return error.message.trim();
  }
  return fallback;
}

/**
 * Keys of an Advanced JSON object that the structured fields also set. The
 * structured value wins, so the form shows these instead of letting a stale
 * JSON value look like it is in effect. Malformed JSON yields no overlaps; the
 * builder reports that error itself.
 */
export function advancedJsonOverlaps(raw: string): string[] {
  const parsed = parseAdvancedJson(raw);
  if (parsed.error) {
    return [];
  }
  return Object.keys(parsed.settings).filter((key) => STRUCTURED_SETTINGS_KEYS.has(key));
}
