import assert from "node:assert/strict";
import test from "node:test";

import type { LiveBalanceRecord } from "../src/api/types.ts";
import { liveEquityCurves } from "../src/lib/liveDetailEquity.ts";

function snapshot(overrides: Partial<LiveBalanceRecord>): LiveBalanceRecord {
  return {
    id: "b",
    account_id: "acct",
    timestamp: "2026-01-01T00:00:00Z",
    time: 1_767_225_600,
    balance: 1000,
    equity: 1010,
    ...overrides,
  };
}

test("liveEquityCurves maps equity and balance per snapshot", () => {
  const curves = liveEquityCurves([
    snapshot({ time: 100, balance: 1000, equity: 1005 }),
    snapshot({ time: 200, balance: 1000, equity: 990 }),
  ]);
  assert.deepEqual(curves.equity, [
    { time: 100, equity: 1005 },
    { time: 200, equity: 990 },
  ]);
  assert.deepEqual(curves.balance, [
    { time: 100, equity: 1000 },
    { time: 200, equity: 1000 },
  ]);
});

test("liveEquityCurves skips an unmeasured equity instead of plotting 0", () => {
  const curves = liveEquityCurves([
    snapshot({ time: 100, equity: Number.NaN, balance: 1000 }),
    snapshot({ time: 200, equity: 990, balance: Number.NaN }),
  ]);
  assert.deepEqual(curves.equity, [{ time: 200, equity: 990 }]);
  assert.deepEqual(curves.balance, [{ time: 100, equity: 1000 }]);
});

test("liveEquityCurves accepts numeric strings and drops non-finite times", () => {
  const curves = liveEquityCurves([
    snapshot({ time: 300, equity: "1,5" as unknown as number, balance: "1200" as unknown as number }),
    snapshot({ time: Number.NaN, equity: 1, balance: 1 }),
  ]);
  assert.deepEqual(curves.equity, []);
  assert.deepEqual(curves.balance, [{ time: 300, equity: 1200 }]);
});
