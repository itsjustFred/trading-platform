import assert from "node:assert/strict";
import test from "node:test";

import type { LiveTradeSlippage } from "../src/api/types.ts";
import { toLiveFillRows } from "../src/lib/liveTradeRows.ts";

function fill(overrides: Partial<LiveTradeSlippage> = {}): LiveTradeSlippage {
  return {
    signal_id: "sig-1",
    execution_id: "exec-1",
    deployment_id: "dep-1",
    account_id: "acct",
    symbol: "EURUSD",
    action: "buy",
    theoretical_price: 1.07023,
    actual_price: 1.07025,
    actual_price_observed: "observed",
    slippage: 0.00002,
    slippage_bps: 0.187,
    filled_qty: 93,
    commission: 4.48,
    exit_reason: null,
    signal_timestamp: "2026-01-01 00:00:00",
    signal_time: 1_767_225_600,
    execution_timestamp: "2026-01-01 00:00:01",
    execution_time: 1_767_225_601,
    broker_order_id: "ord",
    signal_metadata: {},
    ...overrides,
  } as LiveTradeSlippage;
}

test("an entry fill is a signal price and a fill price, not an entry, an exit and a P&L", () => {
  // A live EURUSD entry showed "exit 1.07025, PnL $0.00" while the position was open.
  const [row] = toLiveFillRows([fill()]);

  assert.equal(row.signalPrice, 1.07023);
  assert.equal(row.fillPrice, 1.07025);
  assert.equal(row.size, 93);
  assert.equal(row.commission, 4.48);
  assert.equal(row.time, "2026-01-01 00:00:01");
  assert.equal("pnl" in row, false);
  assert.equal("exitPrice" in row, false);
});

test("slippage is a cost for either side: positive is worse", () => {
  const [buy] = toLiveFillRows([fill({ theoretical_price: 100, actual_price: 100.1 })]);
  const [sell] = toLiveFillRows([
    fill({ action: "sell", theoretical_price: 100, actual_price: 99.9 }),
  ]);
  const [better] = toLiveFillRows([
    fill({ action: "SELL", theoretical_price: 100, actual_price: 100.1 }),
  ]);

  assert.ok(Math.abs((buy.slippageBps ?? 0) - 10) < 1e-6);
  assert.ok(Math.abs((sell.slippageBps ?? 0) - 10) < 1e-6);
  assert.ok(Math.abs((better.slippageBps ?? 0) + 10) < 1e-6);
});

test("an unusable fill price is unknown and has no slippage", () => {
  for (const overrides of [
    { actual_price: 0, actual_price_observed: "sent_bad" },
    { actual_price: -1.1 },
    { actual_price: 1.1005, actual_price_observed: "derived_unavailable" },
    { actual_price: null, actual_price_observed: "absent" },
  ]) {
    const [row] = toLiveFillRows([fill(overrides)]);
    assert.equal(row.fillPrice, null, JSON.stringify(overrides));
    assert.equal(row.slippageBps, null, JSON.stringify(overrides));
  }
});

test("a stored 0.0 signal price is unknown, not a price", () => {
  const [row] = toLiveFillRows([fill({ theoretical_price: 0 })]);

  assert.equal(row.signalPrice, null);
  assert.equal(row.slippageBps, null);
});

test("an unstated size or fee stays unknown", () => {
  const [row] = toLiveFillRows([fill({ filled_qty: null, commission: null })]);

  assert.equal(row.size, null);
  assert.equal(row.commission, null);
});

test("the reason comes from the row, then the signal, and an empty one is null", () => {
  assert.equal(toLiveFillRows([fill({ exit_reason: "tp" })])[0].reason, "tp");
  assert.equal(
    toLiveFillRows([fill({ exit_reason: "", signal_metadata: { exit_reason: "sl" } })])[0].reason,
    "sl",
  );
  assert.equal(toLiveFillRows([fill({ exit_reason: "" })])[0].reason, null);
});
