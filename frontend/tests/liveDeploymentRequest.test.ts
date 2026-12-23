import assert from "node:assert/strict";
import test from "node:test";

import {
  buildCreateDeploymentRequest,
  liveStrategyName,
  type NewDeploymentForm,
} from "../src/lib/liveDeploymentRequest.ts";
import { EMPTY_DEPLOYMENT_SETTINGS_FORM } from "../src/lib/deploymentSettings.ts";

const FILLED: NewDeploymentForm = {
  strategyFile: "donchian/donchian.py",
  accountId: "acc-1",
  symbols: " eurusd, GBPUSD ,eurusd",
  timeframe: "1h",
  signalProcessor: "",
  risk: EMPTY_DEPLOYMENT_SETTINGS_FORM,
};

test("a filled form becomes the create body with normalised symbols", () => {
  const result = buildCreateDeploymentRequest(FILLED);
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.request, {
    strategy_name: "donchian",
    account_id: "acc-1",
    symbols: ["EURUSD", "GBPUSD"],
    timeframe: "1h",
    signal_source_type: "internal",
    signal_source: "internal",
    symbol_filter: ["EURUSD", "GBPUSD"],
    signal_config: {},
    settings: {},
  });
});

test("the chosen signal processor is sent in signal_config, not settings", () => {
  const result = buildCreateDeploymentRequest({ ...FILLED, signalProcessor: "  sma-cross " });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.request.signal_config, { signal_processor: "sma-cross" });
  assert.equal("signal_processor" in (result.request.settings ?? {}), false);
});

test("risk settings from the structured form are sent as settings", () => {
  const result = buildCreateDeploymentRequest({
    ...FILLED,
    risk: { ...EMPTY_DEPLOYMENT_SETTINGS_FORM, maxRiskPerTradePct: "0.5", maxPositions: "3" },
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.request.settings, { max_risk_per_trade: 0.005, max_positions: 3 });
});

test("missing strategy, account, symbols and timeframe are reported inline, together", () => {
  const result = buildCreateDeploymentRequest({
    ...FILLED,
    strategyFile: "  ",
    accountId: "",
    symbols: " , ",
    timeframe: "",
  });
  assert.equal(result.ok, false);
  if (result.ok) return;
  assert.equal(result.errors.strategy, "Choose a strategy.");
  assert.equal(result.errors.account, "Choose an account.");
  assert.equal(result.errors.symbols, "Enter at least one symbol.");
  assert.equal(result.errors.timeframe, "Choose a timeframe.");
});

test("an invalid risk value blocks the request and is keyed by the risk field", () => {
  const result = buildCreateDeploymentRequest({
    ...FILLED,
    risk: { ...EMPTY_DEPLOYMENT_SETTINGS_FORM, maxPositions: "0" },
  });
  assert.equal(result.ok, false);
  if (result.ok) return;
  assert.ok(result.errors.risk?.maxPositions);
  assert.equal(result.errors.strategy, undefined);
});

test("the deployment names the strategy the way the daemon resolves it", () => {
  // runner/promotion_enforcement.py::strategy_target refuses a path: a deployment
  // stored as "ref_bracket_long/ref_bracket_long.py" is ACTIVE but never trades.
  assert.equal(liveStrategyName("ref_bracket_long/ref_bracket_long.py"), "ref_bracket_long");
  assert.equal(liveStrategyName(" donchian/donchian.py "), "donchian");
  assert.equal(liveStrategyName("donchian.py"), null);
  assert.equal(liveStrategyName("donchian/other.py"), null);
  assert.equal(liveStrategyName("a/b/b.py"), null);
  assert.equal(liveStrategyName(""), null);
});

test("a strategy the daemon cannot resolve is refused before it is sent", () => {
  const result = buildCreateDeploymentRequest({ ...FILLED, strategyFile: "donchian/other.py" });

  assert.equal(result.ok, false);
  if (!result.ok) assert.match(result.errors.strategy ?? "", /cannot run live/);
});
