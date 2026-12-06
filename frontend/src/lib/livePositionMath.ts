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
    const realizedPnl = (price - currentAvg) * closedQty * sideSign;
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
  execution_time: number;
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
}

/**
 * Realized PnL over fills in execution order.
 *
 * A fill with quantity but no usable price still moved the position, so everything realized after
 * it is unknown: `totalPnl` is NaN and `complete` is false, rather than a smaller number that reads
 * as real (#124, review of #143).
 */
export function calculateRealizedTradeStats(trades: readonly PricedFill[]): RealizedTradeStats {
  const positions = new Map<string, PositionState>();
  const stats: RealizedTradeStats = {
    totalPnl: 0,
    winningTrades: 0,
    losingTrades: 0,
    complete: true,
    unpricedFills: 0,
  };

  const orderedTrades = [...trades].sort((a, b) => a.execution_time - b.execution_time);
  for (const trade of orderedTrades) {
    const action = String(trade.action || "").toLowerCase();
    let direction = 0;
    if (action === "buy") {
      direction = 1;
    } else if (action === "sell") {
      direction = -1;
    }
    if (direction === 0) {
      continue;
    }

    // A null or non-numeric size is unknown, not zero: dropping the fill
    // silently would publish a P&L that omits an executed trade while
    // claiming `complete` (G22). Same fail-closed rule as an unpriced fill.
    // (`Number(null)` is 0, so the null case must be checked explicitly.)
    const rawQuantity =
      trade.filled_qty === null ? Number.NaN : Number(trade.filled_qty);
    if (!Number.isFinite(rawQuantity)) {
      stats.unpricedFills += 1;
      stats.complete = false;
      continue;
    }
    const quantity = Math.abs(rawQuantity);
    if (quantity <= 0) {
      continue;
    }
    if (!fillPriceIsUsable(trade)) {
      stats.unpricedFills += 1;
      stats.complete = false;
      continue;
    }

    const symbol = String(trade.symbol || "UNKNOWN").toUpperCase();
    const fillStats = applyFillToPosition(
      positions,
      symbol,
      quantity * direction,
      trade.actual_price as number,
    );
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
  }
  return stats;
}
