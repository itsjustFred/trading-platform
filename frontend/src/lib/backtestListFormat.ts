/**
 * Display text for the backtest list cells and cards. Every helper renders an
 * unmeasured value as the shared em dash, never as 0 (see statFormat.ts).
 */

// Explicit `.ts` so `node --test` can load this module directly.
import { formatFixed, formatSignedPercent, UNAVAILABLE_STAT_TEXT } from "./statFormat.ts";

/** PSR is a 0..1 probability, shown as a percentage. */
export function formatPsr(psr: number | null): string {
  return psr === null ? UNAVAILABLE_STAT_TEXT : `${(psr * 100).toFixed(1)}%`;
}

/** Win rate arrives as percent points (see listMetricsFor). */
export function formatWinRate(winRate: number | null): string {
  return winRate === null ? UNAVAILABLE_STAT_TEXT : `${winRate.toFixed(1)}%`;
}

/** Max DD is shown as a negative figure; `maxDrawdown` is its magnitude in points. */
export function formatMaxDrawdown(maxDrawdown: number | null): string {
  return formatSignedPercent(maxDrawdown === null ? null : -maxDrawdown);
}

export function formatPValue(pValue: number | null): string {
  return formatFixed(pValue, 3);
}

const ISO_DATE_PREFIX = /^(\d{4}-\d{2}-\d{2})/;

/**
 * `YYYY-MM-DD` for a stored timestamp. An ISO date prefix is taken as written,
 * so a naive local timestamp does not shift a day through UTC.
 */
export function formatCompactDate(value: string | null | undefined): string {
  const text = (value ?? "").trim();
  if (!text) return UNAVAILABLE_STAT_TEXT;
  const prefix = ISO_DATE_PREFIX.exec(text);
  if (prefix) return prefix[1];
  const parsed = Date.parse(text);
  return Number.isFinite(parsed) ? new Date(parsed).toISOString().slice(0, 10) : text;
}

/** `2020-01-01 → 2021-06-30`. */
export function formatPeriod(
  start: string | null | undefined,
  end: string | null | undefined,
): string {
  return `${formatCompactDate(start)} → ${formatCompactDate(end)}`;
}

/** `SYMBOL · TF`, with the missing half shown as the em dash. */
export function formatSymbolTimeframe(
  symbols: readonly string[] | undefined,
  timeframe: string | undefined,
): string {
  const symbol = (symbols ?? []).join(", ") || UNAVAILABLE_STAT_TEXT;
  return `${symbol} · ${timeframe || UNAVAILABLE_STAT_TEXT}`;
}
