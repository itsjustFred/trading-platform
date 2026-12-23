import type { LivePosition } from "../api/types";

export interface OpenPositionsSummary {
  /** null: the backend has not returned this account's positions. */
  count: number | null;
  /** null: unknown for at least one position, or no positions were returned. */
  unrealizedPnl: number | null;
  missingReason: string | null;
}

/**
 * Count and unrealized P&L of an account's open positions. Positions that were
 * not returned (still loading, a failed request, or a broker the endpoint does
 * not support) are unknown and never an empty book.
 */
export function openPositionsSummary(
  positions: readonly LivePosition[] | undefined,
): OpenPositionsSummary {
  if (positions === undefined) {
    return {
      count: null,
      unrealizedPnl: null,
      missingReason: "open positions are not available for this account",
    };
  }
  let sum = 0;
  let unknown = 0;
  for (const { unrealized_pnl: pnl } of positions) {
    if (typeof pnl === "number" && Number.isFinite(pnl)) sum += pnl;
    else unknown += 1;
  }
  return {
    count: positions.length,
    unrealizedPnl: unknown > 0 ? null : sum,
    missingReason:
      unknown > 0 ? `${unknown} open position(s) have an unknown unrealized P&L` : null,
  };
}
