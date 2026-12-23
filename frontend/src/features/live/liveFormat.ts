/**
 * Display helpers for the live account pages. An unknown value renders as the
 * shared em dash, never as 0, so a missing price or size is not mistaken for a
 * measured zero.
 */
import { UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat.ts";

export function formatLivePrice(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return UNAVAILABLE_STAT_TEXT;
  return value.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 5,
  });
}

export function formatLiveQty(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return UNAVAILABLE_STAT_TEXT;
  return value.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 4,
  });
}

/** UTC `YYYY-MM-DD HH:MM:SS`, or the em dash when the timestamp does not parse. */
export function formatLiveTime(value: string): string {
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return UNAVAILABLE_STAT_TEXT;
  return new Date(parsed).toISOString().slice(0, 19).replace("T", " ");
}

/** Text colour for a signed value: green gain, red loss, neutral when zero or unknown. */
export function signedTextClass(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value === 0) return "";
  return value > 0 ? "text-success" : "text-destructive";
}
