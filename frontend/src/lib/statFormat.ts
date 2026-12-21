/**
 * Formatting helpers shared by StatCard-style value tiles.
 *
 * Extracted from components/StatCard.tsx to keep the component itself free of
 * nested conditional expressions (Sonar S3358) and to make the number
 * formatting rules testable without a DOM.
 */

export type StatCardFormat = "currency" | "percent" | "number" | "none";

/**
 * Rendered when a metric is genuinely unavailable.
 *
 * A missing metric must never be shown as `0`, `$0` or `0.00%`: a real zero
 * return, a flat equity curve and "we could not compute this" are different
 * facts, and collapsing them misleads whoever reads the tile.
 */
export const UNAVAILABLE_STAT_TEXT = "—";

const CURRENCY_DIGITS = {
  minimumFractionDigits: 0,
  maximumFractionDigits: 0,
} as const;

/**
 * `value` rounded to the displayed precision, with negative zero folded to 0.
 * Sign decisions must use this, not the raw value: -0.4 at 0 digits is "-0"
 * and -0.001 at 2 digits is "-0.00" if the sign is taken before rounding.
 */
function roundForDisplay(value: number, digits: number): number {
  const rounded = Number(value.toFixed(digits));
  return rounded === 0 ? 0 : rounded;
}

/** Above this magnitude a fixed-point percent becomes an unreadable digit run. */
const EXPONENT_THRESHOLD = 1e6;

/**
 * `value` with `digits` decimals, or in exponent notation (`3.10e+23`) once
 * its magnitude reaches a million, so a degenerate result (CAGR of a one-trade
 * run) stays readable instead of printing two dozen digits.
 */
export function fixedOrExponential(value: number, digits: number): string {
  return Math.abs(value) >= EXPONENT_THRESHOLD ? value.toExponential(2) : value.toFixed(digits);
}

function toNumber(value: string | number): number {
  return typeof value === "number" ? value : Number.parseFloat(String(value));
}

/**
 * True when a value carries no number AND no meaningful text: null, undefined,
 * an empty/whitespace string, or a non-finite number.
 *
 * A non-empty non-numeric string such as "n/a" is deliberate labelling by the
 * caller and is passed through unchanged; it is not an unavailable metric.
 */
export function isUnavailableStatValue(
  value: string | number | null | undefined,
): boolean {
  if (value === null || value === undefined) return true;
  if (typeof value === "number") return !Number.isFinite(value);
  if (typeof value === "string") {
    return value.trim() === "";
  }
  return true;
}

/** Renders a stat value for the requested display format. */
export function formatStatCardValue(
  value: string | number | null | undefined,
  format: StatCardFormat,
): string {
  if (isUnavailableStatValue(value)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  if (typeof value === "string" && !Number.isFinite(toNumber(value))) {
    // Deliberate non-numeric label such as "n/a": show it verbatim.
    return value;
  }
  const numVal = toNumber(value as string | number);

  if (format === "currency") {
    const rounded = roundForDisplay(numVal, CURRENCY_DIGITS.maximumFractionDigits);
    const magnitude = Math.abs(rounded).toLocaleString("en-US", CURRENCY_DIGITS);
    return rounded >= 0 ? `$${magnitude}` : `-$${magnitude}`;
  }
  if (format === "percent") {
    return `${fixedOrExponential(numVal, 2)}%`;
  }
  if (format === "number") {
    return numVal.toLocaleString("en-US", { maximumFractionDigits: 2 });
  }
  return String(value);
}

const SIGN_COLORS = {
  positive: "#3fb950",
  negative: "#f85149",
  neutral: "#c9d1d9",
} as const;

/** Auto-detects a sign-based color for numeric currency/percent values. */
export function resolveStatCardColor(
  color: string | undefined,
  value: string | number | null | undefined,
  format: StatCardFormat,
): string {
  if (color) {
    return color;
  }
  if (format !== "currency" && format !== "percent") {
    return SIGN_COLORS.neutral;
  }
  if (isUnavailableStatValue(value)) {
    return SIGN_COLORS.neutral;
  }
  const numVal = toNumber(value as string | number);
  if (!Number.isFinite(numVal)) {
    return SIGN_COLORS.neutral;
  }
  if (numVal > 0) {
    return SIGN_COLORS.positive;
  }
  if (numVal < 0) {
    return SIGN_COLORS.negative;
  }
  return SIGN_COLORS.neutral;
}

const PSR_TONES = {
  high: "#3fb950",
  mid: "#d29922",
  low: "#f85149",
} as const;

export type PsrLevel = "high" | "mid" | "low";

/**
 * Tier of a Probability of Sharpe Ratio value (0..1), or `undefined` when it
 * cannot be computed - same contract as `sharpeLevel`. Token-neutral: callers
 * that need a colour map the level to their own palette.
 */
export function psrLevel(
  psr: number | string | null | undefined,
): PsrLevel | undefined {
  if (isUnavailableStatValue(psr)) return undefined;
  const value = Number(psr);
  if (!Number.isFinite(value)) return undefined;
  if (value >= 0.95) return "high";
  if (value >= 0.5) return "mid";
  return "low";
}

export function psrTone(
  psr: number | string | null | undefined,
): string | undefined {
  const level = psrLevel(psr);
  return level === undefined ? undefined : PSR_TONES[level];
}

const SHARPE_TONES = {
  strong: "#3fb950",
  weak: "#d29922",
  negative: "#f85149",
} as const;

/**
 * Formats a ratio (Sharpe, Sortino, PSR) to a fixed number of decimals, or
 * returns null when the value is absent so the caller renders the shared
 * unavailable marker.
 *
 * Ratios need more decimals than StatCard's "number" format provides, so the
 * precision is applied here -- but only when a value actually exists. Coercing
 * with `|| 0` first would render a ratio that could not be computed as a genuine
 * zero, and those are very different facts: one is a measurement, the other is
 * an absence.
 */
export function formatRatioStat(
  value: number | string | null | undefined,
  decimals = 3,
): string | null {
  if (isUnavailableStatValue(value)) return null;
  return Number(value).toFixed(decimals);
}

/**
 * Tier color for a Sharpe ratio, or `undefined` when it cannot be computed.
 *
 * The backend emits `null` for a statistic it could not compute, and `undefined` is
 * how a caller says "no opinion" to `StatCard`, which then renders its neutral
 * state. Returning a tone for an absent number would attach a performance judgement
 * to a measurement that was never made - amber for a null Sharpe reads as "measured,
 * and mediocre".
 *
 * This is the only place the Sharpe tiers are decided. `PortfolioDetailPage` used to
 * inline a two-tier version of this rule while `BacktestDetailPage` called this
 * helper, so a *negative* Sharpe showed amber on the portfolio page and red on the
 * backtest page: the same metric, two screens, two answers.
 */
export type SharpeLevel = "strong" | "weak" | "negative";

/**
 * Tier of a Sharpe ratio, or `undefined` when it cannot be computed. The
 * thresholds live here; `sharpeTone` and token-based callers both read them.
 */
export function sharpeLevel(
  sharpe: number | string | null | undefined,
): SharpeLevel | undefined {
  if (isUnavailableStatValue(sharpe)) return undefined;
  const value = Number(sharpe);
  // A string label such as "n/a" is not empty, so the guard above lets it
  // through, and every comparison against NaN is false - which would fall
  // through to the negative tone and paint an unparseable value red.
  if (!Number.isFinite(value)) return undefined;
  if (value > 1) return "strong";
  if (value > 0) return "weak";
  return "negative";
}

export function sharpeTone(
  sharpe: number | string | null | undefined,
): string | undefined {
  const level = sharpeLevel(sharpe);
  return level === undefined ? undefined : SHARPE_TONES[level];
}

/** "+"/"-" prefix for signed USD values (no prefix at zero). */
export function signedUsdPrefix(value: number): string {
  if (value > 0) {
    return "+";
  }
  return value < 0 ? "-" : "";
}

/** Renders a signed USD amount with a fixed 2-decimal magnitude. */
export function formatSignedUsd(
  value: number | null | undefined,
): string {
  if (isUnavailableStatValue(value)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const numVal = Number(value);
  if (!Number.isFinite(numVal)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const rounded = roundForDisplay(numVal, 2);
  const sign = signedUsdPrefix(rounded);
  return `${sign}$${Math.abs(rounded).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

/**
 * USD amount with a fixed number of decimals (`$1,234.50`). Unavailable
 * values render as the shared em-dash marker, never `$NaN` or `$0`.
 */
export function formatUsd(
  value: string | number | null | undefined,
  digits = 2,
): string {
  if (isUnavailableStatValue(value)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const numVal = toNumber(value as string | number);
  if (!Number.isFinite(numVal)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const rounded = roundForDisplay(numVal, digits);
  return `${rounded < 0 ? "-" : ""}$${Math.abs(rounded).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

/**
 * Percentage with a fixed number of decimals (`12.3%`). Unavailable values
 * render as the shared em-dash marker.
 */
export function formatPercent(
  value: number | null | undefined,
  digits = 1,
): string {
  if (isUnavailableStatValue(value)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const numVal = Number(value);
  if (!Number.isFinite(numVal)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  return `${numVal.toFixed(digits)}%`;
}

/**
 * Signed percentage (`+12.30%`, `-4.50%`, `0.00%` at zero - no sign, matching
 * `signedUsdPrefix`). Unavailable values render as the shared em-dash marker.
 */
export function formatSignedPercent(
  value: number | null | undefined,
  digits = 2,
): string {
  if (isUnavailableStatValue(value)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const numVal = roundForDisplay(Number(value), digits);
  if (!Number.isFinite(numVal)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  return `${numVal > 0 ? "+" : ""}${numVal.toFixed(digits)}%`;
}

/** Fixed-decimal number (`1.234`), or the shared em-dash when unmeasured. */
export function formatFixed(
  value: number | null | undefined,
  digits = 3,
): string {
  if (isUnavailableStatValue(value)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  const numVal = Number(value);
  if (!Number.isFinite(numVal)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  return numVal.toFixed(digits);
}

export type MetricTone = "positive" | "negative" | "warning" | "neutral";

export const METRIC_TONE_COLORS: Record<MetricTone, string> = {
  positive: "#3fb950",
  negative: "#f85149",
  warning: "#d29922",
  neutral: "var(--color-text-muted)",
};

/**
 * Sign tone for a measured metric: non-negative is positive, negative is
 * negative, and an unmeasured value is neutral rather than judged. Unlike
 * `sharpeTone`, a genuine zero is non-negative here; `sharpeTone` has the
 * three-tier rule where zero is negative.
 */
export function signMetricTone(
  value: number | null | undefined,
): MetricTone {
  if (isUnavailableStatValue(value)) return "neutral";
  const numVal = Number(value);
  if (!Number.isFinite(numVal)) return "neutral";
  return numVal >= 0 ? "positive" : "negative";
}
