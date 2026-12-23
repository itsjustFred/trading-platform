import assert from "node:assert/strict";
import test from "node:test";

import { positionPnlPercent } from "../src/lib/liveViewerTrades.ts";

test("positionPnlPercent prices a fully stated position", () => {
  const pct = positionPnlPercent({
    symbol: "EURUSD",
    qty: 2,
    entry_price: 1.1,
    current_price: 1.101,
    unrealized_pnl: 0.002,
  });

  // 0.002 / (1.1 * 2) * 100
  assert.ok(pct !== null);
  assert.ok(Math.abs(pct - (0.002 / 2.2) * 100) < 1e-9);
});

test("positionPnlPercent is unknown, not 0%, when entry or size is unstated", () => {
  // The payload folds a missing entry_price/qty to 0.0; a broker that leaves
  // them out must not read as a measured flat position (G22).
  for (const position of [
    { symbol: "EURUSD", qty: 2, entry_price: 0, current_price: 1.1, unrealized_pnl: 0.002 },
    { symbol: "EURUSD", qty: 0, entry_price: 1.1, current_price: 1.1, unrealized_pnl: 0.002 },
    { symbol: "EURUSD", qty: 2, entry_price: 1.1, current_price: 1.1, unrealized_pnl: null },
  ]) {
    assert.equal(positionPnlPercent(position), null);
  }
});
