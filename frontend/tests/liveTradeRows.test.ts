import assert from "node:assert/strict";
import test from "node:test";

import type { LiveTradeSlippage } from "../src/api/types.ts";
import { toDetailTradeRows } from "../src/lib/liveTradeRows.ts";

function fill(overrides: Partial<LiveTradeSlippage>): LiveTradeSlippage {
  return {
    signal_id: "sig-1",
    execution_id: "exec-1",
    deployment_id: "dep-1",
    account_id: "acct",
    symbol: "EURUSD",
    action: "BUY",
    theoretical_price: 1.1,
    actual_price: 1.1005,
    actual_price_observed: "observed",
    slippage: 0.0005,
    slippage_bps: 4.5,
    filled_qty: 1,
    commission: 0.5,
    position_size: null,
    exit_reason: "tp",
    signal_timestamp: "2026-01-01 00:00:00",
    signal_time: 1_767_225_600,
    execution_timestamp: "2026-01-01 00:00:01",
    execution_time: 1_767_225_601,
    broker_order_id: "ord",
    signal_metadata: {},
    ...overrides,
  } as LiveTradeSlippage;
}

test("toDetailTradeRows keeps a stated size and reports the fee", () => {
  const [row] = toDetailTradeRows([fill({ position_size: 2, filled_qty: 1 })]);
  assert.equal(row.size, 2);
  assert.equal(row.commission, 0.5);
  assert.equal(row.side, "BUY");
  assert.equal(row.exitReason, "tp");
  assert.equal(row.time, "2026-01-01 00:00:01");
});

test("toDetailTradeRows gives an unknown fee null, not 0", () => {
  const [row] = toDetailTradeRows([fill({ commission: null })]);
  assert.equal(row.commission, null);
});

test("toDetailTradeRows leaves pnl unknown when the fill price is unusable", () => {
  const [row] = toDetailTradeRows([
    fill({ actual_price: null, actual_price_observed: "absent", signal_metadata: { pnl: 42 } }),
  ]);
  assert.equal(row.pnl, null);
  assert.equal(row.pnlPct, null);
});

test("toDetailTradeRows leaves pnl unknown when the entry price is not a price", () => {
  const [row] = toDetailTradeRows([
    fill({ theoretical_price: 0, signal_metadata: { pnl: 42, pnl_pct: 1.5 } }),
  ]);
  assert.equal(row.pnl, null);
  assert.equal(row.pnlPct, null);
});

test("toDetailTradeRows leaves pnl unknown when the fill size is unstated", () => {
  const [row] = toDetailTradeRows([fill({ filled_qty: null, signal_metadata: { pnl: 42 } })]);
  assert.equal(row.pnl, null);
});

test("toDetailTradeRows uses the metadata pnl for a usable priced fill", () => {
  const [row] = toDetailTradeRows([
    fill({ signal_metadata: { pnl: 12.5, pnl_pct: 1.2, duration: "3 bars" } }),
  ]);
  assert.equal(row.pnl, 12.5);
  assert.equal(row.pnlPct, 1.2);
  assert.equal(row.duration, "3 bars");
});

test("toDetailTradeRows maps an empty exit reason to null", () => {
  const [row] = toDetailTradeRows([fill({ exit_reason: "", signal_metadata: {} })]);
  assert.equal(row.exitReason, null);
});
