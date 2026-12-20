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

export function chartLocale(): string {
  return typeof navigator !== "undefined" && navigator.language && navigator.language !== "undefined"
    ? navigator.language
    : "en-US";
}
