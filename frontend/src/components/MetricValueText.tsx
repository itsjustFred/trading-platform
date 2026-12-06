import type { CSSProperties } from "react";

import {
  formatMetricValue,
  metricValueTooltip,
  type MetricValue,
} from "../lib/metricValue";

/**
 * Renders a {@link MetricValue}: the formatted number, or the shared "—"
 * marker with the missing reason on the tooltip. This is the one component
 * every stat tile should use for a metric the API can leave unmeasured, so
 * "unknown" can never be painted as a real zero.
 */
export function MetricValueText({
  metric,
  format,
  style,
  className,
}: Readonly<{
  metric: MetricValue;
  format: (value: number) => string;
  style?: CSSProperties;
  className?: string;
}>) {
  return (
    <span className={className} style={style} title={metricValueTooltip(metric)}>
      {formatMetricValue(metric, format)}
    </span>
  );
}
