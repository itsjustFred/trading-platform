import assert from "node:assert/strict";
import test from "node:test";

import type {
  LiveAccountStats,
  LiveBalanceRecord,
  LiveTradeSlippage,
} from "../src/api/types.ts";
import {
  buildFallbackLiveDetailStats,
  normalizeLiveDetailStats,
  withoutUnpricedPnl,
} from "../src/lib/liveDetailStats.ts";

function statsPayload(
  overrides: Partial<LiveAccountStats> = {},
): LiveAccountStats {
  return {
    account_id: "acct-1",
    total_trades: 2,
    winning_trades: 1,
    losing_trades: 1,
    win_rate: 50,
    total_pnl: 120,
    pnl_complete: true,
    net_pnl: 118,
    net_pnl_complete: true,
    current_balance: 10120,
    current_equity: 10130,
    max_drawdown: 50,
    max_drawdown_pct: 2.5,
    ...overrides,
  };
}

function balanceRecord(balance: number, equity: number): LiveBalanceRecord {
  return {
    id: "b1",
    account_id: "acct-1",
    timestamp: "2026-01-01T00:00:00Z",
    time: 1,
    balance,
    equity,
  };
}

function fill(
  id: string,
  action: "BUY" | "SELL",
  qty: number,
  price: number,
): LiveTradeSlippage {
  return {
    signal_id: `s-${id}`,
    execution_id: `e-${id}`,
    deployment_id: "d1",
    account_id: "acct-1",
    symbol: "EURUSD",
    action,
    theoretical_price: price,
    actual_price: price,
    slippage: 0,
    slippage_bps: 0,
    filled_qty: qty,
    commission: 1,
    signal_timestamp: "2026-01-01T00:00:00Z",
    signal_time: 1,
    execution_timestamp: "2026-01-01T00:01:00Z",
    execution_time: Number(id),
    broker_order_id: `bo-${id}`,
    signal_metadata: {},
  };
}

function closedRoundTrip(): LiveTradeSlippage[] {
  return [fill("1", "BUY", 1, 1.1), fill("2", "SELL", 1, 1.2)];
}

test("normalizeLiveDetailStats keeps measured balance and equity", () => {
  const stats = normalizeLiveDetailStats(statsPayload(), [], []);

  assert.equal(stats.currentBalance, 10120);
  assert.equal(stats.currentEquity, 10130);
});

test("normalizeLiveDetailStats falls back to balances, null when none", () => {
  const withBalances = normalizeLiveDetailStats(
    statsPayload({ current_balance: null, current_equity: null }),
    [balanceRecord(9000, 9100)],
    [],
  );
  assert.equal(withBalances.currentBalance, 9000);
  assert.equal(withBalances.currentEquity, 9100);

  const noBalances = normalizeLiveDetailStats(
    statsPayload({ current_balance: null, current_equity: null }),
    [],
    [],
  );
  assert.equal(noBalances.currentBalance, null);
  assert.equal(noBalances.currentEquity, null);
});

test("buildFallbackLiveDetailStats never invents a zero balance", () => {
  const empty = buildFallbackLiveDetailStats([], []);
  assert.equal(empty.currentBalance, null);
  assert.equal(empty.currentEquity, null);

  const withBalances = buildFallbackLiveDetailStats(
    [balanceRecord(5000, 5050)],
    closedRoundTrip(),
  );
  assert.equal(withBalances.currentBalance, 5000);
  assert.equal(withBalances.currentEquity, 5050);
});

test("buildFallbackLiveDetailStats marks net pnl unknown without commissions", () => {
  const stats = buildFallbackLiveDetailStats([], closedRoundTrip());

  assert.equal(stats.netPnl.value, null);
  assert.match(stats.netPnl.missingReason ?? "", /commission/);
});

test("an unpriced account loses gross and net P&L but keeps its counts", () => {
  const stats = buildFallbackLiveDetailStats([], closedRoundTrip());
  assert.notEqual(stats.totalPnl.value, null);

  const gated = withoutUnpricedPnl(stats, "no contract size");
  assert.equal(gated.totalPnl.value, null);
  assert.equal(gated.totalPnl.missingReason, "no contract size");
  assert.equal(gated.netPnl.missingReason, "no contract size");
  assert.deepEqual(gated.totalTrades, stats.totalTrades);
  assert.equal(withoutUnpricedPnl(stats, null), stats);
});
