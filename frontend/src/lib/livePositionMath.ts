export interface RealizedStats {
  totalPnl: number;
  winningTrades: number;
  losingTrades: number;
}

/** Price verdicts that vouch for the stored price (mirrors shared/models.py); null = legacy row. */
const USABLE_PRICE_VERDICTS = new Set(["observed", "derived"]);

export interface PricedFill {
  action?: string | null;
  symbol?: string | null;
  actual_price: number | null;
  actual_price_observed?: string | null;
  /** null: the broker did not state a usable size; the fill is skipped, not zero-sized (G22). */
  filled_qty: number | null;
  /**
   * #784: account-currency value of one filled_qty unit per 1.0 price move.
   * Required (non-null) on brokers whose qty unit is not account currency -
   * cTrader - where a missing value makes money unknown, never 1.0.
   */
  pip_value?: number | null;
  execution_time: number;
}

/**
 * The money scale a fill's realized PnL needs (#784): its stored pip_value
 * when usable, else 1.0 on brokers whose qty unit already is account currency
 * per 1.0 price move, else null - unknown, never a wrong number.
 */
export function pipValueScale(
  fill: Pick<PricedFill, "pip_value">,
  pipValueRequired: boolean,
): number | null {
  const raw = fill.pip_value;
  const value = typeof raw === "number" ? raw : Number(raw);
  if (Number.isFinite(value) && value > 0) return value;
  return pipValueRequired ? null : 1;
}

/**
 * A fill's slippage as money in the account currency (positive is in our
 * favour), or null when the slippage or the money scale is unknown (#784).
 */
export function slippagePnl(
  fill: {
    action: string;
    slippage: number | null;
    filled_qty: number | null;
    pip_value?: number | null;
  },
  pipValueRequired: boolean,
): number | null {
  const scale = pipValueScale(fill, pipValueRequired);
  if (scale === null || fill.slippage === null || fill.filled_qty === null) return null;
  const direction = String(fill.action || "").toUpperCase() === "SELL" ? -1 : 1;
  const value = -fill.slippage * fill.filled_qty * direction * scale;
  return Number.isFinite(value) ? value : null;
}

/** Whether a fill's price may be used as a price: a usable verdict and a finite positive number. */
export function fillPriceIsUsable(
  fill: Pick<PricedFill, "actual_price" | "actual_price_observed">,
): boolean {
  const verdict = fill.actual_price_observed;
  // Allowlist: an unknown or misspelled verdict is not a price.
  if (verdict !== null && verdict !== undefined && !USABLE_PRICE_VERDICTS.has(verdict)) {
    return false;
  }
  const price = fill.actual_price;
  return typeof price === "number" && Number.isFinite(price) && price > 0;
}

/**
 * Whether a signal's theoretical price may anchor a P&L: a finite positive
 * number. Deliberately NOT `fillPriceIsUsable` — that gate also judges the
 * execution-price verdict allowlist, which a signal price does not carry;
 * reusing it here would couple the entry leg to the exit leg's verdict set.
 */
export function signalPriceIsUsable(price: unknown): boolean {
  return typeof price === "number" && Number.isFinite(price) && price > 0;
}

/** Why the server could not compute a closing fill's realized PnL (#799). */
export type PnlUnknownReason = "price" | "pip_value";

/** The server-computed realized PnL a fill closed, or the reason it is unknown. */
export function fillRealizedPnl(fill: {
  realized_pnl?: number | null;
  realized_pnl_missing_reason?: PnlUnknownReason | null;
}): { pnl: number | null; unknownReason: PnlUnknownReason | null } {
  const reason = fill.realized_pnl_missing_reason ?? null;
  if (reason !== null) return { pnl: null, unknownReason: reason };
  const pnl = fill.realized_pnl;
  if (typeof pnl === "number" && Number.isFinite(pnl)) {
    return { pnl, unknownReason: null };
  }
  return { pnl: null, unknownReason: null };
}

/** Human label for the reason a closing fill's realized PnL is unknown. */
export function pnlUnknownReasonLabel(reason: PnlUnknownReason): string {
  return reason === "price" ? "fill price" : "pip value";
}

/**
 * A fill's slippage as money in our favour, or null when the signal price,
 * the slippage or the money scale is unknown (#799). A broker-side close has
 * no signal price, so its slippage is unknown rather than a guessed number.
 */
export function fillSlippagePnl(
  fill: {
    theoretical_price: number | null;
    action: string;
    slippage: number | null;
    filled_qty: number | null;
    pip_value?: number | null;
  },
  pipValueRequired: boolean,
): number | null {
  if (!signalPriceIsUsable(fill.theoretical_price)) return null;
  return slippagePnl(fill, pipValueRequired);
}

export interface RealizedTradeStats extends RealizedStats {
  /** Number of fills that closed (part of) a position - the closed round trips. */
  closedTrades: number;
  /** False when any fill has real quantity at an unknown price. */
  complete: boolean;
  unpricedFills: number;
  /**
   * #784: false when a closing fill on a pip-value-required account has no
   * usable stored pip_value - `totalPnl` is then unknown (NaN), while the
   * win/loss counts still report because a positive scale cannot flip a sign.
   */
  pipComplete: boolean;
  pipValueMissingFills: number;
}

/**
 * Reduces the server-computed per-fill realized PnL (#799) into the stats
 * card shape. Opening fills carry neither PnL nor an outcome and are ignored;
 * a fill the server marked with a missing reason keeps its money unknown.
 */
export function summarizeFillRealizedPnl(
  fills: readonly {
    realized_pnl?: number | null;
    realized_pnl_missing_reason?: PnlUnknownReason | null;
    realized_outcome?: "win" | "loss" | "breakeven" | null;
  }[],
): RealizedTradeStats {
  const stats: RealizedTradeStats = {
    totalPnl: 0,
    winningTrades: 0,
    losingTrades: 0,
    closedTrades: 0,
    complete: true,
    unpricedFills: 0,
    pipComplete: true,
    pipValueMissingFills: 0,
  };

  for (const fill of fills) {
    const reason = fill.realized_pnl_missing_reason ?? null;
    const outcome = fill.realized_outcome ?? null;
    const pnl = fill.realized_pnl;
    if (reason === "price") {
      stats.unpricedFills += 1;
      stats.complete = false;
      continue;
    }
    if (reason === "pip_value") {
      stats.pipValueMissingFills += 1;
      stats.pipComplete = false;
      if (outcome !== null) {
        stats.closedTrades += 1;
        if (outcome === "win") stats.winningTrades += 1;
        else if (outcome === "loss") stats.losingTrades += 1;
      }
      continue;
    }
    if (reason !== null) {
      stats.unpricedFills += 1;
      stats.complete = false;
      continue;
    }
    if (outcome === null && (pnl === null || pnl === undefined)) {
      // Opening or adding fill: it closed nothing.
      continue;
    }
    if (outcome !== null && (typeof pnl !== "number" || !Number.isFinite(pnl))) {
      // A closing fill whose money the server did not state is unknown.
      stats.unpricedFills += 1;
      stats.complete = false;
      continue;
    }
    stats.closedTrades += 1;
    if (outcome === "win") stats.winningTrades += 1;
    else if (outcome === "loss") stats.losingTrades += 1;
    if (typeof pnl === "number" && Number.isFinite(pnl)) stats.totalPnl += pnl;
  }

  if (!stats.complete) {
    stats.totalPnl = Number.NaN;
    stats.winningTrades = Number.NaN;
    stats.losingTrades = Number.NaN;
    stats.closedTrades = Number.NaN;
  } else if (!stats.pipComplete) {
    stats.totalPnl = Number.NaN;
  }
  return stats;
}
