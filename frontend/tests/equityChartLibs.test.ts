import assert from "node:assert/strict";
import test from "node:test";

import {
  drawdownSeries,
  formatDrawdown,
  maxDrawdown,
  parseDrawdownUnit,
} from "../src/lib/drawdown.ts";
import {
  benchmarkReturnPct,
  filterBenchmarkOptions,
  formatSignedPct,
  orderBenchmarkSymbols,
  seriesWindow,
} from "../src/lib/benchmarkSelect.ts";

import { normalizeEquitySeries } from "../src/ui/charts/equitySeries.ts";

const pts = (...v: number[]) => v.map((equity, i) => ({ time: 86400 * i, equity }));

test("drawdownSeries percent: first point 0, new peaks reset to 0", () => {
  const dd = drawdownSeries(pts(100, 90, 110, 99, 120), "percent");
  assert.deepEqual(dd.map((p) => p.value), [0, -10, 0, -10, 0]);
  assert.deepEqual(dd.map((p) => p.peak), [100, 100, 110, 110, 120]);
});

test("drawdownSeries dollar is equity minus running peak", () => {
  const dd = drawdownSeries(pts(100, 90, 110, 99), "dollar");
  assert.deepEqual(dd.map((p) => p.value), [0, -10, 0, -11]);
  assert.equal(maxDrawdown(dd), -11);
});

test("drawdownSeries all-flat and empty", () => {
  assert.deepEqual(drawdownSeries(pts(5, 5, 5), "percent").map((p) => p.value), [0, 0, 0]);
  assert.equal(Object.is(drawdownSeries(pts(5, 5), "dollar")[1].value, -0), false);
  assert.deepEqual(drawdownSeries([], "percent"), []);
  assert.equal(maxDrawdown([]), null);
});

test("drawdownSeries percent with non-positive peak yields 0, not NaN", () => {
  const dd = drawdownSeries(pts(-10, -20), "percent");
  assert.deepEqual(dd.map((p) => p.value), [0, 0]);
});

test("parseDrawdownUnit defaults to percent", () => {
  assert.equal(parseDrawdownUnit(null), "percent");
  assert.equal(parseDrawdownUnit("garbage"), "percent");
  assert.equal(parseDrawdownUnit("dollar"), "dollar");
});

test("formatDrawdown", () => {
  const money = (v: number) => `$${v}`;
  assert.equal(formatDrawdown(-12.345, "percent", money), "-12.35%");
  assert.equal(formatDrawdown(-1500, "dollar", money), "-$1500");
  assert.equal(formatDrawdown(0, "dollar", money), "$0");
  assert.equal(formatDrawdown(Number.NaN, "percent", money), "—");
});

test("orderBenchmarkSymbols: traded first, then common, then rest; only available", () => {
  const out = orderBenchmarkSymbols(["AAPL", "EURUSD", "SPY", "XAUUSD", "ZZZ"], ["xauusd", "NOPE"]);
  assert.deepEqual(out.map((o) => o.symbol), ["XAUUSD", "SPY", "EURUSD", "AAPL", "ZZZ"]);
  assert.deepEqual(out.map((o) => o.group), ["Traded", "Common", "Common", "All", "All"]);
});

test("filterBenchmarkOptions ranks prefix before substring and caps results", () => {
  const options = orderBenchmarkSymbols(["XAUUSD", "AUDUSD", "USDJPY", "AU"], []);
  assert.deepEqual(filterBenchmarkOptions(options, "au").map((o) => o.symbol), ["AU", "AUDUSD", "XAUUSD"]);
  assert.equal(filterBenchmarkOptions(options, "", 2).length, 2);
});

test("benchmarkReturnPct and formatSignedPct", () => {
  assert.equal(benchmarkReturnPct(pts(100, 150)), 50);
  assert.equal(benchmarkReturnPct(pts(100)), null);
  assert.equal(benchmarkReturnPct(pts(0, 10)), null);
  assert.equal(formatSignedPct(84.24), "+84.2%");
  assert.equal(formatSignedPct(-3), "-3.0%");
  assert.equal(formatSignedPct(null), "—");
});

test("seriesWindow", () => {
  assert.deepEqual(seriesWindow(pts(1, 2, 3)), { start: "1970-01-01", end: "1970-01-03" });
  assert.deepEqual(seriesWindow([]), { start: "", end: "" });
});

/** What the chart did for every input before the one-pass version. */
function normalizedByMap(points: ReadonlyArray<{ time?: unknown; equity?: unknown } | null>) {
  const byTime = new Map<number, number>();
  for (const point of points) {
    const time = Number(point?.time);
    const equity = Number(point?.equity);
    if (Number.isFinite(time) && Number.isFinite(equity)) byTime.set(Math.trunc(time), equity);
  }
  return [...byTime.entries()].sort((a, b) => a[0] - b[0]).map(([time, equity]) => ({ time, equity }));
}

test("normalizeEquitySeries keeps the last value per second, sorted, finite only", () => {
  const cases: Array<Array<{ time?: unknown; equity?: unknown } | null>> = [
    [],
    [{ time: 1, equity: 5 }],
    [{ time: 1.2, equity: 5 }, { time: 1.9, equity: 6 }, { time: 2, equity: 7 }],
    [{ time: 3, equity: 1 }, { time: 1, equity: 2 }, { time: 3, equity: 3 }],
    [{ time: 1, equity: 1 }, { time: 2, equity: 2 }, { time: 1, equity: 3 }],
    [{ time: 1, equity: Number.NaN }, null, {}, { time: "4", equity: "8" }, { time: Infinity, equity: 1 }],
    [{ time: 5, equity: 1 }, { time: 5, equity: undefined }, { time: 6, equity: null }],
    [{ time: -0.5, equity: 1 }, { time: 0, equity: 2 }, { time: 0.5, equity: -0 }],
  ];
  let seed = 7;
  const random = () => (seed = (seed * 48271) % 2147483647) / 2147483647;
  for (let round = 0; round < 300; round += 1) {
    let time = 0;
    const back = round % 3 === 0 ? 0.1 : 0;
    cases.push(
      Array.from({ length: 1 + Math.floor(random() * 30) }, () => {
        time += random() < back ? -2 * random() : random() * 1.5;
        return { time, equity: random() < 0.05 ? Number.NaN : random() * 100 };
      }),
    );
  }
  for (const points of cases) {
    const before = structuredClone(points);
    const actual = normalizeEquitySeries(points as never);
    assert.deepStrictEqual(actual, normalizedByMap(points));
    assert.deepStrictEqual(points, before, "the input stays as it is");
  }
  assert.deepEqual(normalizeEquitySeries(null), []);
});

test("normalizeEquitySeries builds no Map for a sorted curve", () => {
  const RealMap = globalThis.Map;
  let maps = 0;
  globalThis.Map = class<K, V> extends RealMap<K, V> {
    constructor() {
      super();
      maps += 1;
    }
  } as MapConstructor;
  try {
    normalizeEquitySeries(pts(1, 2, 3));
    assert.equal(maps, 0);
    normalizeEquitySeries([...pts(1, 2, 3)].reverse());
    assert.equal(maps, 1);
  } finally {
    globalThis.Map = RealMap;
  }
});
