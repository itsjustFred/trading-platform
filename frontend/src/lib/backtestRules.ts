/**
 * The optional backtest rule set (#431) set in the Create Backtest form's
 * "Additional settings" section.
 *
 * The backend validates the shape (`runner/engines/rules.py::BacktestRuleSet`).
 * This turns the form fields into the JSON object the API takes. A rule that is
 * not switched on is not sent, and a blank limit is off: with the section
 * untouched the run sends no rules at all, exactly as
 * before the section existed. A value that is not a valid number is refused here
 * so the run never starts without a rule the operator typed in.
 */
export type BrokerVolumeMode = "" | "refuse" | "round_up";

export interface BacktestRulesForm {
  /** Loss breaker switched on; while off its fields are disabled and not sent. */
  lossBreakerEnabled: boolean;
  /** Daily loss limit in percent of start-of-day equity; blank = no daily limit. */
  dailyLossPct: string;
  /** Max drawdown limit in percent of peak equity; blank = no drawdown limit. */
  maxDrawdownPct: string;
  /** Close every open position when a limit trips (prop-firm style). */
  flattenOnTrip: boolean;
  /** Broker minimum-volume handling; "" = rule off. */
  volumeMode: BrokerVolumeMode;
  /**
   * Broker minimum volume; blank = resolved by the backend from the strategy's
   * lot parameters or the verified symbol spec, and the run fails if neither
   * exists (`runner/engines/rules.py::BrokerVolumeRule`).
   */
  minVolume: string;
  /** Broker volume step; blank resolves like `minVolume`. */
  volumeStep: string;
}

export const EMPTY_RULES_FORM: BacktestRulesForm = {
  lossBreakerEnabled: false,
  dailyLossPct: "",
  maxDrawdownPct: "",
  flattenOnTrip: false,
  volumeMode: "",
  minVolume: "",
  volumeStep: "",
};

export type BacktestRulesInput =
  | { ok: true; rules: Record<string, unknown> | undefined }
  | { ok: false; error: string };

/**
 * A breaker fraction of 1 (100 %) is never reached by a run that still has
 * equity, so a blank limit next to a set one is sent as 1 - "off" - instead of
 * being left to the backend default (5 % daily / 20 % drawdown), which would
 * switch on a limit the operator left empty.
 */
const LIMIT_OFF_FRACTION = 1;

type Parsed = { ok: true; value: number | undefined } | { ok: false; error: string };

/** Plain decimal only: Number() alone would also read "0x10" as 16. */
const DECIMAL = /^\+?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i;

function parseOptionalNumber(text: string, label: string): Parsed {
  const trimmed = text.trim();
  if (trimmed === "") {
    return { ok: true, value: undefined };
  }
  const value = DECIMAL.test(trimmed) ? Number(trimmed) : Number.NaN;
  if (!Number.isFinite(value) || value <= 0) {
    return { ok: false, error: `${label} must be a positive number` };
  }
  return { ok: true, value };
}

function parsePercent(text: string, label: string): Parsed {
  const parsed = parseOptionalNumber(text, label);
  if (!parsed.ok || parsed.value === undefined) {
    return parsed;
  }
  // 100 % is the "off" value a blank limit is sent as, so a typed limit must
  // stay below it; a value so small that /100 underflows to 0 is refused too.
  const fraction = parsed.value / 100;
  if (fraction >= LIMIT_OFF_FRACTION || fraction <= 0) {
    return { ok: false, error: `${label} must be above 0 % and below 100 %` };
  }
  return { ok: true, value: fraction };
}

export function activeRuleCount(form: BacktestRulesForm): number {
  return (form.lossBreakerEnabled ? 1 : 0) + (form.volumeMode === "" ? 0 : 1);
}

/**
 * Ticking the loss breaker with both limits blank pre-fills the live defaults
 * (`shared/loss_breaker.py::DEFAULT_DAILY_LOSS_FRACTION` 5 % and
 * `DEFAULT_MAX_DRAWDOWN_FRACTION` 20 %) so it does something out of the box; a
 * limit already typed in is kept.
 */
export function withLossBreakerEnabled(form: BacktestRulesForm, enabled: boolean): BacktestRulesForm {
  const bothBlank = form.dailyLossPct.trim() === "" && form.maxDrawdownPct.trim() === "";
  return {
    ...form,
    lossBreakerEnabled: enabled,
    ...(enabled && bothBlank ? { dailyLossPct: "5", maxDrawdownPct: "20" } : {}),
  };
}

export function buildBacktestRules(form: BacktestRulesForm): BacktestRulesInput {
  const rules: Record<string, unknown> = {};

  // With the loss breaker off its inputs are disabled; leftover values in
  // them are not sent.
  if (form.lossBreakerEnabled) {
    const daily = parsePercent(form.dailyLossPct, "Daily loss limit");
    if (!daily.ok) return daily;
    const drawdown = parsePercent(form.maxDrawdownPct, "Max drawdown limit");
    if (!drawdown.ok) return drawdown;
    if (daily.value === undefined && drawdown.value === undefined) {
      return { ok: false, error: "Loss breaker needs a daily loss or max drawdown limit" };
    }
    rules.loss_breaker = {
      daily_loss_fraction: daily.value ?? LIMIT_OFF_FRACTION,
      max_drawdown_fraction: drawdown.value ?? LIMIT_OFF_FRACTION,
      flatten_on_trip: form.flattenOnTrip,
    };
  }

  // With the broker volume rule off its inputs are disabled; leftover values
  // in them are not sent.
  if (form.volumeMode !== "") {
    const minVolume = parseOptionalNumber(form.minVolume, "Min volume");
    if (!minVolume.ok) return minVolume;
    const volumeStep = parseOptionalNumber(form.volumeStep, "Volume step");
    if (!volumeStep.ok) return volumeStep;
    const brokerVolume: Record<string, unknown> = { mode: form.volumeMode };
    if (minVolume.value !== undefined) brokerVolume.min_volume = minVolume.value;
    if (volumeStep.value !== undefined) brokerVolume.volume_step = volumeStep.value;
    rules.broker_volume = brokerVolume;
  }

  return { ok: true, rules: Object.keys(rules).length > 0 ? rules : undefined };
}
