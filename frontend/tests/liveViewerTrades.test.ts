import assert from "node:assert/strict";
import test from "node:test";

import type { LiveTradeSlippage } from "../src/api/types.ts";
import {
  closedTradePnlSummary,
  positionPnlPercent,
  toTradeHistoryRows,
} from "../src/lib/liveViewerTrades.ts";

function fill(overrides: Partial<LiveTradeSlippage> = {}): LiveTradeSlippage {
  return {
    signal_id: "sig-1",
    execution_id: "exec-1",
    deployment_id: "dep-1",
    account_id: "acct-1",
    symbol: "EURUSD",
    action: "buy",
    theoretical_price: 1.1,
    actual_price: 1.1005,
    slippage: 0.0005,
    slippage_bps: 4.5,
    filled_qty: 2,
    commission: 1.0,
    signal_timestamp: "2026-01-01T00:00:00Z",
    signal_time: 1767225600,
    execution_timestamp: "2026-01-01T00:00:01Z",
    execution_time: 1767225601,
    broker_order_id: "order-1",
    signal_metadata: {},
    ...overrides,
  };
}

test("a usable fill prices its P&L from entry to exit", () => {
  const [row] = toTradeHistoryRows([fill()], false);

  // (1.1005 - 1.1) * 2 * +1 for a buy
  assert.ok(row.pnl !== null);
  assert.ok(Math.abs(row.pnl - 0.001) < 1e-9);
});

test("a stored 0.0 exit price is not a price: pnl stays unknown", () => {
  // shared/models.py records an unpriced fill at 0.0; it must not become a
  // fabricated (0 - entry) * qty loss in the header totals (G22).
  const [row] = toTradeHistoryRows([
    fill({ actual_price: 0.0, actual_price_observed: "sent_bad" }),
  ], false);

  assert.equal(row.pnl, null);
  assert.equal(row.pnlUnknownLeg, "exit");
});

test("a stored 0.0 entry price is not a price either", () => {
  // Broker-side closes store theoretical_price=0.0; pricing the fill from
  // it would fabricate a notional-scale P&L in the header totals (G22).
  const [row] = toTradeHistoryRows([
    fill({ theoretical_price: 0.0, actual_price_observed: "sent_bad" }),
  ], false);

  assert.equal(row.pnl, null);
  assert.equal(row.pnlUnknownLeg, "entry");
  // The unusable entry price is not displayed as a measured 0 either.
  assert.equal(row.entry, null);
});

test("a negative or rejected-verdict price stays unknown too", () => {
  for (const overrides of [
    { actual_price: -1.1 },
    { actual_price: 1.1005, actual_price_observed: "derived_unavailable" },
    { actual_price: null },
  ] as const) {
    const [row] = toTradeHistoryRows([fill(overrides)], false);
    assert.equal(row.pnl, null, JSON.stringify(overrides));
  }
});

test("one unknown closed trade makes the header total unknown, not smaller", () => {
  const rows = toTradeHistoryRows([
    fill(),
    fill({
      execution_id: "exec-2",
      signal_id: "sig-2",
      actual_price: 0.0,
      actual_price_observed: "sent_bad",
    }),
  ], false);

  const summary = closedTradePnlSummary(rows);

  assert.equal(summary.unknownCount, 1);
  assert.equal(summary.total, null);
  assert.deepEqual(summary.unknownLegs, ["exit"]);
});

test("all-known closed trades still sum to a measured total", () => {
  const rows = toTradeHistoryRows([fill(), fill({ execution_id: "exec-2" })], false);

  const summary = closedTradePnlSummary(rows);

  assert.equal(summary.unknownCount, 0);
  assert.ok(summary.total !== null);
  assert.ok(Math.abs(summary.total - 0.002) < 1e-9);
});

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

test("an unstated fill size makes P&L unknown and size renders null", () => {
  const [row] = toTradeHistoryRows([fill({ filled_qty: null })], false);

  assert.equal(row.size, null);
  assert.equal(row.pnl, null);
  assert.equal(row.pnlUnknownLeg, "size");
});

test("an unstated pip value requirement leaves a row's P&L unknown (#784)", () => {
  const rows = toTradeHistoryRows as unknown as (
    ...args: unknown[]
  ) => ReturnType<typeof toTradeHistoryRows>;
  const [row] = rows([fill()]);

  assert.equal(row.pnl, null);
});
