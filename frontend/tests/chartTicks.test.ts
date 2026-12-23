import assert from "node:assert/strict";
import test from "node:test";

import { formatTimeTick, TICK_DAY_OF_MONTH, TICK_MONTH, TICK_TIME, TICK_YEAR } from "../src/lib/chartTicks.ts";

const ts = (iso: string) => Date.parse(iso) / 1000;

test("year ticks show the year", () => {
  assert.equal(formatTimeTick(ts("2019-01-01T00:00:00Z"), TICK_YEAR), "2019");
});

test("a January month tick shows the year, other months show month and year", () => {
  assert.equal(formatTimeTick(ts("2027-01-01T00:00:00Z"), TICK_MONTH), "2027");
  assert.equal(formatTimeTick(ts("2018-07-01T00:00:00Z"), TICK_MONTH), "Jul '18");
});

test("a day tick is never a bare day of the month", () => {
  assert.equal(formatTimeTick(ts("2026-12-27T00:00:00Z"), TICK_DAY_OF_MONTH), "27 Dec '26");
});

test("time ticks show UTC hours and minutes; unparseable times give null", () => {
  assert.equal(formatTimeTick(ts("2026-12-27T09:05:00Z"), TICK_TIME), "09:05");
  assert.equal(formatTimeTick("nope", TICK_YEAR), null);
});

test("business-day objects are accepted", () => {
  assert.equal(formatTimeTick({ year: 2020, month: 3, day: 4 }, TICK_DAY_OF_MONTH), "4 Mar '20");
});
