import assert from "node:assert/strict";
import test from "node:test";

import { buildSignalFees, EMPTY_SIGNAL_FEES } from "../src/lib/signalFees.ts";

test("no declared costs is refused, never sent as a silent zero-cost run", () => {
  const result = buildSignalFees(EMPTY_SIGNAL_FEES);
  assert.equal(result.ok, false);
  const custom = buildSignalFees({ mode: "custom", ratePct: "", flat: " " });
  assert.equal(custom.ok, false);
});

test("zero mode sends only fees_zero", () => {
  assert.deepEqual(buildSignalFees({ mode: "zero", ratePct: "0.5", flat: "3" }), {
    ok: true,
    fees: { fees_zero: true },
  });
});

test("percent rate converts to a fraction and a flat fee passes through", () => {
  assert.deepEqual(buildSignalFees({ mode: "custom", ratePct: "0,02", flat: "1.5" }), {
    ok: true,
    fees: { fee_rate: 0.0002, fee_flat_per_trade: 1.5 },
  });
  assert.deepEqual(buildSignalFees({ mode: "custom", ratePct: "", flat: "0" }), {
    ok: true,
    fees: { fee_flat_per_trade: 0 },
  });
});

test("negative or non-numeric costs are refused", () => {
  assert.equal(buildSignalFees({ mode: "custom", ratePct: "-1", flat: "" }).ok, false);
  assert.equal(buildSignalFees({ mode: "custom", ratePct: "", flat: "abc" }).ok, false);
});
