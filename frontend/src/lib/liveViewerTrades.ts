import type { LivePosition } from "../api/types.ts";

function asFinite(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return numeric;
  }
  return fallback;
}

/**
 * Unrealized P&L as a percent of entry notional. An unstated
 * `unrealized_pnl`, or an entry price / size the broker did not state
 * (the payload folds missing values to 0.0), is unknown — never a measured
 * flat 0.00% (G22).
 */
export function positionPnlPercent(position: LivePosition): number | null {
  const pnl = position.unrealized_pnl;
  if (typeof pnl !== "number" || !Number.isFinite(pnl)) return null;
  const entry = asFinite(position.entry_price, 0);
  const qty = Math.abs(asFinite(position.qty, 0));
  if (entry <= 0 || qty <= 0) return null;
  const notional = entry * qty;
  if (notional <= 0) return null;
  return (pnl / notional) * 100;
}
