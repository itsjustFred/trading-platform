import assert from "node:assert/strict";
import test from "node:test";

import { TradeLinesPrimitive } from "../src/lib/tradeLinesPrimitive.ts";

function render(lineCount: number, activeNr: number | null) {
  const strokes: { width: number; alpha: number; style: string; from: number[]; to: number[] }[] = [];
  const context = {
    globalAlpha: 1,
    lineWidth: 0,
    strokeStyle: "",
    from: [0, 0],
    to: [0, 0],
    save() {},
    restore() {},
    beginPath() {},
    moveTo(x: number, y: number) {
      this.from = [x, y];
    },
    lineTo(x: number, y: number) {
      this.to = [x, y];
    },
    stroke() {
      strokes.push({ width: this.lineWidth, alpha: this.globalAlpha, style: this.strokeStyle, from: this.from, to: this.to });
    },
  };
  const primitive = new TradeLinesPrimitive();
  let updates = 0;
  primitive.attached({
    chart: { timeScale: () => ({ timeToCoordinate: (time: number) => time }) },
    series: { priceToCoordinate: (price: number) => price * 10 },
    requestUpdate: () => updates++,
  } as never);
  primitive.update(
    Array.from({ length: lineCount }, (_, i) => ({
      nr: i + 1,
      from: { time: i, value: 1 },
      to: { time: i + 5, value: 2 },
      color: `c${i + 1}`,
    })),
    activeNr,
  );
  primitive.paneViews()[0].renderer().draw({
    useBitmapCoordinateSpace: (callback: (scope: unknown) => void) =>
      callback({ context, bitmapSize: { width: 1000, height: 400 }, horizontalPixelRatio: 2, verticalPixelRatio: 2 }),
  } as never);
  assert.equal(updates, 1);
  return strokes;
}

test("every trade gets a line, also on a run with hundreds of trades", () => {
  assert.equal(render(400, 7).length, 400);
});

test("the selected trade is drawn last and thicker, in device pixels", () => {
  const strokes = render(3, 2);
  assert.deepEqual(strokes.map((stroke) => stroke.style), ["c1", "c3", "c2"]);
  assert.ok(strokes[2].width > strokes[0].width);
  assert.ok(strokes[2].alpha > strokes[0].alpha);
  assert.deepEqual([strokes[2].from, strokes[2].to], [[2, 20], [12, 40]]);
});

test("a trade outside the visible window is skipped", () => {
  assert.equal(render(600, null).length, 501);
});
