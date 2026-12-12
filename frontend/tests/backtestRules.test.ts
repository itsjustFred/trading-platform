import assert from "node:assert/strict";
import test from "node:test";

import { parseBacktestRules } from "../src/lib/backtestRules.ts";

test("blank rules mean a rule-free run", () => {
  assert.deepEqual(parseBacktestRules(""), { ok: true, rules: undefined });
  assert.deepEqual(parseBacktestRules("   \n"), { ok: true, rules: undefined });
});

test("a JSON object is passed through unchanged", () => {
  assert.deepEqual(parseBacktestRules('{"broker_volume": {"mode": "refuse"}}'), {
    ok: true,
    rules: { broker_volume: { mode: "refuse" } },
  });
});

test("invalid JSON is refused instead of running rule-free", () => {
  const result = parseBacktestRules("{loss_breaker: {}}");
  assert.equal(result.ok, false);
  assert.match(result.ok ? "" : result.error, /^Rules must be valid JSON/);
});

for (const text of ["[]", "null", "\"refuse\"", "5", "true"]) {
  test(`a non-object (${text}) is refused`, () => {
    const result = parseBacktestRules(text);
    assert.equal(result.ok, false);
    assert.match(result.ok ? "" : result.error, /JSON object/);
  });
}

test("an overflowing number is refused instead of being sent as null", () => {
  const result = parseBacktestRules('{"broker_volume": {"min_volume": 1e999}}');
  assert.equal(result.ok, false);
  assert.match(result.ok ? "" : result.error, /overflows/);
});
