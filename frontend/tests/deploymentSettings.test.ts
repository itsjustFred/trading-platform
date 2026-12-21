import assert from "node:assert/strict";
import test from "node:test";

import {
  EMPTY_DEPLOYMENT_SETTINGS_FORM,
  DEPLOYMENT_SETTINGS_DEFAULTS,
  advancedJsonOverlaps,
  buildDeploymentSettings,
  describeDeploymentSubmitError,
  parseSymbolList,
  percentToFraction,
  willTradeAutomatically,
} from "../src/lib/deploymentSettings.ts";

test("empty form builds an empty settings object", () => {
  const result = buildDeploymentSettings(EMPTY_DEPLOYMENT_SETTINGS_FORM);
  assert.deepEqual(result, { ok: true, settings: {} });
});

test("percent inputs convert to backend fractions", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxRiskPerTradePct: "1",
    maxTotalExposurePct: "5",
    fallbackStopPct: "2",
    maxEntryDeviationSlPct: "25",
    lossBreakerDailyLossPct: "5",
    lossBreakerMaxDrawdownPct: "20",
    preSubmitMaxNotionalEquityPct: "50",
    preSubmitMaxPriceDeviationPct: "2",
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.equal(result.settings.max_risk_per_trade, 0.01);
  assert.equal(result.settings.max_total_exposure, 0.05);
  assert.equal(result.settings.fallback_stop_pct, 0.02);
  assert.equal(result.settings.max_entry_deviation_sl_fraction, 0.25);
  assert.equal(result.settings.loss_breaker_daily_loss_fraction, 0.05);
  assert.equal(result.settings.loss_breaker_max_drawdown_fraction, 0.2);
  assert.equal(result.settings.pre_submit_max_notional_equity_fraction, 0.5);
  assert.equal(result.settings.pre_submit_max_price_deviation_fraction, 0.02);
  assert.equal(percentToFraction(1), 0.01);
  assert.equal(percentToFraction(0.5), 0.005);
});

test("non-percent numeric fields pass through as numbers", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxPositions: "3",
    maxDeploymentPositions: "2",
    maxNotionalPerTrade: "1.5",
    defaultSlAtrMultiplier: "2.5",
    maxEntryQuoteAgeSeconds: "15",
    preSubmitMaxQty: "10",
    preSubmitMaxRiskMultiple: "3",
    brokerReconciliationIntervalSeconds: "60",
    brokerReconciliationQtyTolerance: "0.5",
    brokerReconciliationConsecutiveMismatches: "4",
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.settings, {
    max_positions: 3,
    max_deployment_positions: 2,
    max_notional_per_trade: 1.5,
    default_sl_atr_multiplier: 2.5,
    max_entry_quote_age_seconds: 15,
    pre_submit_max_qty: 10,
    pre_submit_max_risk_multiple: 3,
    broker_reconciliation_interval_seconds: 60,
    broker_reconciliation_qty_tolerance: 0.5,
    broker_reconciliation_consecutive_mismatches: 4,
  });
});

test("boolean selects omit empty and send explicit true/false", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    allowFallbackStop: "false",
    rejectMissingStop: "true",
    allowShort: "true",
    lossBreakerEnabled: "",
    brokerReconciliationEnabled: "false",
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.settings, {
    allow_fallback_stop: false,
    reject_missing_stop: true,
    allow_short: true,
    broker_reconciliation_enabled: false,
  });
  assert.equal("loss_breaker_enabled" in result.settings, false);
});

test("advanced JSON merges under structured fields and structured wins", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxRiskPerTradePct: "2",
    advancedJson: JSON.stringify({
      max_risk_per_trade: 0.5,
      pre_submit_symbol_caps: { EURUSD: { pre_submit_max_qty: 100 } },
      strategy_parameters: { lookback: 20 },
    }),
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.equal(result.settings.max_risk_per_trade, 0.02);
  assert.deepEqual(result.settings.pre_submit_symbol_caps, {
    EURUSD: { pre_submit_max_qty: 100 },
  });
  assert.deepEqual(result.settings.strategy_parameters, { lookback: 20 });
});

test("advanced JSON keeps structured-named keys when the field is empty", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    advancedJson: '{"max_positions": 4}',
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.settings, { max_positions: 4 });
});

test("invalid advanced JSON is rejected with an inline error", () => {
  const syntax = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    advancedJson: "{not json",
  });
  assert.equal(syntax.ok, false);
  if (!syntax.ok) {
    assert.match(syntax.errors.advancedJson ?? "", /not valid JSON/);
  }

  const array = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    advancedJson: "[1, 2]",
  });
  assert.equal(array.ok, false);
  if (!array.ok) {
    assert.match(array.errors.advancedJson ?? "", /JSON object/);
  }
});

test("bounds match the backend risk and live validation rules", () => {
  const zeroRisk = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxRiskPerTradePct: "0",
  });
  assert.equal(zeroRisk.ok, false);
  if (!zeroRisk.ok) {
    assert.match(zeroRisk.errors.maxRiskPerTradePct ?? "", /greater than 0%/);
  }

  const overRisk = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxRiskPerTradePct: "101",
  });
  assert.equal(overRisk.ok, false);
  if (!overRisk.ok) {
    assert.match(overRisk.errors.maxRiskPerTradePct ?? "", /at most 100%/);
  }

  // fallback_stop_pct is strictly below 1 (100%).
  const fullStop = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    fallbackStopPct: "100",
  });
  assert.equal(fullStop.ok, false);
  if (!fullStop.ok) {
    assert.match(fullStop.errors.fallbackStopPct ?? "", /less than 100%/);
  }

  // max_entry_deviation_sl_fraction allows 0 and 1 inclusive.
  const zeroDeviation = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxEntryDeviationSlPct: "0",
  });
  assert.equal(zeroDeviation.ok, true);

  const fullDeviation = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxEntryDeviationSlPct: "100",
  });
  assert.equal(fullDeviation.ok, true);

  const overDeviation = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxEntryDeviationSlPct: "150",
  });
  assert.equal(overDeviation.ok, false);
});

test("integer and reconciliation bounds reject out-of-range values", () => {
  const nonInteger = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxPositions: "2.5",
  });
  assert.equal(nonInteger.ok, false);
  if (!nonInteger.ok) {
    assert.match(nonInteger.errors.maxPositions ?? "", /whole number/);
  }

  const zeroPositions = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxPositions: "0",
  });
  assert.equal(zeroPositions.ok, false);

  const shortInterval = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    brokerReconciliationIntervalSeconds: "29",
  });
  assert.equal(shortInterval.ok, false);
  if (!shortInterval.ok) {
    assert.match(
      shortInterval.errors.brokerReconciliationIntervalSeconds ?? "",
      /at least 30/,
    );
  }

  const longInterval = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    brokerReconciliationIntervalSeconds: "86401",
  });
  assert.equal(longInterval.ok, false);

  const tolerance = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    brokerReconciliationQtyTolerance: "1.1",
  });
  assert.equal(tolerance.ok, false);
  if (!tolerance.ok) {
    assert.match(
      tolerance.errors.brokerReconciliationQtyTolerance ?? "",
      /at most 1/,
    );
  }

  const mismatches = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    brokerReconciliationConsecutiveMismatches: "11",
  });
  assert.equal(mismatches.ok, false);
});

test("non-numeric input is rejected instead of becoming NaN", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    maxPositions: "five",
    maxTotalExposurePct: "Infinity",
  });
  assert.equal(result.ok, false);
  if (!result.ok) {
    assert.match(result.errors.maxPositions ?? "", /Enter a number/);
    assert.match(result.errors.maxTotalExposurePct ?? "", /Enter a number/);
  }
});

test("symbol list parsing uppercases, trims and deduplicates", () => {
  assert.deepEqual(parseSymbolList(" aapl, TSLA ,aapl,, msft "), [
    "AAPL",
    "TSLA",
    "MSFT",
  ]);
  assert.deepEqual(parseSymbolList(""), []);
});

test("submit errors surface FastAPI string and validation-array details", () => {
  const stringDetail = Object.assign(new Error("bad request"), {
    detail: "max_positions must be > 0",
  });
  assert.equal(
    describeDeploymentSubmitError(stringDetail, "fallback"),
    "max_positions must be > 0",
  );

  const arrayDetail = Object.assign(new Error("Unprocessable Content"), {
    detail: [
      { loc: ["body", "account_id"], msg: "Field required" },
      { loc: ["body", "symbols"], msg: "Input should be a valid list" },
    ],
  });
  assert.equal(
    describeDeploymentSubmitError(arrayDetail, "fallback"),
    "account_id: Field required; symbols: Input should be a valid list",
  );

  assert.equal(
    describeDeploymentSubmitError(new Error("network down"), "fallback"),
    "network down",
  );
  assert.equal(
    describeDeploymentSubmitError(new Error("   "), "fallback"),
    "fallback",
  );
});

test("the price-deviation placeholder states the backend default (2%), not no cap", () => {
  // live_runner/pre_submit_caps.py::DEFAULT_PRE_SUBMIT_MAX_PRICE_DEVIATION_FRACTION
  // is 0.02 and applies whenever the key is unset, so "No cap" would be a lie.
  assert.equal(DEPLOYMENT_SETTINGS_DEFAULTS.preSubmitMaxPriceDeviationPct, "2");
  assert.equal(
    percentToFraction(Number(DEPLOYMENT_SETTINGS_DEFAULTS.preSubmitMaxPriceDeviationPct)),
    0.02,
  );
});

test("advanced JSON keys that the structured fields own are reported as overlaps", () => {
  assert.deepEqual(
    advancedJsonOverlaps(
      JSON.stringify({ max_positions: 2, strategy_parameters: {}, max_risk_per_trade: 0.3 }),
    ),
    ["max_positions", "max_risk_per_trade"],
  );
  assert.deepEqual(advancedJsonOverlaps("{not json"), []);
  assert.deepEqual(advancedJsonOverlaps(""), []);
});

test("automatic trading and the per-symbol cap are sent under the internal runner's keys", () => {
  const result = buildDeploymentSettings({
    ...EMPTY_DEPLOYMENT_SETTINGS_FORM,
    autoTradingEnabled: "true",
    maxOpenPerSymbol: "2",
  });

  assert.deepEqual(result, {
    ok: true,
    settings: { internal_runner_enabled: true, internal_max_open_per_symbol: 2 },
  });
});

test("the per-symbol cap follows the engine's 1 to 5 range", () => {
  for (const maxOpenPerSymbol of ["0", "6", "1.5"]) {
    const result = buildDeploymentSettings({ ...EMPTY_DEPLOYMENT_SETTINGS_FORM, maxOpenPerSymbol });
    assert.equal(result.ok, false, maxOpenPerSymbol);
  }
});

test("a deployment trades on its own only after an explicit opt-in", () => {
  // The backend leaves an ACTIVE internal deployment inert without the opt-in,
  // so the form must not promise a trade on the next signal.
  const form = EMPTY_DEPLOYMENT_SETTINGS_FORM;

  assert.equal(willTradeAutomatically(form), false);
  assert.equal(willTradeAutomatically({ ...form, autoTradingEnabled: "true" }), true);
  assert.equal(willTradeAutomatically({ ...form, advancedJson: '{"internal_runner_enabled": true}' }), true);
  assert.equal(willTradeAutomatically({ ...form, advancedJson: '{"internal_runner_enabled": "maybe"}' }), false);
  assert.equal(willTradeAutomatically({ ...form, advancedJson: "{" }), false);
  assert.equal(
    willTradeAutomatically({
      ...form,
      autoTradingEnabled: "false",
      advancedJson: '{"internal_runner_enabled": true}',
    }),
    false,
  );
});
