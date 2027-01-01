import assert from "node:assert/strict";
import test from "node:test";

import { isDirectional, styledLineData, indicatorFitsSymbol } from "../src/lib/indicatorLine.ts";
import { sanitizeIndicatorPoints } from "../src/lib/tradeReplay.ts";
import { CHART_COLORS } from "../src/ui/charts/chartTheme.ts";

const INVISIBLE = "rgba(0,0,0,0)";

test("a Supertrend is green up, red down, and not joined across the flip", () => {
  const data = styledLineData([
    { time: 1, value: 10, direction: 1 },
    { time: 2, value: 11, direction: 1 },
    { time: 3, value: 20, direction: -1 },
    { time: 4, value: 19, direction: -1 },
  ]);

  assert.deepEqual(data.map((point) => point.color), [
    CHART_COLORS.success,
    INVISIBLE,
    CHART_COLORS.danger,
    CHART_COLORS.danger,
  ]);
  assert.deepEqual(data.map((point) => point.value), [10, 11, 20, 19]);
});

test("a recorded line with nulls breaks at the gap and keeps its own colour", () => {
  assert.deepEqual(
    styledLineData([
      { time: 1, value: 10 },
      { time: 2, value: 11 },
      { time: 3, value: null },
      { time: 4, value: 12 },
      { time: 5, value: 13 },
    ]),
    [
      { time: 1, value: 10 },
      { time: 2, value: 11, color: INVISIBLE },
      { time: 3 },
      { time: 4, value: 12 },
      { time: 5, value: 13 },
    ],
  );
});

test("the direction survives the payload clean-up; an unknown one is dropped", () => {
  const points = sanitizeIndicatorPoints(
    [
      { time: 1_700_000_000, value: 1, direction: -1 },
      { time: 1_700_003_600, value: 2, direction: 0 as unknown as 1 },
    ],
    null,
  );

  assert.equal(points[0].direction, -1);
  assert.equal("direction" in points[1], false);
  assert.equal(isDirectional(points), true);
  assert.equal(isDirectional([{ time: 1, value: 1 }]), false);
});

test("auto-detected lines are drawn on the symbol they were computed for only", () => {
  const detected = { auto_detected: true };
  assert.equal(indicatorFitsSymbol(detected, "xauusd", "XAUUSD"), true);
  assert.equal(indicatorFitsSymbol(detected, "EURUSD", "XAUUSD"), false);
  // Series the run recorded itself are not judged here.
  assert.equal(indicatorFitsSymbol({}, "EURUSD", "XAUUSD"), true);
});

test("a recorded series is drawn on its own symbol only", () => {
  const recorded = { style: { symbol: "EURUSD" } };
  assert.equal(indicatorFitsSymbol(recorded, "eurusd", "XAUUSD"), true);
  assert.equal(indicatorFitsSymbol(recorded, "XAUUSD", "XAUUSD"), false);
});
