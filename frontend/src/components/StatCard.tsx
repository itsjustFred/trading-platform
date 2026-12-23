import { memo } from "react";

import { toPercentPoints, type PercentScale } from "../api/metricScale";
import {
  fixedOrExponential,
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

const NEUTRAL_COLOR = "var(--color-foreground)";
const POSITIVE_COLOR = "var(--color-success)";
const NEGATIVE_COLOR = "var(--color-destructive)";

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
        : `${fixedOrExponential(percentPoints, 2)}%`;
  } else if (format === "none") {
    formatted = unavailable ? UNAVAILABLE_STAT_TEXT : String(value);
  } else {
    formatted = formatStatCardValue(value, format);
  }

  const unknownHint = unavailable && !subtitle ? "unknown" : undefined;

  return (
    <div className="flex min-w-0 flex-col gap-1 rounded-md border border-border bg-card p-3.5">
      <div className="truncate text-[10px] font-medium uppercase tracking-widest text-muted-foreground">
        {label}
      </div>
      <div
        title={title ?? (unavailable ? "Unknown: not measured for this run" : undefined)}
        className="truncate font-mono text-xl font-semibold tabular-nums tracking-tight"
        style={{ color: resolveStatColor(color, format, numVal, finite) }}
      >
        {formatted}
      </div>
      {subtitle || unknownHint ? (
        <div className="truncate text-[11px] text-muted-foreground">{subtitle ?? unknownHint}</div>
      ) : null}
    </div>
  );
});
