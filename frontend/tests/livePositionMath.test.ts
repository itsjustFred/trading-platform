import assert from "node:assert/strict";
import test from "node:test";

import {
  applyFillToPosition,
  calculateRealizedTradeStats,
  fillPriceIsUsable,
  resolveTradePnl,
  slippagePnl,
} from "../src/lib/livePositionMath.ts";
import type { PositionState } from "../src/lib/livePositionMath.ts";

const emptyPositions = () => new Map<string, PositionState>();
const noStats = { totalPnl: 0, winningTrades: 0, losingTrades: 0 };

test("an opening fill records the position and realizes nothing", () => {
  const positions = emptyPositions();

  const stats = applyFillToPosition(positions, "EURUSD", 2, 1.1);

  assert.deepEqual(stats, noStats);
  assert.deepEqual(positions.get("EURUSD"), { qty: 2, avg: 1.1 });
});

test("adding to a position averages the entry price", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", 2, 100);
  applyFillToPosition(positions, "EURUSD", 2, 110);

  // 2 @ 100 + 2 @ 110 -> 4 @ 105, no realized PnL on an increasing position.
  assert.deepEqual(positions.get("EURUSD"), { qty: 4, avg: 105 });
});

test("closing a long realizes the price move as a win", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", 1, 100);
  const stats = applyFillToPosition(positions, "EURUSD", -1, 110);

  assert.equal(stats.totalPnl, 10);
  assert.equal(stats.winningTrades, 1);
  assert.equal(stats.losingTrades, 0);
  assert.deepEqual(positions.get("EURUSD"), { qty: 0, avg: 0 });
});

test("closing a short realizes the inverted price move", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", -1, 110);
  const stats = applyFillToPosition(positions, "EURUSD", 1, 100);

  // Short from 110 covered at 100 is +10.
  assert.equal(stats.totalPnl, 10);
  assert.equal(stats.winningTrades, 1);
});

test("a losing close is counted as a loss, not a win", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", 1, 100);
  const stats = applyFillToPosition(positions, "EURUSD", -1, 90);

  assert.equal(stats.totalPnl, -10);
  assert.equal(stats.winningTrades, 0);
  assert.equal(stats.losingTrades, 1);
});

test("a breakeven close counts as neither a win nor a loss", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", 1, 100);
  const stats = applyFillToPosition(positions, "EURUSD", -1, 100);

  assert.equal(stats.totalPnl, 0);
  assert.equal(stats.winningTrades, 0);
  assert.equal(stats.losingTrades, 0);
});

test("reversing through zero realizes the closed part and re-bases the average", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", 1, 100);
  // Sell 3: closes the long at +10, then opens a short of 2 at the fill price.
  const stats = applyFillToPosition(positions, "EURUSD", -3, 110);

  assert.equal(stats.totalPnl, 10);
  assert.deepEqual(positions.get("EURUSD"), { qty: -2, avg: 110 });
});

test("an oversized close only realizes the closed quantity", () => {
  const positions = emptyPositions();

  applyFillToPosition(positions, "EURUSD", -1, 110);
  // Buy 3 against a short of 1: only 1 unit closes, at +10, leaving a long 2.
  const stats = applyFillToPosition(positions, "EURUSD", 3, 100);

  assert.equal(stats.totalPnl, 10);
  assert.equal(stats.winningTrades, 1);
  assert.deepEqual(positions.get("EURUSD"), { qty: 2, avg: 100 });
});

// Review of #143: a fill whose price the broker did not state (stored as 0.0, `sent_bad`,
// `absent` or `derived_unavailable`, served as `actual_price: null`) is real quantity at an
// unknown price. Realized PnL that skips it is not a smaller number, it is an unknown one.

const trade = (
  action: string,
  price: number | null,
  qty: number,
  time: number,
  observed: string | null = "observed",
) => ({
  action,
  symbol: "AAPL",
  actual_price: price,
  actual_price_observed: observed,
  filled_qty: qty,
  execution_time: time,
});

test("realized stats over fully priced fills are complete", () => {
  const stats = calculateRealizedTradeStats([
    trade("buy", 100, 1, 1),
    trade("sell", 110, 1, 2, "derived"),
  ], { pipValueRequired: false });

  assert.equal(stats.complete, true);
  assert.equal(stats.unpricedFills, 0);
  assert.equal(stats.totalPnl, 10);
  assert.equal(stats.winningTrades, 1);
});

for (const [label, unpriced] of [
  ["a null price", trade("sell", null, 1, 2, "sent_bad")],
  ["a zero price", trade("sell", 0, 1, 2, null)],
  ["a derived_unavailable verdict", trade("sell", 0, 1, 2, "derived_unavailable")],
  ["an absent verdict on a positive number", trade("sell", 105, 1, 2, "absent")],
] as const) {
  test(`realized PnL is unknown, not smaller, with ${label}`, () => {
    const stats = calculateRealizedTradeStats([trade("buy", 100, 1, 1), unpriced], { pipValueRequired: false });

    assert.equal(stats.complete, false);
    assert.equal(stats.unpricedFills, 1);
    assert.ok(Number.isNaN(stats.totalPnl));
  });
}

test("fillPriceIsUsable accepts observed, derived and unlabelled legacy prices", () => {
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "observed")), true);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "derived")), true);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, null)), true);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "sent_bad")), false);
  assert.equal(fillPriceIsUsable(trade("buy", Number.NaN, 1, 1, "observed")), false);
});

test("fillPriceIsUsable rejects a verdict it does not know", () => {
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "observd")), false);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "")), false);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "something_new")), false);
});

test("resolveTradePnl takes the first finite candidate for a priced fill", () => {
  const fill = trade("sell", 110, 1, 2);
  assert.equal(resolveTradePnl(fill, Number.NaN, 42.5, 7), 42.5);
  assert.equal(resolveTradePnl(fill, null, null), null);
});

test("resolveTradePnl refuses a PnL for an unusable price even with metadata", () => {
  // A sent_bad fill stored at 0.0 passes a bare `!== null` check but is not a
  // price: signal_metadata.pnl must not resurrect a number for it (G22).
  for (const fill of [
    trade("sell", null, 1, 2, "sent_bad"),
    trade("sell", 0, 1, 2, "observed"),
    trade("sell", -5, 1, 2, null),
    trade("sell", 110, 1, 2, "absent"),
  ]) {
    assert.equal(resolveTradePnl(fill, 12.5, -3.25), null);
  }
});

test("win and loss counts are unknown, not measured, once a fill is unpriced", () => {
  const stats = calculateRealizedTradeStats([
    trade("buy", 100, 1, 1),
    trade("sell", null, 1, 2, "sent_bad"),
    trade("buy", 100, 1, 3),
    trade("sell", 110, 1, 4),
  ], { pipValueRequired: false });

  assert.equal(stats.complete, false);
  assert.ok(Number.isNaN(stats.totalPnl));
  assert.ok(Number.isNaN(stats.winningTrades));
  assert.ok(Number.isNaN(stats.losingTrades));
});

test("a fill with an unstated size fails the walk closed, not silently", () => {
  const stats = calculateRealizedTradeStats([
    { ...trade("buy", 100, 1, 1), filled_qty: null },
  ], { pipValueRequired: false });

  assert.equal(stats.complete, false);
  assert.equal(stats.unpricedFills, 1);
});

test("slippagePnl scales the fill's slippage into account money (#784)", () => {
  const fill = { action: "buy", slippage: 0.001, filled_qty: 2, pip_value: 1000 };
  assert.equal(slippagePnl(fill, true), -2);
  assert.equal(slippagePnl({ ...fill, action: "SELL" }, true), 2);
});

test("slippagePnl is unknown, not scaled by 1, without a required pip value (#784)", () => {
  const fill = { action: "buy", slippage: 0.001, filled_qty: 2, pip_value: null };
  assert.equal(slippagePnl(fill, true), null);
  assert.equal(slippagePnl(fill, false), -0.002);
  assert.equal(slippagePnl({ ...fill, slippage: null }, false), null);
});

test("the realized walk treats an unstated pip value requirement as required (#784)", () => {
  const walk = calculateRealizedTradeStats as unknown as (
    ...args: unknown[]
  ) => ReturnType<typeof calculateRealizedTradeStats>;
  const stats = walk([
    { symbol: "US500", action: "buy", actual_price: 5000, filled_qty: 1, execution_time: 1 },
    { symbol: "US500", action: "sell", actual_price: 5010, filled_qty: 1, execution_time: 2 },
  ]);

  assert.equal(stats.pipComplete, false);
  assert.ok(Number.isNaN(stats.totalPnl));
});
