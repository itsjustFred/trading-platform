import assert from "node:assert/strict";
import test from "node:test";

test("unmeasured list metrics render as the em dash, never as zero", async () => {
  const format = await import("../src/lib/backtestListFormat.ts");

  assert.equal(format.formatPsr(null), "—");
  assert.equal(format.formatWinRate(null), "—");
  assert.equal(format.formatMaxDrawdown(null), "—");
  assert.equal(format.formatPValue(null), "—");
});

test("measured list metrics format with their own units", async () => {
  const format = await import("../src/lib/backtestListFormat.ts");

  assert.equal(format.formatPsr(0.9), "90.0%");
  assert.equal(format.formatWinRate(55.25), "55.3%");
  // Max DD is shown negative; its magnitude is stored in points.
  assert.equal(format.formatMaxDrawdown(12.5), "-12.50%");
  assert.equal(format.formatPValue(0.0312), "0.031");
});

test("a real zero renders as a zero, not as unknown", async () => {
  const format = await import("../src/lib/backtestListFormat.ts");

  assert.equal(format.formatPValue(0), "0.000");
  assert.equal(format.formatWinRate(0), "0.0%");
});

test("dates are shown as the stored calendar day", async () => {
  const format = await import("../src/lib/backtestListFormat.ts");

  // A naive local timestamp must keep its own day, not shift through UTC.
  assert.equal(format.formatCompactDate("2020-01-01T00:00:00"), "2020-01-01");
  assert.equal(format.formatCompactDate("2021-02-01T00:00:00Z"), "2021-02-01");
  assert.equal(format.formatCompactDate(""), "—");
  assert.equal(format.formatCompactDate(null), "—");
  assert.equal(
    format.formatPeriod("2020-01-01", "2021-06-30"),
    "2020-01-01 → 2021-06-30",
  );
});

test("symbol and timeframe line shows the em dash for a missing half", async () => {
  const format = await import("../src/lib/backtestListFormat.ts");

  assert.equal(format.formatSymbolTimeframe(["EURUSD", "GBPUSD"], "H1"), "EURUSD, GBPUSD · H1");
  assert.equal(format.formatSymbolTimeframe([], undefined), "— · —");
});
