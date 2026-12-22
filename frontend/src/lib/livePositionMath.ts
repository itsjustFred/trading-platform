export interface PositionState {
  qty: number;
  avg: number;
}

export interface RealizedStats {
  totalPnl: number;
  winningTrades: number;
  losingTrades: number;
}

/** Folds a fill into an existing position, returning realized PnL from any closed part. */
export function applyFillToPosition(
  positions: Map<string, PositionState>,
  symbol: string,
  delta: number,
  price: number,
  pipValue = 1,
): RealizedStats {
  const stats: RealizedStats = {
    totalPnl: 0,
    winningTrades: 0,
    losingTrades: 0,
  };
  const current = positions.get(symbol) ?? { qty: 0, avg: 0 };
  const currentQty = current.qty;
  const currentAvg = current.avg;

  if (currentQty === 0) {
    positions.set(symbol, { qty: delta, avg: price });
    return stats;
  }

  if (currentQty * delta > 0) {
    const combinedQty = Math.abs(currentQty) + Math.abs(delta);
    const nextAvg =
      combinedQty > 0
        ? (Math.abs(currentQty) * currentAvg + Math.abs(delta) * price) /
          combinedQty
        : price;
    positions.set(symbol, { qty: currentQty + delta, avg: nextAvg });
    return stats;
  }

  const closedQty = Math.min(Math.abs(currentQty), Math.abs(delta));
  if (closedQty > 0) {
    const sideSign = currentQty > 0 ? 1 : -1;
    // #784: the closing fill's pip_value carries the broker's qty units into
    // account currency; it is always positive, so it cannot flip the sign the
    // win/loss counts are taken from.
    const realizedPnl = (price - currentAvg) * closedQty * sideSign * pipValue;
    stats.totalPnl += realizedPnl;
    if (realizedPnl > 0) {
      stats.winningTrades += 1;
    } else if (realizedPnl < 0) {
      stats.losingTrades += 1;
    }
  }

  const newQty = currentQty + delta;
  if (newQty === 0) {
    positions.set(symbol, { qty: 0, avg: 0 });
  } else if (currentQty * newQty > 0) {
    positions.set(symbol, { qty: newQty, avg: currentAvg });
  } else {
    positions.set(symbol, { qty: newQty, avg: price });
  }
  return stats;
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

/**
 * The PnL a closed-trade row may claim: the first finite candidate, but only
 * when the fill's price is usable. An unpriced or mispriced fill
 * (`sent_bad`/`absent`/`derived_unavailable`, or a stored 0.0) has no
 * measurable PnL, whatever the signal metadata happens to carry (#124, G22).
 */
export function resolveTradePnl(
  fill: Pick<PricedFill, "actual_price" | "actual_price_observed">,
  ...candidates: readonly (number | null)[]
): number | null {
  if (!fillPriceIsUsable(fill)) return null;
  for (const candidate of candidates) {
    if (candidate !== null && Number.isFinite(candidate)) return candidate;
  }
  return null;
}

export interface RealizedTradeStats extends RealizedStats {
  /** False when any buy/sell fill has real quantity at an unknown price. */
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

/** +1 for a buy, -1 for a sell, 0 for anything that moves no position. */
function fillDirection(action: string | null | undefined): 1 | -1 | 0 {
  const normalized = (action ?? "").toLowerCase();
  if (normalized === "buy") return 1;
  return normalized === "sell" ? -1 : 0;
}

/**
 * Realized PnL over fills in execution order.
 *
 * A fill with quantity but no usable price still moved the position, so everything realized after
 * it is unknown: `totalPnl` is NaN and `complete` is false, rather than a smaller number that reads
 * as real (#124, review of #143).
 */
export function calculateRealizedTradeStats(
  trades: readonly PricedFill[],
  options: { pipValueRequired: boolean },
): RealizedTradeStats {
  // Only an explicit false skips the stored value: unstated is unknown (#784).
  const pipValueRequired = options?.pipValueRequired !== false;
  const positions = new Map<string, PositionState>();
  const stats: RealizedTradeStats = {
    totalPnl: 0,
    winningTrades: 0,
    losingTrades: 0,
    complete: true,
    unpricedFills: 0,
    pipComplete: true,
    pipValueMissingFills: 0,
  };

  const orderedTrades = [...trades].sort((a, b) => a.execution_time - b.execution_time);
  for (const trade of orderedTrades) {
    const direction = fillDirection(trade.action);
    if (direction === 0) {
      continue;
    }

    // A null or non-numeric size is unknown, not zero: dropping the fill
    // silently would publish a P&L that omits an executed trade while
    // claiming `complete` (G22). Same fail-closed rule as an unpriced fill.
    // (`Number(null)` is 0, so the null case must be checked explicitly.)
    const rawQuantity =
      trade.filled_qty === null ? Number.NaN : Number(trade.filled_qty);
    const quantity = Math.abs(rawQuantity);
    if (quantity === 0) {
      continue;
    }
    if (!Number.isFinite(quantity) || !fillPriceIsUsable(trade)) {
      stats.unpricedFills += 1;
      stats.complete = false;
      continue;
    }

    const symbol = String(trade.symbol || "UNKNOWN").toUpperCase();
    // #784: scale the close by the CLOSING fill's stored pip value. A missing
    // required value does not drop the fill - it still moved the position -
    // it only makes the money it realizes unknown; the walk folds it at scale
    // 1 so the average price stays right for whatever closes next.
    const pipScale = pipValueScale(trade, pipValueRequired);
    const closes = (positions.get(symbol)?.qty ?? 0) * direction < 0;
    const fillStats = applyFillToPosition(
      positions,
      symbol,
      quantity * direction,
      trade.actual_price as number,
      pipScale ?? 1,
    );
    if (pipScale === null && closes) {
      stats.pipValueMissingFills += 1;
      stats.pipComplete = false;
    }
    stats.totalPnl += fillStats.totalPnl;
    stats.winningTrades += fillStats.winningTrades;
    stats.losingTrades += fillStats.losingTrades;
  }

  if (!stats.complete) {
    // Win/loss counts come from the same walk as the PnL: an unpriced fill leaves them as
    // incomplete as the total, never a measured win or loss.
    stats.totalPnl = Number.NaN;
    stats.winningTrades = Number.NaN;
    stats.losingTrades = Number.NaN;
  } else if (!stats.pipComplete) {
    // #784: the money is unknown, but the counts are sign-only and stay.
    stats.totalPnl = Number.NaN;
  }
  return stats;
}
