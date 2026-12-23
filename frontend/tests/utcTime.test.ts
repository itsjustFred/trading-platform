import assert from "node:assert/strict";
import test from "node:test";

import { formatUtcMinute } from "../src/lib/utcTime.ts";

test("an ISO timestamp reads as UTC to the minute", () => {
  // The defect: the kill-switch line showed the raw "2026-12-19T20:13:43.413Z".
  assert.equal(formatUtcMinute("2026-12-19T20:13:43.413Z"), "2026-12-19 20:13 UTC");
});

test("an offset timestamp is converted to UTC, not shown in local time", () => {
  assert.equal(formatUtcMinute("2026-12-19T22:13:43+02:00"), "2026-12-19 20:13 UTC");
});

test("an unparseable timestamp is shown as received, never dropped", () => {
  assert.equal(formatUtcMinute("not a time"), "not a time");
});
