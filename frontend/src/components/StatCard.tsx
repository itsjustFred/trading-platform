import { memo } from "react";

import { toPercentPoints, type PercentScale } from "../api/metricScale";
import {
  formatStatCardValue,
  isUnavailableStatValue,
  UNAVAILABLE_STAT_TEXT,
} from "../lib/statFormat";

interface StatCardProps {
  label: string;
  value: string | number | null | undefined;
  subtitle?: string;
  color?: string;
  format?: "currency" | "percent" | "number" | "none";
  /** Required whenever format="percent": the scale the value arrives in. */
  percentScale?: PercentScale;
  /** Tooltip on the value, e.g. the payload's missing reason for an em dash. */
  title?: string;
}

const NEUTRAL_COLOR = "#c9d1d9";
const POSITIVE_COLOR = "#3fb950";
const NEGATIVE_COLOR = "#f85149";

/** Auto-detect the value color when the caller did not pin one. */
function resolveStatColor(
  color: string | undefined,
  format: StatCardProps["format"],
  numVal: number,
  finite: boolean,
): string {
  if (color) return color;
  if (!finite || (format !== "currency" && format !== "percent")) return NEUTRAL_COLOR;
  if (numVal > 0) return POSITIVE_COLOR;
  if (numVal < 0) return NEGATIVE_COLOR;
  return NEUTRAL_COLOR;
}

export const StatCard = memo(function StatCard({
  label,
  value,
  subtitle,
  color,
  format = "none",
  percentScale = "points",
  title,
}: StatCardProps) {
  const numVal = typeof value === "number" ? value : parseFloat(String(value ?? ""));
  // `Number.isFinite`, not `!Number.isNaN`: `Infinity` is not NaN, so the NaN
  // check let it through as a real measurement - it rendered "Infinity%" and was
  // coloured as a gain. An infinite stat is a failed computation, not a result.
  const finite = Number.isFinite(numVal);
  // An unavailable metric renders as an em dash, never as 0 / $0 / 0.00%, so a
  // missing value is never mistaken for a genuine zero.
  const unavailable = isUnavailableStatValue(value);
  // Delegate to the shared formatter so this card cannot drift from the rest of
  // the UI. Formatting here directly meant a deliberate non-numeric label such
  // as "n/a" reached Math.abs/toLocaleString as NaN and rendered "$NaN".
  const percentPoints =
    format === "percent" && finite ? toPercentPoints(numVal, percentScale) : null;
  let formatted: string;
  if (format === "percent") {
    formatted =
      percentPoints == null
        ? UNAVAILABLE_STAT_TEXT
        : `${percentPoints.toFixed(2)}%`;
  } else if (format === "none") {
    formatted = unavailable ? UNAVAILABLE_STAT_TEXT : String(value);
  } else {
    formatted = formatStatCardValue(value, format);
  }

  return (
    <div
      style={{
        background: "var(--color-surface)",
        border: "1px solid var(--color-border)",
        borderRadius: "8px",
        padding: "16px",
      }}
    >
      <div
        style={{
          fontSize: "0.75rem",
          textTransform: "uppercase",
          color: "var(--color-text-muted)",
          letterSpacing: "0.5px",
          marginBottom: "4px",
        }}
      >
        {label}
      </div>
      <div
        title={title}
        style={{
          fontSize: "1.25rem",
          fontWeight: 700,
          fontVariantNumeric: "tabular-nums",
          color: resolveStatColor(color, format, numVal, finite),
        }}
      >
        {formatted}
      </div>
      {subtitle && (
        <div
          style={{
            color: "var(--color-text-muted)",
            fontSize: "0.7rem",
            marginTop: "2px",
          }}
        >
          {subtitle}
        </div>
      )}
    </div>
  );
});
