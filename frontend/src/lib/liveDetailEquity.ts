import type { LiveBalanceCurveResponse } from "../api/types.ts";

/** One balance snapshot; null when the stored value is unusable. */
export interface LiveBalancePoint {
  /** Unix seconds. */
  time: number;
  balance: number | null;
  equity: number | null;
}

export interface LiveBalanceHistory {
  points: LiveBalancePoint[];
  cursor: string | null;
}

/**
 * The history after one more read. The answer holds either the whole history or
 * only the snapshots added since; without a new one `known` itself is returned,
 * so the chart is not rebuilt.
 */
export function extendBalanceHistory(
  known: LiveBalanceHistory | undefined,
  answer: LiveBalanceCurveResponse,
): LiveBalanceHistory {
  if (answer.continues && known && answer.time.length === 0) return known;
  const added = answer.time.map((time, index) => ({
    time,
    balance: answer.balance[index],
    equity: answer.equity[index],
  }));
  const points = answer.continues && known ? known.points.concat(added) : added;
  return { points, cursor: answer.cursor };
}

export interface LiveCurvePoint {
  /** Unix seconds. */
  time: number;
  equity: number;
}

/**
 * Equity and balance curves from the balance snapshots. A snapshot whose
 * equity or balance is not a finite number is left out of that curve: drawing
 * it as 0 would plot a crash that never happened (G22).
 */
export function liveEquityCurves(balances: readonly LiveBalancePoint[]): {
  equity: LiveCurvePoint[];
  balance: LiveCurvePoint[];
} {
  const equity: LiveCurvePoint[] = [];
  const balance: LiveCurvePoint[] = [];
  for (const item of balances) {
    const time = finiteOrNull(item.time);
    if (time === null) continue;
    const equityValue = finiteOrNull(item.equity);
    if (equityValue !== null) equity.push({ time, equity: equityValue });
    const balanceValue = finiteOrNull(item.balance);
    if (balanceValue !== null) balance.push({ time, equity: balanceValue });
  }
  return { equity, balance };
}

/** A finite number, numeric string included, or null. Never invents a fallback. */
function finiteOrNull(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
  }
  return null;
}
