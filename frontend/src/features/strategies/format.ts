import { formatFixed } from "../../lib/statFormat";

export function formatSharpe(value: number | null): string {
  return formatFixed(value, 2);
}

export function formatCount(value: number): string {
  return Number.isFinite(value) ? value.toLocaleString("en-US") : "—";
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : date.toLocaleDateString("en-US", {
        year: "2-digit",
        month: "short",
        day: "2-digit",
      });
}

function isUnavailable(value: number | null | undefined): value is null | undefined {
  return value === null || value === undefined || !Number.isFinite(value);
}

/** Green for positive Sharpe, red for negative, muted for an unmeasured value. */
export function sharpeTextClass(value: number | null | undefined): string {
  if (isUnavailable(value)) return "text-muted-foreground";
  return value > 0 ? "text-success" : value < 0 ? "text-destructive" : "text-foreground";
}

export function signedPercentTextClass(value: number | null | undefined): string {
  if (isUnavailable(value)) return "text-muted-foreground";
  return value > 0 ? "text-success" : value < 0 ? "text-destructive" : "text-muted-foreground";
}

/** PSR is a 0..1 probability: high is strong evidence, low is not. */
export function psrTextClass(value: number | null): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "text-muted-foreground";
  }
  if (value >= 0.95) return "text-success";
  if (value >= 0.5) return "text-warning";
  return "text-destructive";
}

/** p-value: lower is better; 0.05 is the conventional threshold. */
export function pValueTextClass(value: number | null): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "text-muted-foreground";
  }
  if (value <= 0.05) return "text-success";
  if (value <= 0.1) return "text-warning";
  return "text-muted-foreground";
}
