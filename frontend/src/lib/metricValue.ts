/**
 * "Value or reason" contract for metrics the API may not have measured.
 *
 * Backend serializers publish `null` for a figure they could not compute and
 * name the cause in `missing_reasons` (live account stats) or leave the value
 * absent under `undefined_metrics` (backtest stats). This module is the single
 * client-side shape for that pair: a {@link MetricValue} carries the number
 * OR the reason it is missing, so a caller cannot accidentally render a
 * missing metric as `0`, `$0` or `0.00%`.
 *
 * Rendering goes through {@link formatMetricValue}: a missing value produces
 * the shared em-dash marker, never a number, and {@link metricValueTooltip}
 * exposes the server-provided reason for a `title` tooltip.
 */

import {
  UNAVAILABLE_STAT_TEXT,
  isUnavailableStatValue,
} from "./statFormat.ts";

export interface MetricValue {
  /** The measured number, or null when the metric is unknown. */
  value: number | null;
  /** Why the value is missing, when the payload says so. */
  missingReason?: string | null;
}

/** Wraps a measured number as a {@link MetricValue}. */
export function metricValue(
  value: number | null | undefined,
  missingReason?: string | null,
): MetricValue {
  return {
    value: typeof value === "number" && Number.isFinite(value) ? value : null,
    missingReason: missingReason ?? null,
  };
}

/** A metric that is unknown, with the reason the payload gave (if any). */
export function missingMetric(
  missingReason?: string | null,
): MetricValue {
  return { value: null, missingReason: missingReason ?? null };
}

/** True when the metric carries no usable number. */
export function isUnavailableMetricValue(metric: MetricValue): boolean {
  return isUnavailableStatValue(metric.value);
}

/**
 * The one formatter for a {@link MetricValue}: the shared unavailable marker
 * for a missing value, otherwise `format` applied to the number. `format`
 * must only ever see a finite number.
 */
export function formatMetricValue(
  metric: MetricValue,
  format: (value: number) => string,
): string {
  if (isUnavailableMetricValue(metric)) {
    return UNAVAILABLE_STAT_TEXT;
  }
  return format(metric.value as number);
}

/**
 * Tooltip text for a missing metric: the server's reason when it gave one,
 * a generic note otherwise. `undefined` for a measured value so callers can
 * spread it straight onto `title`.
 */
export function metricValueTooltip(metric: MetricValue): string | undefined {
  if (!isUnavailableMetricValue(metric)) return undefined;
  const reason = metric.missingReason?.trim();
  return reason || "Not measured";
}

/** Reads a server `missing_reasons` map entry for `key`, if present. */
export function missingReasonFor(
  missingReasons: Record<string, string> | null | undefined,
  key: string,
): string | null {
  const reason = missingReasons?.[key];
  return typeof reason === "string" && reason.trim() ? reason : null;
}
