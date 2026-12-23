import assert from "node:assert/strict";
import test from "node:test";

import { sparklineSeries } from "../src/lib/sparkline.ts";

test("a balance history longer than the call stack still yields a sparkline", () => {
  // A live cTrader account carried 139k balance points; Math.min(...points)
  // threw "Maximum call stack size exceeded" and took the Live Hub down.
  const values = Array.from({ length: 400_000 }, (_, i) => 1000 + Math.sin(i / 500) * 50);

  const series = sparklineSeries(values, 300);

  assert.ok(series.values.length <= 600);
  assert.ok(series.min >= 950 - 1e-9 && series.min <= 950 + 1e-6);
  assert.ok(series.max <= 1050 + 1e-9 && series.max >= 1050 - 1e-6);
});

test("downsampling keeps the first, last, lowest and highest point in order", () => {
  const values = Array.from({ length: 10_000 }, (_, i) => i);
  values[1234] = -500;
  values[8765] = 99_999;

  const { values: kept, min, max } = sparklineSeries(values, 50);

  assert.ok(kept.length <= 100);
  assert.equal(kept[0], 0);
  assert.equal(kept.at(-1), 9_999);
  assert.ok(kept.includes(-500));
  assert.ok(kept.includes(99_999));
  assert.ok(kept.indexOf(-500) < kept.indexOf(99_999));
  assert.equal(min, -500);
  assert.equal(max, 99_999);
});

test("a short series and non-finite values pass through untouched", () => {
  const { values, min, max } = sparklineSeries([3, Number.NaN, 1, Number.POSITIVE_INFINITY, 2], 300);

  assert.deepEqual(values, [3, 1, 2]);
  assert.equal(min, 1);
  assert.equal(max, 3);
});

test("an empty series has no extent", () => {
  const { values, min, max } = sparklineSeries([], 300);

  assert.deepEqual(values, []);
  assert.ok(Number.isNaN(min));
  assert.ok(Number.isNaN(max));
});
