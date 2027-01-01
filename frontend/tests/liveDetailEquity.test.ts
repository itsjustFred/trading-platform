import assert from "node:assert/strict";
import test from "node:test";

import type { LiveBalanceRecord } from "../src/api/types.ts";
import { extendBalanceHistory, liveEquityCurves } from "../src/lib/liveDetailEquity.ts";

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

const answer = (continues: boolean, time: number[], cursor: string) => ({
  account_id: "acct",
  continues,
  cursor,
  time,
  balance: time.map((value) => value + 0.5),
  equity: time.map(() => null),
});

test("a balance history grows by the new snapshots only", () => {
  const first = extendBalanceHistory(undefined, answer(false, [1, 2], "2|b"));
  const second = extendBalanceHistory(first, answer(true, [3], "3|c"));

  assert.equal(second.cursor, "3|c");
  assert.deepEqual(second.points, [
    { time: 1, balance: 1.5, equity: null },
    { time: 2, balance: 2.5, equity: null },
    { time: 3, balance: 3.5, equity: null },
  ]);
  assert.equal(first.points.length, 2);
});

test("a read without a new snapshot keeps the history object, so the chart stays", () => {
  const known = extendBalanceHistory(undefined, answer(false, [1, 2], "2|b"));
  assert.equal(extendBalanceHistory(known, answer(true, [], "2|b")), known);
});

test("a whole history replaces the known one", () => {
  const known = extendBalanceHistory(undefined, answer(false, [1, 2], "2|b"));
  const replaced = extendBalanceHistory(known, answer(false, [2], "1|b"));
  assert.deepEqual(replaced.points.map((point) => point.time), [2]);
  assert.equal(replaced.cursor, "1|b");
});
