/**
 * Trade price and quantity display. Raw floats ("$1,314.82598") read as false
 * precision, so the digits follow the size of the number. An unknown value is
 * the shared em dash, never 0.
 */

// Explicit `.ts` so `node --test` can load this module directly.
import { UNAVAILABLE_STAT_TEXT } from "./statFormat.ts";

function finiteOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/**
 * `$1,314.83` for |price| >= 1000 (2 decimals), `$12.500` for 10..1000
 * (3 decimals), and 2 to 5 decimals below 10. The sign goes before the symbol.
 */
export function formatTradePrice(value: number | null | undefined): string {
  const numeric = finiteOrNull(value);
  if (numeric === null) return UNAVAILABLE_STAT_TEXT;
  const magnitude = Math.abs(numeric);
  const digits =
    magnitude >= 1000
      ? { minimumFractionDigits: 2, maximumFractionDigits: 2 }
      : magnitude >= 10
        ? { minimumFractionDigits: 3, maximumFractionDigits: 3 }
        : { minimumFractionDigits: 2, maximumFractionDigits: 5 };
  const sign = numeric < 0 ? "-" : "";
  return `${sign}$${magnitude.toLocaleString("en-US", digits)}`;
}

/** Up to four decimals, trailing zeros dropped: `67,024.1287`, `1.5`, `2`. */
export function formatTradeQuantity(value: number | null | undefined): string {
  const numeric = finiteOrNull(value);
  if (numeric === null) return UNAVAILABLE_STAT_TEXT;
  return numeric.toLocaleString("en-US", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 4,
  });
}

/**
 * Position size for a table cell: whole units from 1,000 up (`107,708`), two
 * decimals from 10 (`28.75`), four below that (`0.1234`). An unknown size is
 * the em dash.
 */
export function formatTradeSize(value: number | null | undefined): string {
  const numeric = finiteOrNull(value);
  if (numeric === null) return UNAVAILABLE_STAT_TEXT;
  const magnitude = Math.abs(numeric);
  const maximumFractionDigits = magnitude >= 1000 ? 0 : magnitude >= 10 ? 2 : 4;
  return numeric.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits });
}
