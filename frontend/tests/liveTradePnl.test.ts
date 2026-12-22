import assert from "node:assert/strict";
import test from "node:test";

import type { LiveTradeSlippage } from "../src/api/types.ts";
import {
  fillRealizedPnl,
  fillSlippagePnl,
  pnlUnknownReasonLabel,
  summarizeFillRealizedPnl,
} from "../src/lib/livePositionMath.ts";

function fill(overrides: Partial<LiveTradeSlippage> = {}): LiveTradeSlippage {
  return {
    signal_id: "sig-1",
    execution_id: "exec-1",
    deployment_id: "dep-1",
    account_id: "acct-1",
    symbol: "EURUSD",
    action: "buy",
    theoretical_price: 100,
    actual_price: 100.5,
    slippage: 0.5,
    slippage_bps: 50,
    filled_qty: 2,
    commission: 0,
    signal_timestamp: "2026-01-01T00:00:00Z",
    signal_time: 1767225600,
    execution_timestamp: "2026-01-01T00:00:01Z",
    execution_time: 1767225601,
    broker_order_id: "order-1",
    signal_metadata: {},
    ...overrides,
  };
}

test("an opening fill has no realized PnL and no unknown reason", () => {
  const result = fillRealizedPnl({
    realized_pnl: null,
    realized_pnl_missing_reason: null,
  });

  assert.deepEqual(result, { pnl: null, unknownReason: null });
});

test("a closing fill uses the server's realized PnL", () => {
  const result = fillRealizedPnl({
    realized_pnl: 12.5,
    realized_pnl_missing_reason: null,
  });

  assert.deepEqual(result, { pnl: 12.5, unknownReason: null });
});

test("a missing reason makes the realized PnL unknown, never a guessed number", () => {
  for (const reason of ["price", "pip_value"] as const) {
    assert.deepEqual(
      fillRealizedPnl({ realized_pnl: 99, realized_pnl_missing_reason: reason }),
      { pnl: null, unknownReason: reason },
    );
  }
});

test("pnlUnknownReasonLabel names the missing leg", () => {
  assert.equal(pnlUnknownReasonLabel("price"), "fill price");
  assert.equal(pnlUnknownReasonLabel("pip_value"), "pip value");
  assert.equal(pnlUnknownReasonLabel("position"), "position of the fill");
});

test("slippage is money in our favour: positive better than the signal price", () => {
  // Buy filled above the signal price is a cost: -(100.5 - 100) * 2 = -1.
  assert.equal(fillSlippagePnl(fill(), false), -1);
  // Sell filled above the signal price is a gain: +0.5 * 2 = +1.
  assert.equal(
    fillSlippagePnl(fill({ action: "sell", actual_price: 100.5, slippage: 0.5 }), false),
    1,
  );
});

test("slippage is an em dash when the signal price is missing", () => {
  for (const theoretical_price of [null, 0, -1, Number.NaN]) {
    assert.equal(
      fillSlippagePnl(fill({ theoretical_price, slippage: 0.5 }), false),
      null,
    );
  }
});

test("slippage is unknown without a required pip value", () => {
  assert.equal(
    fillSlippagePnl(fill({ pip_value: null }), true),
    null,
  );
  assert.equal(
    fillSlippagePnl(fill({ pip_value: 1000 }), true),
    -1000,
  );
});

test("summarizing fills counts closed round trips and keeps unknown money unknown", () => {
  const summary = summarizeFillRealizedPnl([
    fill({ realized_pnl: null, realized_pnl_missing_reason: null, realized_outcome: null }),
    fill({
      execution_id: "exec-2",
      realized_pnl: 10,
      realized_pnl_missing_reason: null,
      realized_outcome: "win",
    }),
    fill({
      execution_id: "exec-3",
      realized_pnl: null,
      realized_pnl_missing_reason: "pip_value",
      realized_outcome: "loss",
    }),
  ]);

  assert.equal(summary.complete, true);
  assert.equal(summary.pipComplete, false);
  assert.equal(summary.winningTrades, 1);
  assert.equal(summary.losingTrades, 1);
  assert.ok(Number.isNaN(summary.totalPnl));
});

test("a missing price makes the fallback win/loss counts unknown", () => {
  const summary = summarizeFillRealizedPnl([
    fill({
      realized_pnl: null,
      realized_pnl_missing_reason: "price",
      realized_outcome: null,
    }),
  ]);

  assert.equal(summary.complete, false);
  assert.equal(summary.unknownFills, 1);
  assert.ok(Number.isNaN(summary.totalPnl));
  assert.ok(Number.isNaN(summary.winningTrades));
  assert.ok(Number.isNaN(summary.losingTrades));
});

test("a fill of an unknown position makes total and counts unknown", () => {
  const summary = summarizeFillRealizedPnl([
    { realized_pnl: 10, realized_pnl_missing_reason: null, realized_outcome: "win" },
    { realized_pnl: null, realized_pnl_missing_reason: "position", realized_outcome: null },
  ]);

  assert.equal(summary.complete, false);
  assert.equal(summary.unknownFills, 1);
  assert.ok(Number.isNaN(summary.totalPnl));
  assert.ok(Number.isNaN(summary.winningTrades));
});
