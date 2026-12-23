/**
 * Hex/rgba equivalents of the design tokens for canvas charts
 * (lightweight-charts and recharts cannot read oklch CSS variables).
 */
export const CHART_COLORS = {
  text: "#9aa3b2",
  grid: "#232833",
  border: "#2e3440",
  primary: "#3d7cf5",
  success: "#2fbf8f",
  successFill: "rgba(47,191,143,0.22)",
  danger: "#ec5a52",
  dangerFill: "rgba(236,90,82,0.22)",
  warning: "#e8b64c",
  violet: "#a77bea",
  muted: "#6b7280",
  palette: ["#3d7cf5", "#2fbf8f", "#e8b64c", "#ec5a52", "#a77bea", "#3cc3d9", "#f08a4b", "#9aa3b2"],
} as const;

/**
 * Browser locale for chart labels, or "en-US" when the browser reports a tag
 * Intl rejects (e.g. "en-US@posix" from a POSIX environment): lightweight-charts
 * throws a RangeError on an invalid tag and the whole chart fails.
 */
export function chartLocale(): string {
  const candidate = typeof navigator === "undefined" ? undefined : navigator.language;
  if (!candidate) return "en-US";
  try {
    return Intl.NumberFormat.supportedLocalesOf([candidate]).length > 0 ? candidate : "en-US";
  } catch {
    return "en-US";
  }
}
