import assert from "node:assert/strict";
import test from "node:test";

import {
  activeRuleCount,
  buildBacktestRules,
  EMPTY_RULES_FORM,
  type BacktestRulesForm,
} from "../src/lib/backtestRules.ts";

function form(overrides: Partial<BacktestRulesForm>): BacktestRulesForm {
  return { ...EMPTY_RULES_FORM, ...overrides };
}

function errorOf(overrides: Partial<BacktestRulesForm>): string {
  const result = buildBacktestRules(form(overrides));
  assert.equal(result.ok, false);
  return result.ok ? "" : result.error;
}

test("all fields blank means a rule-free run", () => {
  assert.deepEqual(buildBacktestRules(EMPTY_RULES_FORM), { ok: true, rules: undefined });
  assert.deepEqual(buildBacktestRules(form({ dailyLossPct: "  " })), { ok: true, rules: undefined });
  assert.equal(activeRuleCount(EMPTY_RULES_FORM), 0);
});

test("both loss limits are sent as fractions", () => {
  assert.deepEqual(buildBacktestRules(form({ dailyLossPct: "5", maxDrawdownPct: "10" })), {
    ok: true,
    rules: {
      loss_breaker: { daily_loss_fraction: 0.05, max_drawdown_fraction: 0.1, flatten_on_trip: false },
    },
  });
});

test("a blank limit next to a set one is off, not the backend default", () => {
  assert.deepEqual(buildBacktestRules(form({ maxDrawdownPct: "10", flattenOnTrip: true })), {
    ok: true,
    rules: {
      loss_breaker: { daily_loss_fraction: 1, max_drawdown_fraction: 0.1, flatten_on_trip: true },
    },
  });
  assert.deepEqual(buildBacktestRules(form({ dailyLossPct: "4" })), {
    ok: true,
    rules: {
      loss_breaker: { daily_loss_fraction: 0.04, max_drawdown_fraction: 1, flatten_on_trip: false },
    },
  });
});

test("close on trip without a limit is refused instead of ignored", () => {
  assert.match(errorOf({ flattenOnTrip: true }), /needs a daily loss or max drawdown limit/);
});

for (const text of ["0", "-5", "abc", "5abc", "Infinity", "1e999"]) {
  test(`a loss limit of ${JSON.stringify(text)} is refused`, () => {
    assert.match(errorOf({ dailyLossPct: text }), /Daily loss limit must be a positive number/);
  });
}

test("a loss limit above 100 % is refused", () => {
  assert.match(errorOf({ maxDrawdownPct: "100.5" }), /at most 100 %/);
  assert.equal(buildBacktestRules(form({ maxDrawdownPct: "100" })).ok, true);
});

test("broker volume mode alone resolves min and step from the symbol spec", () => {
  assert.deepEqual(buildBacktestRules(form({ volumeMode: "refuse" })), {
    ok: true,
    rules: { broker_volume: { mode: "refuse" } },
  });
});

test("broker volume min and step are sent when set", () => {
  assert.deepEqual(
    buildBacktestRules(form({ volumeMode: "round_up", minVolume: "0.01", volumeStep: "0.01" })),
    { ok: true, rules: { broker_volume: { mode: "round_up", min_volume: 0.01, volume_step: 0.01 } } },
  );
});

test("an invalid broker volume field is refused", () => {
  assert.match(errorOf({ volumeMode: "refuse", minVolume: "0" }), /Min volume must be a positive number/);
  assert.match(errorOf({ volumeMode: "refuse", volumeStep: "x" }), /Volume step must be a positive number/);
});

test("broker volume fields are not sent while the rule is off", () => {
  assert.deepEqual(buildBacktestRules(form({ minVolume: "0.01", volumeStep: "x" })), {
    ok: true,
    rules: undefined,
  });
});

test("both rules together, and the active count reflects them", () => {
  const both = form({ dailyLossPct: "5", volumeMode: "refuse" });
  const result = buildBacktestRules(both);
  assert.equal(result.ok, true);
  assert.deepEqual(Object.keys(result.ok ? (result.rules ?? {}) : {}).sort(), ["broker_volume", "loss_breaker"]);
  assert.equal(activeRuleCount(both), 2);
  assert.equal(activeRuleCount(form({ flattenOnTrip: true })), 0);
});
