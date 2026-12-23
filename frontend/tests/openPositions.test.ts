import assert from "node:assert/strict";
import test from "node:test";

import { openPositionsSummary } from "../src/lib/openPositions.ts";

const position = (unrealized_pnl: number | null) => ({
  symbol: "EURUSD",
  qty: 1,
  entry_price: 1,
  current_price: 1,
  unrealized_pnl,
});

test("positions the backend did not return are unknown, not an empty book", () => {
  // cTrader accounts get a 400 here; the viewer showed "Open positions 0".
  const summary = openPositionsSummary(undefined);

  assert.equal(summary.count, null);
  assert.equal(summary.unrealizedPnl, null);
  assert.match(summary.missingReason ?? "", /not available/);
});

test("a returned empty book is a measured zero", () => {
  assert.deepEqual(openPositionsSummary([]), { count: 0, unrealizedPnl: 0, missingReason: null });
});

test("one unstated unrealized P&L makes the sum unknown but not the count", () => {
  assert.deepEqual(openPositionsSummary([position(5), position(-2)]), {
    count: 2,
    unrealizedPnl: 3,
    missingReason: null,
  });

  const partial = openPositionsSummary([position(5), position(null)]);
  assert.equal(partial.count, 2);
  assert.equal(partial.unrealizedPnl, null);
  assert.match(partial.missingReason ?? "", /^1 open position/);
});
