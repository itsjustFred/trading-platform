import assert from "node:assert/strict";
import test from "node:test";

import type { LiveTradeSlippage } from "../src/api/types.ts";
import { buildLiveDetailTradeRows } from "../src/lib/liveTradeRows.ts";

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
    pip_value: 1,
    commission: 1,
    signal_timestamp: "2026-01-01T00:00:00Z",
    signal_time: 1767225600,
    execution_timestamp: "2026-01-01T00:00:01Z",
    execution_time: 1767225601,
    broker_order_id: "order-1",
    signal_metadata: {},
    ...overrides,
  };
}

test("Live Detail shows the server realized PnL and ignores signal metadata pnl", () => {
  const [row] = buildLiveDetailTradeRows(
    [
      fill({
        realized_pnl: 12.5,
        realized_pnl_missing_reason: null,
        realized_outcome: "win",
        signal_metadata: { pnl: 9999, pnl_pct: 50 },
      }),
    ],
    false,
  );

  assert.equal(row.pnl, 12.5);
  assert.equal(row.pnlPct, null);
});

test("Live Detail shows an opening fill as an em dash, never 0", () => {
  const [row] = buildLiveDetailTradeRows(
    [fill({ realized_pnl: null, realized_pnl_missing_reason: null })],
    false,
  );

  assert.equal(row.pnl, null);
  assert.equal(row.pnlMissingReason, null);
});

test("Live Detail carries slippage in its own column with the documented sign", () => {
  const [buy, sell] = buildLiveDetailTradeRows(
    [
      fill({ slippage: 0.5, actual_price: 100.5, theoretical_price: 100 }),
      fill({
        execution_id: "exec-2",
        action: "sell",
        slippage: 0.5,
        actual_price: 100.5,
        theoretical_price: 100,
      }),
    ],
    false,
  );

  assert.equal(buy.slippage, -1);
  assert.equal(sell.slippage, 1);
});

test("Live Detail slippage is an em dash when the signal price is missing", () => {
  const [row] = buildLiveDetailTradeRows(
    [fill({ theoretical_price: null, slippage: 0.5 })],
    false,
  );

  assert.equal(row.slippage, null);
});

test("a broker-side close is a closing row with realized PnL and no signal entry/slippage", () => {
  const [row] = buildLiveDetailTradeRows(
    [
      fill({
        action: "sell",
        theoretical_price: 0,
        actual_price: 95,
        slippage: null,
        filled_qty: 10,
        realized_pnl: -50,
        realized_pnl_missing_reason: null,
        realized_outcome: "loss",
        signal_metadata: { broker_side_close: true, broker_close_reason: "alpaca_bracket_stop" },
      }),
    ],
    false,
  );

  assert.equal(row.pnl, -50);
  assert.equal(row.entryPrice, null);
  assert.equal(row.exitPrice, 95);
  assert.equal(row.slippage, null);
  assert.equal(row.exitReason, "alpaca_bracket_stop");
});

test("a missing reason keeps the em dash and carries the reason for the tooltip", () => {
  const [row] = buildLiveDetailTradeRows(
    [
      fill({
        realized_pnl: null,
        realized_pnl_missing_reason: "pip_value",
        realized_outcome: "win",
      }),
    ],
    true,
  );

  assert.equal(row.pnl, null);
  assert.match(row.pnlMissingReason ?? "", /pip value/);
});
