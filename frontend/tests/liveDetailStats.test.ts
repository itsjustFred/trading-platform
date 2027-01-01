import assert from "node:assert/strict";
import test from "node:test";

import type {
  LiveAccountStats,
  LiveBalanceRecord,
  LiveTradeSlippage,
} from "../src/api/types.ts";
import {
  buildFallbackLiveDetailStats,
  needsBalanceHistory,
  normalizeLiveDetailStats,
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
  overrides: Partial<LiveTradeSlippage> = {},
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
    realized_pnl: null,
    realized_pnl_missing_reason: null,
    realized_outcome: null,
    ...overrides,
  };
}

function closedRoundTrip(): LiveTradeSlippage[] {
  return [
    fill("1", "BUY", 1, 1.1),
    fill("2", "SELL", 1, 1.2, {
      realized_pnl: 0.1,
      realized_outcome: "win",
    }),
  ];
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
    []);
  assert.equal(withBalances.currentBalance, 9000);
  assert.equal(withBalances.currentEquity, 9100);

  const noBalances = normalizeLiveDetailStats(
    statsPayload({ current_balance: null, current_equity: null }),
    [],
    []);
  assert.equal(noBalances.currentBalance, null);
  assert.equal(noBalances.currentEquity, null);
});

test("buildFallbackLiveDetailStats never invents a zero balance", () => {
  const empty = buildFallbackLiveDetailStats([], []);
  assert.equal(empty.currentBalance, null);
  assert.equal(empty.currentEquity, null);

  const withBalances = buildFallbackLiveDetailStats(
    [balanceRecord(5000, 5050)],
    closedRoundTrip());
  assert.equal(withBalances.currentBalance, 5000);
  assert.equal(withBalances.currentEquity, 5050);
});

test("buildFallbackLiveDetailStats marks net pnl unknown without commissions", () => {
  const stats = buildFallbackLiveDetailStats([], closedRoundTrip());

  assert.equal(stats.netPnl.value, null);
  assert.match(stats.netPnl.missingReason ?? "", /commission/);
});

test("the fallback win rate counts closed round trips, not fills", () => {
  const stats = buildFallbackLiveDetailStats([], closedRoundTrip());

  assert.equal(stats.totalTrades.value, 1);
  assert.equal(stats.winningTrades.value, 1);
  assert.equal(stats.losingTrades.value, 0);
  assert.equal(stats.winRate.value, 100);
  assert.equal(stats.totalPnl.value, 0.1);
});

test("the fallback win rate is none when there are no closed round trips", () => {
  const stats = buildFallbackLiveDetailStats([], [fill("1", "BUY", 1, 1.1)]);

  assert.equal(stats.totalTrades.value, 0);
  assert.equal(stats.winRate.value, null);
  assert.match(stats.winRate.missingReason ?? "", /no closed round trips/);
});

test("a fallback closing fill without a pip value keeps the win rate and marks PnL unknown (#784)", () => {
  const stats = buildFallbackLiveDetailStats(
    [],
    [
      fill("1", "BUY", 1, 1.1),
      fill("2", "SELL", 1, 1.2, {
        realized_pnl: null,
        realized_pnl_missing_reason: "pip_value",
        realized_outcome: "win",
      }),
    ],
  );

  assert.equal(stats.totalPnl.value, null);
  assert.match(stats.totalPnl.missingReason ?? "", /pip value/);
  assert.equal(stats.winRate.value, 100);
  assert.equal(stats.totalTrades.value, 1);
});

test("the balance history is needed only when the server left a figure open", () => {
  assert.equal(needsBalanceHistory(null), true);
  assert.equal(needsBalanceHistory(statsPayload({ current_balance: 1, current_equity: 0 })), false);
  assert.equal(needsBalanceHistory(statsPayload({ current_balance: null, current_equity: 1 })), true);
  assert.equal(needsBalanceHistory(statsPayload({ current_balance: 1, current_equity: null })), true);
});

test("a figure the server stated does not depend on the balance history", () => {
  const stats = statsPayload({ current_balance: 900, current_equity: 910 });
  const history = [{ balance: 1000, equity: 1000 }, { balance: 500, equity: 400 }];
  assert.deepEqual(
    normalizeLiveDetailStats(stats, [], []),
    normalizeLiveDetailStats(stats, history, []),
  );
});
