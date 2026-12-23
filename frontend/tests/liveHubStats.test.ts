import assert from "node:assert/strict";
import test from "node:test";

import type { LiveBalanceRecord, LiveTradeSlippage } from "../src/api/types.ts";
import { buildLiveHubFallbackStats } from "../src/lib/liveHubStats.ts";

function fill(overrides: Partial<LiveTradeSlippage> = {}): LiveTradeSlippage {
  return {
    symbol: "US500",
    action: "buy",
    actual_price: 5000,
    theoretical_price: 5000,
    filled_qty: 1,
    pip_value: null,
    execution_time: 1,
    realized_pnl: null,
    realized_pnl_missing_reason: null,
    realized_outcome: null,
    ...overrides,
  } as LiveTradeSlippage;
}

const balances = [{ equity: 100 }, { equity: 110 }] as LiveBalanceRecord[];

test("trades that could not be loaded are unknown, not zero trades or $0 (#784)", () => {
  const stats = buildLiveHubFallbackStats(balances, null, 1);

  assert.ok(Number.isNaN(stats.tradesCount));
  assert.ok(Number.isNaN(stats.winRate));
  assert.ok(Number.isNaN(stats.totalPnl));
  for (const key of ["total_trades", "win_rate", "total_pnl"]) {
    assert.match(stats.missingReasons?.[key] ?? "", /could not be loaded/);
  }
  assert.deepEqual(stats.sparkline, [100, 110]);
});

test("the fallback win rate counts closed round trips, not fills", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [
      fill({ action: "buy", execution_time: 1, realized_pnl: null, realized_outcome: null }),
      fill({
        action: "sell",
        execution_time: 2,
        realized_pnl: 10,
        realized_outcome: "win",
      }),
    ],
    0,
  );

  assert.equal(stats.tradesCount, 1);
  assert.equal(stats.winRate, 100);
  assert.equal(stats.totalPnl, 10);
});

test("the fallback win rate is none when there are no closed round trips", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [fill({ action: "buy", execution_time: 1, realized_pnl: null, realized_outcome: null })],
    0,
  );

  assert.equal(stats.tradesCount, 0);
  assert.ok(Number.isNaN(stats.winRate));
  assert.match(stats.missingReasons?.win_rate ?? "", /no closed round trips/);
});

test("a fallback total without a pip value says why it is unknown (#784)", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [
      fill({ action: "buy", execution_time: 1 }),
      fill({
        action: "sell",
        execution_time: 2,
        realized_pnl: null,
        realized_pnl_missing_reason: "pip_value",
        realized_outcome: "win",
      }),
    ],
    0,
  );

  assert.ok(Number.isNaN(stats.totalPnl));
  assert.match(stats.missingReasons?.total_pnl ?? "", /no stored pip value/);
  assert.equal(stats.missingReasons?.total_trades, undefined);
  // The scale cannot flip a win into a loss, so the win rate stays measured.
  assert.ok(Number.isFinite(stats.winRate));
  assert.equal(stats.winRate, 100);
  assert.equal(stats.missingReasons?.win_rate, undefined);
});

test("a fallback total after an unpriced fill says why it is unknown", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [
      fill({
        action: "buy",
        execution_time: 1,
        realized_pnl: null,
        realized_pnl_missing_reason: "price",
        realized_outcome: null,
      }),
    ],
    0,
  );

  assert.ok(Number.isNaN(stats.tradesCount));
  assert.match(stats.missingReasons?.total_pnl ?? "", /unknown price/);
  assert.match(stats.missingReasons?.win_rate ?? "", /unknown price/);
});

test("a measurable fallback total carries no missing reason", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [
      fill({ action: "buy", execution_time: 1 }),
      fill({
        action: "sell",
        execution_time: 2,
        realized_pnl: 10,
        realized_outcome: "win",
      }),
    ],
    0,
  );

  assert.equal(stats.totalPnl, 10);
  assert.deepEqual(stats.missingReasons, {});
});

test("a breakeven close is not a trade, as on the stats endpoint", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [
      fill({ action: "sell", realized_pnl: 10, realized_outcome: "win" }),
      fill({ action: "sell", realized_pnl: 0, realized_outcome: "breakeven" }),
    ],
    0,
  );

  assert.equal(stats.tradesCount, 1);
  assert.equal(stats.winRate, 100);
});
