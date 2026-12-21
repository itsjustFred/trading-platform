import type { DataSymbolEntry } from "../api/types.ts";

/**
 * Small pure helpers for the data catalogue: sizes, source names, validation
 * and date bounds. Kept free of React so they can be unit-tested directly.
 */

export type ValidationState = "OK" | "Warning";

export function formatSizeMB(sizeMb: number): string {
  if (!Number.isFinite(sizeMb) || sizeMb <= 0) {
    return "0.00 MB";
  }
  if (sizeMb >= 1024) {
    return `${(sizeMb / 1024).toFixed(2)} GB`;
  }
  return `${sizeMb.toFixed(2)} MB`;
}

/** The one display name per provider id, used on cards, headers and filters. */
const SOURCE_LABELS: Record<string, string> = {
  dukascopy: "Dukascopy",
  yfinance: "Yahoo Finance",
  dolthub: "DoltHub",
  huggingface: "HuggingFace",
  alpaca: "Alpaca",
  jforex: "JForex",
  mt5audit: "MT5 audit",
  mt5audit_full: "MT5 audit (full)",
};

export function humanizeSource(source: string | undefined): string {
  const normalized = (source || "").trim();
  if (!normalized) {
    return "Unknown Source";
  }
  const alias = SOURCE_LABELS[normalized.toLowerCase()];
  if (alias) {
    return alias;
  }
  return normalized
    .replace(/(^|[_-])(\w)/g, (_, prefix: string, letter: string) => `${prefix ? " " : ""}${letter.toUpperCase()}`)
    .trim();
}

export function categoryDefaultSource(category: string): string {
  const normalized = category.toLowerCase();
  if (normalized === "dolthub repos") {
    return "dolthub";
  }
  if (["equities", "etfs"].includes(normalized)) {
    return "yfinance";
  }
  return "dukascopy";
}

export function categoryDefaultAssetClass(category: string): string {
  const normalized = category.toLowerCase();
  if (normalized.includes("metals")) return "metals";
  if (normalized.includes("indices")) return "indices";
  if (normalized.includes("energy")) return "energy";
  if (normalized.includes("forex")) return "forex";
  if (normalized.includes("equities") || normalized.includes("equity")) {
    return "equity";
  }
  if (normalized.includes("etf")) return "etf";
  if (normalized.includes("crypto")) return "crypto";
  return "";
}

export function deriveValidation(
  entry: Pick<DataSymbolEntry, "start" | "end" | "error" | "validation" | "repo">,
): ValidationState {
  if (entry.validation?.status && entry.validation.status !== "ok") {
    return "Warning";
  }
  if (entry.repo) {
    return entry.error ? "Warning" : "OK";
  }
  if (entry.error || !entry.start || !entry.end) {
    return "Warning";
  }
  return "OK";
}

function boundDate(values: Array<string | null | undefined>, pick: "first" | "last"): string | null {
  const filtered = values.filter((value): value is string => Boolean(value));
  if (filtered.length === 0) {
    return null;
  }
  const sorted = [...filtered].sort((a, b) => a.localeCompare(b));
  return pick === "first" ? sorted[0] : (sorted.at(-1) ?? null);
}

export function minDate(values: Array<string | null | undefined>): string | null {
  return boundDate(values, "first");
}

export function maxDate(values: Array<string | null | undefined>): string | null {
  return boundDate(values, "last");
}

export function formatDateLabel(dateValue: string | null | undefined): string {
  return dateValue || "—";
}

export function mergeWarningMessages(messages: Array<string | null | undefined>): string | null {
  const unique = [
    ...new Set(
      messages
        .map((message) => message?.trim())
        .filter((message): message is string => Boolean(message)),
    ),
  ];
  return unique.length > 0 ? unique.join(" | ") : null;
}
