import assert from "node:assert/strict";
import test from "node:test";

import { normalizeEquitySeries } from "../src/ui/charts/equitySeries.ts";
import { statusTone } from "../src/ui/tone.ts";

test("equity series is sorted, de-duplicated and drops non-finite points", () => {
  const out = normalizeEquitySeries([
    { time: 3, equity: 103 },
    { time: 1, equity: 100 },
    { time: 2, equity: Number.NaN },
    { time: 3, equity: 104 },
    { time: Number.POSITIVE_INFINITY, equity: 1 },
  ]);
  assert.deepEqual(out, [
    { time: 1, equity: 100 },
    { time: 3, equity: 104 },
  ]);
});

test("equity series tolerates a missing payload", () => {
  assert.deepEqual(normalizeEquitySeries(undefined), []);
  assert.deepEqual(normalizeEquitySeries(null), []);
});

test("status tones: known states are coloured, unknown ones stay neutral", () => {
  assert.equal(statusTone("COMPLETED"), "success");
  assert.equal(statusTone("failed"), "danger");
  assert.equal(statusTone("paused"), "warning");
  assert.equal(statusTone("something-new"), "neutral");
});
