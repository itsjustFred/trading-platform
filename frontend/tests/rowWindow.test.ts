import assert from "node:assert/strict";
import test from "node:test";

import { rowWindow, widestRow } from "../src/lib/rowWindow.ts";

const VIEW = 900;
const ROW = 37;

test("rowWindow covers every visible row at every scroll position", () => {
  for (const count of [201, 1000, 21_600]) {
    for (let top = 1500; top > -(count * ROW) - 1500; top -= 331) {
      const { start, end } = rowWindow(top, VIEW, ROW, count, 20);
      assert.ok(start >= 0 && start < end && end <= count, `${count} ${top}: ${start}..${end}`);
      const firstVisible = Math.max(0, Math.floor(-top / ROW));
      const lastVisible = Math.min(count - 1, Math.floor((VIEW - top) / ROW));
      if (firstVisible < count && lastVisible >= 0) {
        assert.ok(start <= firstVisible && end > lastVisible, `${count} ${top}: ${start}..${end}`);
      }
      assert.ok(end - start <= Math.ceil(VIEW / ROW) + 42, "never the whole list");
    }
  }
});

test("rowWindow reaches the first and the last row", () => {
  assert.equal(rowWindow(0, VIEW, ROW, 5000, 20).start, 0);
  assert.equal(rowWindow(VIEW - 5000 * ROW, VIEW, ROW, 5000, 20).end, 5000);
});

test("rowWindow without a known row height or without rows", () => {
  assert.deepEqual(rowWindow(0, VIEW, 0, 5000, 20), { start: 0, end: 40 });
  assert.deepEqual(rowWindow(0, VIEW, ROW, 0, 20), { start: 0, end: 0 });
});

test("widestRow finds the value with the most characters", () => {
  const rows = [{ v: 1.123456 }, { v: -12.5 }, { v: 12 }, { v: null }];
  assert.equal(widestRow(rows, (row) => row.v), 1);
  assert.equal(widestRow([{ v: 0.5 }, { v: -0.5 }], (row) => row.v), 1);
  assert.equal(widestRow([{ v: "tp" }, { v: null }, { v: "stop_loss" }], (row) => row.v), 2);
  assert.equal(widestRow([], () => 1), -1);
});
