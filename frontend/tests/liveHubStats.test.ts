import assert from "node:assert/strict";
import test from "node:test";

import type { LiveBalanceRecord, LiveTradeSlippage } from "../src/api/types.ts";
import { buildLiveHubFallbackStats } from "../src/lib/liveHubStats.ts";

function fill(action: string, price: number | null, time: number): LiveTradeSlippage {
  return {
    symbol: "US500",
    action,
    actual_price: price,
    filled_qty: 1,
    pip_value: null,
    execution_time: time,
  } as LiveTradeSlippage;
}

const balances = [{ equity: 100 }, { equity: 110 }] as LiveBalanceRecord[];

test("trades that could not be loaded are unknown, not zero trades or $0 (#784)", () => {
  const stats = buildLiveHubFallbackStats(balances, null, 1, true);

  assert.ok(Number.isNaN(stats.tradesCount));
  assert.ok(Number.isNaN(stats.winRate));
  assert.ok(Number.isNaN(stats.totalPnl));
  for (const key of ["total_trades", "win_rate", "total_pnl"]) {
    assert.match(stats.missingReasons?.[key] ?? "", /could not be loaded/);
  }
  assert.deepEqual(stats.sparkline, [100, 110]);
});

test("a fallback total without a pip value says why it is unknown (#784)", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [fill("buy", 5000, 1), fill("sell", 5010, 2)],
    0,
    true,
  );

  assert.ok(Number.isNaN(stats.totalPnl));
  assert.match(stats.missingReasons?.total_pnl ?? "", /no stored pip value/);
  assert.equal(stats.missingReasons?.total_trades, undefined);
  // The scale cannot flip a win into a loss, so the win rate stays measured.
  assert.ok(Number.isFinite(stats.winRate));
  assert.equal(stats.missingReasons?.win_rate, undefined);
});

test("a fallback total after an unpriced fill says why it is unknown", () => {
  const stats = buildLiveHubFallbackStats(balances, [fill("buy", null, 1)], 0, false);

  assert.match(stats.missingReasons?.total_pnl ?? "", /unknown price/);
  assert.match(stats.missingReasons?.win_rate ?? "", /unknown price/);
});

test("a measurable fallback total carries no missing reason", () => {
  const stats = buildLiveHubFallbackStats(
    balances,
    [fill("buy", 5000, 1), fill("sell", 5010, 2)],
    0,
    false,
  );

  assert.equal(stats.totalPnl, 10);
  assert.deepEqual(stats.missingReasons, {});
});
