import assert from "node:assert/strict";
import test from "node:test";

import {
  activeRuleCount,
  buildBacktestRules,
  EMPTY_RULES_FORM,
  rulesFormFromRuleSet,
  type BacktestRulesForm,
  withLossBreakerEnabled,
} from "../src/lib/backtestRules.ts";

function form(overrides: Partial<BacktestRulesForm>): BacktestRulesForm {
  return { ...EMPTY_RULES_FORM, ...overrides };
}

function errorOf(overrides: Partial<BacktestRulesForm>): string {
  const result = buildBacktestRules(form(overrides));
  assert.equal(result.ok, false);
  return result.ok ? "" : result.error;
}

test("an untouched section means a rule-free run", () => {
  assert.deepEqual(buildBacktestRules(EMPTY_RULES_FORM), { ok: true, rules: undefined });
  assert.equal(activeRuleCount(EMPTY_RULES_FORM), 0);
});

test("loss breaker fields are not sent while it is switched off", () => {
  assert.deepEqual(
    buildBacktestRules(form({ dailyLossPct: "5", maxDrawdownPct: "x", flattenOnTrip: true })),
    { ok: true, rules: undefined },
  );
});

test("both loss limits are sent as fractions", () => {
  assert.deepEqual(buildBacktestRules(form({ lossBreakerEnabled: true, dailyLossPct: "5", maxDrawdownPct: "10" })), {
    ok: true,
    rules: {
      loss_breaker: { daily_loss_fraction: 0.05, max_drawdown_fraction: 0.1, flatten_on_trip: false },
    },
  });
});

test("a blank limit next to a set one is off, not the backend default", () => {
  assert.deepEqual(buildBacktestRules(form({ lossBreakerEnabled: true, maxDrawdownPct: "10", flattenOnTrip: true })), {
    ok: true,
    rules: {
      loss_breaker: { daily_loss_fraction: 1, max_drawdown_fraction: 0.1, flatten_on_trip: true },
    },
  });
  assert.deepEqual(buildBacktestRules(form({ lossBreakerEnabled: true, dailyLossPct: "4" })), {
    ok: true,
    rules: {
      loss_breaker: { daily_loss_fraction: 0.04, max_drawdown_fraction: 1, flatten_on_trip: false },
    },
  });
});

test("an enabled loss breaker without a limit is refused instead of sent empty", () => {
  assert.match(errorOf({ lossBreakerEnabled: true }), /needs a daily loss or max drawdown limit/);
  assert.match(errorOf({ lossBreakerEnabled: true, flattenOnTrip: true }), /needs a daily loss/);
});

for (const text of ["0", "-5", "abc", "5abc", "Infinity", "1e999", "0x10", "0b101", "0o10"]) {
  test(`a loss limit of ${JSON.stringify(text)} is refused`, () => {
    assert.match(errorOf({ lossBreakerEnabled: true, dailyLossPct: text }), /Daily loss limit must be a positive number/);
  });
}

test("a loss limit of 100 % or more is refused, since 100 % is the off value", () => {
  assert.match(errorOf({ lossBreakerEnabled: true, maxDrawdownPct: "100" }), /below 100 %/);
  assert.match(errorOf({ lossBreakerEnabled: true, maxDrawdownPct: "100.5" }), /below 100 %/);
  assert.equal(buildBacktestRules(form({ lossBreakerEnabled: true, maxDrawdownPct: "99.9" })).ok, true);
});

test("a loss limit that underflows to a zero fraction is refused", () => {
  assert.match(errorOf({ lossBreakerEnabled: true, dailyLossPct: "5e-324" }), /above 0 %/);
});

test("ticking the loss breaker with both limits blank pre-fills the live defaults", () => {
  assert.deepEqual(withLossBreakerEnabled(EMPTY_RULES_FORM, true), {
    ...EMPTY_RULES_FORM,
    lossBreakerEnabled: true,
    dailyLossPct: "5",
    maxDrawdownPct: "20",
  });
});

test("ticking the loss breaker keeps a limit already typed in", () => {
  assert.deepEqual(withLossBreakerEnabled(form({ maxDrawdownPct: "10" }), true), {
    ...EMPTY_RULES_FORM,
    lossBreakerEnabled: true,
    maxDrawdownPct: "10",
  });
});

test("unticking the loss breaker keeps the values but switches it off", () => {
  const on = form({ lossBreakerEnabled: true, dailyLossPct: "5" });
  assert.deepEqual(withLossBreakerEnabled(on, false), { ...on, lossBreakerEnabled: false });
});

test("broker volume mode alone leaves min and step to the backend", () => {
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
  assert.match(errorOf({ volumeMode: "refuse", minVolume: "0x10" }), /Min volume must be a positive number/);
});

test("broker volume fields are not sent while the rule is off", () => {
  assert.deepEqual(buildBacktestRules(form({ minVolume: "0.01", volumeStep: "x" })), {
    ok: true,
    rules: undefined,
  });
});

test("both rules together, and the active count reflects them", () => {
  const both = form({ lossBreakerEnabled: true, dailyLossPct: "5", volumeMode: "refuse" });
  const result = buildBacktestRules(both);
  assert.equal(result.ok, true);
  assert.deepEqual(Object.keys(result.ok ? (result.rules ?? {}) : {}).sort(), ["broker_volume", "loss_breaker"]);
  assert.equal(activeRuleCount(both), 2);
  assert.equal(activeRuleCount(form({ dailyLossPct: "5", flattenOnTrip: true })), 0);
});

test("a recorded rule set maps back onto the form and round-trips", () => {
  const form = rulesFormFromRuleSet({
    loss_breaker: { enabled: true, daily_loss_fraction: 0.03, max_drawdown_fraction: 1, flatten_on_trip: true },
    broker_volume: { mode: "refuse", min_volume: 0.01 },
  });
  assert.equal(form.lossBreakerEnabled, true);
  assert.equal(form.dailyLossPct, "3");
  // 1 (100 %) is how a blank limit is sent: it comes back blank, not as "100".
  assert.equal(form.maxDrawdownPct, "");
  assert.equal(form.flattenOnTrip, true);
  assert.equal(form.volumeMode, "refuse");
  assert.equal(form.minVolume, "0.01");
  assert.equal(form.volumeStep, "");

  const rebuilt = buildBacktestRules(form);
  assert.ok(rebuilt.ok);
  assert.deepEqual(rebuilt.rules, {
    loss_breaker: { daily_loss_fraction: 0.03, max_drawdown_fraction: 1, flatten_on_trip: true },
    broker_volume: { mode: "refuse", min_volume: 0.01 },
  });
});

test("no or malformed recorded rules leave every rule off", () => {
  assert.deepEqual(rulesFormFromRuleSet(undefined), EMPTY_RULES_FORM);
  assert.deepEqual(rulesFormFromRuleSet({ broker_volume: { mode: "bogus" } }), EMPTY_RULES_FORM);
  assert.equal(rulesFormFromRuleSet({ loss_breaker: { enabled: false } }).lossBreakerEnabled, false);
});
