import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  buildBacktestPayload,
  categoryForSymbol,
  createDefaultForm,
  DEFAULT_CAPITAL,
  DEFAULT_RISK_PCT,
  DEFAULT_START_DATE,
  defaultLeverageForCategory,
  defaultLeverageForSymbol,
  defaultModelingResolution,
  findSymbolCoverage,
  formatBacktestSummary,
  formatCapitalShort,
  hasStrategyFeeDefaults,
  initialParameterInputs,
  modelingTimeframes,
  type BacktestFormState,
} from "../src/lib/backtestForm.ts";
import { EMPTY_RULES_FORM } from "../src/lib/backtestRules.ts";
import {
  overlayParameterPrefill,
  prefillFromBacktest,
} from "../src/features/backtests/prefillFromBacktest.ts";
import type {
  BacktestInfo,
  DataSymbolEntry,
  StrategyMeta,
} from "../src/api/types.ts";

function baseForm(overrides: Partial<BacktestFormState> = {}): BacktestFormState {
  return {
    ...createDefaultForm(),
    strategy: "strategies/example_sma/example_sma.py",
    symbols: "NAS100",
    timeframe: "1h",
    modelingResolution: "1m",
    end: "2026-12-01",
    feesMode: "zero",
    ...overrides,
  };
}

function errorsOf(
  overrides: Partial<BacktestFormState>,
  options?: Parameters<typeof buildBacktestPayload>[1],
) {
  const result = buildBacktestPayload(baseForm(overrides), options);
  assert.equal(result.ok, false, "expected the form to be refused");
  return result.ok ? {} : result.errors;
}

function payloadOf(
  overrides: Partial<BacktestFormState>,
  options?: Parameters<typeof buildBacktestPayload>[1],
) {
  const result = buildBacktestPayload(baseForm(overrides), options);
  assert.equal(result.ok, true, result.ok ? "" : JSON.stringify(result.errors));
  if (!result.ok) throw new Error("unreachable");
  return result.payload;
}

test("form defaults: 2018 start, 100k capital, required 1 % risk, no fee preselected", () => {
  const form = createDefaultForm();
  assert.equal(form.start, DEFAULT_START_DATE);
  assert.equal(form.start, "2018-01-01");
  assert.equal(form.capital, DEFAULT_CAPITAL);
  assert.equal(form.capital, "100000");
  assert.equal(form.riskPct, DEFAULT_RISK_PCT);
  assert.equal(form.riskPct, "1");
  assert.equal(form.timeframe, "1d");
  // No fee option is preselected: the run must declare costs explicitly.
  assert.equal(form.feesMode, "");
  assert.equal(form.slippage, "");
  assert.equal(form.maxLeverage, "1");
  assert.deepEqual(form.parameters, {});
});

test("no fee selected is refused with the trading-costs error", () => {
  const errors = errorsOf({ feesMode: "" });
  assert.equal(errors.fees, "Declare the trading costs");
});

test("risk per trade is required and converted from percent to fraction", () => {
  assert.equal(payloadOf({ riskPct: "1" }).risk_per_trade_pct, 0.01);
  assert.equal(payloadOf({ riskPct: "2.5" }).risk_per_trade_pct, 0.025);
  assert.equal(payloadOf({ riskPct: "0.1" }).risk_per_trade_pct, 0.001);
  for (const bad of ["", "0", "-1", "100", "150", "abc", "5%", "Infinity", "0x10"]) {
    const errors = errorsOf({ riskPct: bad });
    assert.match(errors.riskPct ?? "", /Risk per trade must be above 0 % and below 100 %/, bad);
  }
  // A value whose fraction underflows to 0 is refused, not sent as 0.
  assert.match(errorsOf({ riskPct: "5e-324" }).riskPct ?? "", /too small/);
});

test("leverage defaults come from the asset class of the symbol", () => {
  assert.equal(defaultLeverageForCategory("forex"), "30");
  assert.equal(defaultLeverageForCategory("indices"), "20");
  assert.equal(defaultLeverageForCategory("metals"), "10");
  assert.equal(defaultLeverageForCategory("energy"), "10");
  assert.equal(defaultLeverageForCategory("commodities"), "10");
  assert.equal(defaultLeverageForCategory("equity"), "5");
  assert.equal(defaultLeverageForCategory("stocks"), "5");
  assert.equal(defaultLeverageForCategory("crypto"), "2");
  assert.equal(defaultLeverageForCategory("other"), "1");
  assert.equal(defaultLeverageForCategory(null), "1");

  const categories = {
    forex: ["EURUSD", "USDJPY"],
    indices: ["NAS100", "US500"],
    metals: ["XAUUSD"],
    equity: ["AAPL", "MSFT"],
    crypto: ["BTCUSD"],
  };
  assert.equal(categoryForSymbol(categories, "nas100"), "indices");
  assert.equal(defaultLeverageForSymbol("NAS100", categories), "20");
  assert.equal(defaultLeverageForSymbol("EURUSD", categories), "30");
  assert.equal(defaultLeverageForSymbol("XAUUSD", categories), "10");
  assert.equal(defaultLeverageForSymbol("AAPL", categories), "5");
  assert.equal(defaultLeverageForSymbol("BTCUSD", categories), "2");
  assert.equal(defaultLeverageForSymbol("UNKNOWN", categories), "1");
});

test("fees: zero / custom / strategy default", () => {
  assert.equal(payloadOf({ feesMode: "zero" }).fees, "zero");

  // Rate is entered in percent per side and sent as a fraction.
  assert.deepEqual(
    payloadOf({ feesMode: "custom", feeRatePct: "0.05", feeFlat: "1.5" }).fees,
    { rate: 0.0005, flat_per_trade: 1.5 },
  );
  // Either side alone is accepted; blank optional keys are not sent.
  assert.deepEqual(payloadOf({ feesMode: "custom", feeRatePct: "0.1" }).fees, { rate: 0.001 });
  assert.deepEqual(payloadOf({ feesMode: "custom", feeFlat: "2" }).fees, { flat_per_trade: 2 });
  assert.deepEqual(
    payloadOf({ feesMode: "custom", feeRatePct: "0", feeFlat: "0" }).fees,
    { rate: 0, flat_per_trade: 0 },
  );

  // Custom without any value must still declare costs.
  assert.match(
    errorsOf({ feesMode: "custom" }).fees ?? "",
    /Declare the trading costs/,
  );
  for (const bad of ["-0.1", "abc", "1e999", "0x10"]) {
    assert.match(
      errorsOf({ feesMode: "custom", feeRatePct: bad }).feeRatePct ?? "",
      /Fee rate must be a number of 0 or more/,
      bad,
    );
    assert.match(
      errorsOf({ feesMode: "custom", feeFlat: bad }).feeFlat ?? "",
      /Flat fee must be a number of 0 or more/,
      bad,
    );
  }
});

test("strategy default fees are omitted only when the strategy declares a fee key", () => {
  assert.equal(hasStrategyFeeDefaults({ fee_rate: 0.0002 }), true);
  assert.equal(hasStrategyFeeDefaults({ fee_flat_per_trade: 1 }), true);
  assert.equal(hasStrategyFeeDefaults({ fee_model: "x" }), true);
  assert.equal(hasStrategyFeeDefaults({ period: 14, fee_rate: null }), false);
  assert.equal(hasStrategyFeeDefaults({ period: 14 }), false);
  assert.equal(hasStrategyFeeDefaults({}), false);
  assert.equal(hasStrategyFeeDefaults(null), false);

  // Allowed: `fees` is omitted from the payload entirely.
  const omitted = payloadOf({ feesMode: "strategy" }, { strategyFeeDefaults: true });
  assert.equal("fees" in omitted, false);

  // Not allowed: refused with the same trading-costs error.
  assert.equal(errorsOf({ feesMode: "strategy" }).fees, "Declare the trading costs");
  assert.equal(
    errorsOf({ feesMode: "strategy" }, { strategyFeeDefaults: false }).fees,
    "Declare the trading costs",
  );
});

test("slippage choices map to the accepted shape; bps requires a value", () => {
  const unspecified = payloadOf({});
  assert.equal("slippage" in unspecified, false);
  assert.equal("slippage_bps" in unspecified, false);

  for (const choice of ["none", "spread", "auto"] as const) {
    const payload = payloadOf({ slippage: choice, slippageBps: "3" });
    assert.equal(payload.slippage, choice);
    assert.equal("slippage_bps" in payload, false, "bps must not ride along with another model");
  }

  const bps = payloadOf({ slippage: "bps", slippageBps: "1.5" });
  assert.equal(bps.slippage, "bps");
  assert.equal(bps.slippage_bps, 1.5);

  assert.equal(payloadOf({ slippage: "bps", slippageBps: "0" }).slippage_bps, 0);

  for (const bad of ["", "-1", "abc", "1e999", "0x10"]) {
    assert.match(
      errorsOf({ slippage: "bps", slippageBps: bad }).slippageBps ?? "",
      /basis points/,
      bad,
    );
  }
});

test("invalid numbers are refused: capital, leverage, position size", () => {
  for (const bad of ["", "0", "-100", "abc", "1,000", "Infinity", "1e999"]) {
    assert.match(
      errorsOf({ capital: bad }).capital ?? "",
      /Starting capital must be a number greater than 0/,
      bad,
    );
  }
  for (const bad of ["", "0", "-2", "abc"]) {
    assert.match(
      errorsOf({ maxLeverage: bad }).maxLeverage ?? "",
      /Max leverage must be a number greater than 0/,
      bad,
    );
  }
  for (const bad of ["0", "-2", "abc"]) {
    assert.match(
      errorsOf({ maxPositionPct: bad }).maxPositionPct ?? "",
      /Max position must be a number greater than 0/,
      bad,
    );
  }
  // Blank max position is the documented "bounded by leverage" default.
  assert.equal("max_position_pct" in payloadOf({ maxPositionPct: "" }), false);
  assert.equal(payloadOf({ maxPositionPct: "1.5" }).max_position_pct, 1.5);
});

test("strategy and symbols are required; symbols are canonicalised and deduped", () => {
  assert.match(errorsOf({ strategy: "  " }).strategy ?? "", /Select a strategy/);
  assert.match(errorsOf({ symbols: " , " }).symbols ?? "", /Enter at least one symbol/);
  assert.deepEqual(payloadOf({ symbols: " nas100, nas100 ,  EURUSD " }).symbols, [
    "NAS100",
    "EURUSD",
  ]);
});

test("dates: valid ISO accepted, inverted range refused, blank end allowed", () => {
  const payload = payloadOf({ start: "2018-01-01", end: "2026-12-01" });
  assert.equal(payload.start, "2018-01-01");
  assert.equal(payload.end, "2026-12-01");

  assert.equal(payloadOf({ start: "", end: "" }).start, "");
  assert.match(errorsOf({ start: "01/02/2018" }).start ?? "", /valid start date/);
  assert.match(errorsOf({ start: "2018-02-30" }).start ?? "", /valid start date/);
  assert.match(errorsOf({ end: "2026-13-01" }).end ?? "", /valid end date/);
  assert.match(
    errorsOf({ start: "2026-12-02", end: "2026-12-01" }).end ?? "",
    /End date must be on or after the start date/,
  );
});

test("modeling resolution: 1m when available, else finest available, else timeframe", () => {
  assert.deepEqual(modelingTimeframes("4h"), ["tick", "s1", "1m", "5m", "15m", "30m", "1h", "4h"]);
  assert.deepEqual(modelingTimeframes("bogus"), []);

  const withMinute = ["1m", "5m", "15m", "1h", "4h", "1d"];
  assert.equal(defaultModelingResolution("1d", withMinute), "1m");
  assert.equal(defaultModelingResolution("1h", withMinute), "1m");
  assert.equal(defaultModelingResolution("15m", withMinute), "1m");
  assert.equal(defaultModelingResolution("1d", ["1h", "4h", "1d"]), "1h");
  assert.equal(defaultModelingResolution("1d", ["4h", "1d"]), "4h");
  assert.equal(defaultModelingResolution("1d", ["1d"]), "1d");
  assert.equal(defaultModelingResolution("1d"), "1d");
  assert.equal(defaultModelingResolution("1d", []), "1d");
  assert.equal(defaultModelingResolution("5m", ["1m"]), "1m");
  assert.equal(defaultModelingResolution("s1", ["tick", "s1"]), "tick");
  assert.equal(defaultModelingResolution("tick", ["tick"]), "tick");

  assert.equal(
    payloadOf({ timeframe: "1h", modelingResolution: "1m" }).modeling_resolution,
    "1m",
  );
  // Coarser than the backtest timeframe is refused.
  assert.match(
    errorsOf({ timeframe: "1h", modelingResolution: "4h" }).modelingResolution ?? "",
    /coarser/,
  );
  // Blank modeling resolution is omitted (backend default).
  assert.equal("modeling_resolution" in payloadOf({ modelingResolution: "" }), false);
});

test("data coverage lookup finds the symbol and timeframe range", () => {
  const entries: DataSymbolEntry[] = [
    { symbol: "NAS100", timeframe: "1m", path: "a", size_mb: 1, source: "dukascopy", start: "2019-01-01", end: "2026-06-01" },
    { symbol: "NAS100", timeframe: "1h", path: "b", size_mb: 1, source: "dukascopy", start: "2015-01-01", end: "2026-12-01" },
    { symbol: "EURUSD", timeframe: "1h", path: "c", size_mb: 1, source: "dukascopy", start: "2010-01-01", end: "2026-01-01" },
  ];
  const coverage = findSymbolCoverage(entries, "nas100", "1h");
  assert.ok(coverage);
  assert.equal(coverage.start, "2015-01-01");
  assert.equal(coverage.end, "2026-12-01");
  assert.equal(coverage.timeframeStart, "2015-01-01");
  assert.equal(coverage.timeframeEnd, "2026-12-01");
  assert.deepEqual(coverage.timeframes.sort(), ["1h", "1m"]);
  // Unknown timeframe falls back to the symbol-wide range and no exact match.
  const otherTf = findSymbolCoverage(entries, "NAS100", "4h");
  assert.ok(otherTf);
  assert.equal(otherTf.timeframeStart, null);
  assert.equal(findSymbolCoverage(entries, "UNKNOWN", "1h"), null);
  assert.equal(findSymbolCoverage(entries, "", "1h"), null);
});

test("a negative strategy parameter is sent, a negative capital is not", () => {
  // short_term_reversal ships entry_threshold -0.05; the untouched form refused it.
  const parameter = (value: string) => ({
    parameters: { entry_threshold: { kind: "number" as const, value } },
  });
  assert.equal(payloadOf(parameter("-0.05")).parameters?.entry_threshold, -0.05);
  assert.equal(payloadOf(parameter(" -.5e-1 ")).parameters?.entry_threshold, -0.05);
  for (const text of ["-", "--1", "-+1", "-5abc"]) {
    assert.match(errorsOf(parameter(text)).parameters?.entry_threshold ?? "", /valid number/, text);
  }
  assert.ok(errorsOf({ capital: "-1000" }).capital);
});

test("strategy parameters: defaults, bools, numbers and resets", () => {
  const defaults = {
    period: 20,
    use_filter: true,
    mode: "fast",
    optional: null,
  };
  const inputs = initialParameterInputs(defaults);
  assert.deepEqual(inputs, {
    period: { kind: "number", value: "20" },
    use_filter: { kind: "boolean", value: true },
    mode: { kind: "string", value: "fast" },
    optional: { kind: "null", value: "" },
  });

  const payload = payloadOf({ parameters: inputs });
  assert.deepEqual(payload.parameters, {
    period: 20,
    use_filter: true,
    mode: "fast",
  });

  const invalid = errorsOf({
    parameters: { ...inputs, period: { kind: "number", value: "20x" } },
  });
  assert.match(invalid.parameters?.period ?? "", /Parameter 'period' must be a valid number/);

  const edited = errorsOf({
    parameters: { ...inputs, period: { kind: "number", value: "" } },
  });
  assert.match(edited.parameters?.period ?? "", /valid number/);
});

test("rules are built through lib/backtestRules and validation errors surface inline", () => {
  const withRules = payloadOf({
    rules: { ...EMPTY_RULES_FORM, lossBreakerEnabled: true, dailyLossPct: "5", maxDrawdownPct: "20" },
  });
  assert.deepEqual(withRules.rules, {
    loss_breaker: { daily_loss_fraction: 0.05, max_drawdown_fraction: 0.2, flatten_on_trip: false },
  });
  assert.equal("rules" in payloadOf({}), false);

  const invalid = errorsOf({
    rules: { ...EMPTY_RULES_FORM, lossBreakerEnabled: true, dailyLossPct: "0" },
  });
  assert.match(invalid.rules ?? "", /must be a positive number/);
});

test("every payload names the native engine", () => {
  assert.equal(payloadOf({}).engine, "native");
});

test("summary line and short capital formatting", () => {
  assert.equal(formatCapitalShort("100000"), "$100k");
  assert.equal(formatCapitalShort("250000"), "$250k");
  assert.equal(formatCapitalShort("1500000"), "$1.5M");
  assert.equal(formatCapitalShort("1500"), "$1.5k");
  assert.equal(formatCapitalShort("500"), "$500");
  assert.equal(formatCapitalShort("abc"), "$—");
  assert.equal(
    formatBacktestSummary(baseForm({ symbols: "NAS100", timeframe: "1h", start: "2018-01-01", end: "2026-12-01" })),
    "NAS100 · 1h · 2018-01-01 → 2026-12-01 · $100k",
  );
  assert.equal(
    formatBacktestSummary(baseForm({ symbols: "AAPL, MSFT, NVDA", end: "" })),
    "AAPL +2 · 1h · 2018-01-01 → latest · $100k",
  );
  assert.equal(
    formatBacktestSummary(baseForm({ symbols: "", timeframe: "1d", start: "", end: "" })),
    "No symbol · 1d · earliest → latest · $100k",
  );
});

test("explicit cost fields replace conflicting strategy cost parameters", () => {
  const costParameters = {
    fee_rate: { kind: "number" as const, value: "0.0002" },
    fee_flat_per_trade: { kind: "number" as const, value: "1" },
    fee_model: { kind: "string" as const, value: "maker" },
    fees: { kind: "string" as const, value: "zero" },
    slippage: { kind: "string" as const, value: "spread" },
    slippage_bps: { kind: "number" as const, value: "3" },
    slippage_defaults: { kind: "string" as const, value: "fx=1" },
    period: { kind: "number" as const, value: "20" },
  };

  // Unspecified slippage keeps the strategy's slippage parameters.
  const zero = payloadOf({ feesMode: "zero", parameters: costParameters });
  assert.equal(zero.fees, "zero");
  assert.deepEqual(zero.parameters, {
    slippage: "spread",
    slippage_bps: 3,
    slippage_defaults: "fx=1",
    period: 20,
  });

  const custom = payloadOf({
    feesMode: "custom",
    feeRatePct: "0.02",
    parameters: costParameters,
  });
  assert.deepEqual(custom.fees, { rate: 0.0002 });
  assert.deepEqual(custom.parameters, {
    slippage: "spread",
    slippage_bps: 3,
    slippage_defaults: "fx=1",
    period: 20,
  });

  // Strategy default omits `fees` and sends the strategy's own fee parameters.
  const strategy = payloadOf(
    { feesMode: "strategy", parameters: costParameters },
    { strategyFeeDefaults: true },
  );
  assert.equal("fees" in strategy, false);
  assert.equal(strategy.parameters?.fee_rate, 0.0002);
  assert.equal(strategy.parameters?.fee_model, "maker");

  // An explicit slippage field owns the whole slippage parameter group.
  const explicitSlippage = payloadOf({
    feesMode: "zero",
    parameters: costParameters,
    slippage: "bps",
    slippageBps: "2.5",
  });
  assert.equal(explicitSlippage.slippage, "bps");
  assert.equal(explicitSlippage.slippage_bps, 2.5);
  assert.deepEqual(explicitSlippage.parameters, { period: 20 });

  // Replaced cost parameters are not validated because they are not sent.
  const ignored = payloadOf({
    feesMode: "zero",
    parameters: {
      ...costParameters,
      fee_rate: { kind: "number", value: "not-a-number" },
    },
  });
  assert.equal(ignored.parameters?.fee_rate, undefined);
  assert.equal(ignored.parameters?.period, 20);

  // With the strategy's own fee it is still validated like any parameter.
  const invalidStrategyCost = errorsOf(
    {
      feesMode: "strategy",
      parameters: {
        ...costParameters,
        fee_rate: { kind: "number", value: "not-a-number" },
      },
    },
    { strategyFeeDefaults: true },
  );
  assert.match(invalidStrategyCost.parameters?.fee_rate ?? "", /valid number/);
});

function makeStrategy(overrides: Partial<StrategyMeta> = {}): StrategyMeta {
  return {
    slug: "example-sma",
    name: "Example SMA",
    version: "1.0.0",
    file: "strategies/example_sma/example_sma.py",
    created_at: "2026-01-01T00:00:00Z",
    source_url: "",
    notes: "",
    tags: {},
    type: [],
    source: "",
    asset_class: [],
    complexity: "",
    engine: "native",
    parameters: { period: 20 },
    backtest_count: 0,
    best_sharpe: null,
    ...overrides,
  };
}

function makeInfo(overrides: Partial<BacktestInfo> = {}): BacktestInfo {
  return {
    id: "bt_123",
    title: "Old run",
    notes: "",
    strategy: "example-sma",
    strategy_slug: "example-sma",
    strategy_display_name: "Example SMA",
    strategy_file: "strategies/example_sma/example_sma.py",
    engine: "native",
    symbols: ["NAS100", "AAPL"],
    timeframe: { start: "2020-01-01T00:00:00+00:00", end: "2025-06-30T21:00:00+00:00" },
    data_timeframe: "1h",
    timeframes: ["1h"],
    initial_capital: 50000,
    created_at: "2026-01-02T00:00:00Z",
    trade_count: 10,
    parameters: {},
    has_equity_curve: true,
    has_indicators: false,
    ...overrides,
  };
}

test("prefillFromBacktest maps an old run's settings and costs", () => {
  const info = makeInfo({
    risk_config: {
      risk_per_trade_pct: 0.02,
      max_position_exposure_pct: 1.5,
      max_leverage: 20,
      modeling_resolution: "1m",
    },
    parameters: {
      period: 30,
      use_filter: false,
      fee_rate: 0.0005,
      fee_flat_per_trade: 1,
      slippage: "bps",
      slippage_bps: 2.5,
    },
  });
  const prefill = prefillFromBacktest(info, [makeStrategy()]);
  assert.equal(prefill.patch.strategy, "strategies/example_sma/example_sma.py");
  assert.equal(prefill.patch.symbols, "NAS100, AAPL");
  assert.equal(prefill.patch.timeframe, "1h");
  assert.equal(prefill.patch.start, "2020-01-01");
  assert.equal(prefill.patch.end, "2025-06-30");
  assert.equal(prefill.patch.capital, "50000");
  assert.equal(prefill.patch.riskPct, "2");
  assert.equal(prefill.patch.maxPositionPct, "1.5");
  assert.equal(prefill.patch.maxLeverage, "20");
  assert.equal(prefill.patch.modelingResolution, "1m");
  assert.equal(prefill.patch.feesMode, "custom");
  assert.equal(prefill.patch.feeRatePct, "0.05");
  assert.equal(prefill.patch.feeFlat, "1");
  assert.equal(prefill.patch.slippage, "bps");
  assert.equal(prefill.patch.slippageBps, "2.5");
  assert.equal(prefill.leveragePrefilled, true);
  assert.equal(prefill.modelingPrefilled, true);
  assert.deepEqual(prefill.parameterOverrides, {
    period: 30,
    use_filter: false,
  });
});

test("prefillFromBacktest flags a run whose rule set could not be rebuilt", () => {
  const recorded = prefillFromBacktest(
    makeInfo({ rules: { loss_breaker: { enabled: true, daily_loss_fraction: 0.03 } } }),
    [makeStrategy()],
  );
  assert.equal(recorded.patch.rules?.lossBreakerEnabled, true);
  assert.equal(recorded.rulesUnrecoverable, false);
  assert.equal(recorded.rulesRebuilt, false);

  const rebuilt = prefillFromBacktest(
    makeInfo({ rules: { loss_breaker: { enabled: true } }, rules_rebuilt: true }),
    [makeStrategy()],
  );
  assert.equal(rebuilt.patch.rules?.lossBreakerEnabled, true);
  assert.equal(rebuilt.rulesRebuilt, true);

  const lost = prefillFromBacktest(
    makeInfo({ rules: {}, rules_unrecoverable: true }),
    [makeStrategy()],
  );
  assert.equal(lost.patch.rules, undefined);
  assert.equal(lost.rulesUnrecoverable, true);
});

test("the re-run form warns when the old run's rules could not be rebuilt", () => {
  const source = readFileSync(new URL("../src/pages/NewBacktestPage.tsx", import.meta.url), "utf8");
  assert.match(source, /prefill\?\.rulesUnrecoverable \?/);
  assert.match(source, /rules could not be rebuilt/);
  assert.match(source, /prefill\?\.rulesRebuilt \?/);
  assert.match(source, /rebuilt from the\s+values it resolved/);
});

test("prefillFromBacktest handles zero fees, strategy fee params and missing risk config", () => {
  const zeroFees = prefillFromBacktest(
    makeInfo({
      parameters: { fees: "zero", slippage: "zero" },
    }),
    [makeStrategy()],
  );
  assert.equal(zeroFees.patch.feesMode, "zero");
  assert.equal(zeroFees.patch.slippage, "none");
  assert.equal(zeroFees.leveragePrefilled, false);
  assert.equal(zeroFees.modelingPrefilled, false);
  assert.equal("maxLeverage" in zeroFees.patch, false);
  assert.deepEqual(zeroFees.parameterOverrides, {});

  // A run with no cost keys stays unselected so the form demands a declaration.
  const noCosts = prefillFromBacktest(makeInfo(), [makeStrategy()]);
  assert.equal("feesMode" in noCosts.patch, false);
  assert.equal("slippage" in noCosts.patch, false);

  const feeModel = prefillFromBacktest(
    makeInfo({ parameters: { fee_model: "custom-model" } }),
    [makeStrategy()],
  );
  assert.equal(feeModel.patch.feesMode, "strategy");
  assert.deepEqual(feeModel.parameterOverrides, {});

  const zeroRate = prefillFromBacktest(
    makeInfo({ parameters: { fee_rate: 0 } }),
    [makeStrategy()],
  );
  assert.equal(zeroRate.patch.feesMode, "custom");
  assert.equal(zeroRate.patch.feeRatePct, "0");

  // Precision noise from fraction -> percent is trimmed.
  assert.equal(
    prefillFromBacktest(
      makeInfo({ risk_config: { risk_per_trade_pct: 0.01, modeling_resolution: "open_close" } }),
      [makeStrategy()],
    ).patch.riskPct,
    "1",
  );
  const openClose = prefillFromBacktest(
    makeInfo({ risk_config: { modeling_resolution: "open_close" } }),
    [makeStrategy()],
  );
  assert.equal(openClose.modelingPrefilled, false);
  assert.equal("modelingResolution" in openClose.patch, false);
});

test("overlayParameterPrefill only overlays matching existing parameter types", () => {
  const inputs = {
    period: { kind: "number" as const, value: "20" },
    use_filter: { kind: "boolean" as const, value: true },
    mode: { kind: "string" as const, value: "fast" },
    optional: { kind: "null" as const, value: "" },
  };
  const merged = overlayParameterPrefill(inputs, {
    period: 50,
    use_filter: false,
    mode: 123,
    optional: null,
    unknown: "ignored",
  });
  assert.deepEqual(merged, {
    period: { kind: "number", value: "50" },
    use_filter: { kind: "boolean", value: false },
    mode: { kind: "string", value: "fast" },
    optional: { kind: "null", value: "" },
  });
  assert.deepEqual(overlayParameterPrefill(inputs, null), inputs);
});

test("storage options default to a daily curve without indicators and are not sent", () => {
  const form = createDefaultForm();
  assert.equal(form.equityResolution, "daily");
  assert.equal(form.keepIndicators, false);
  const payload = payloadOf({});
  assert.equal("equity_resolution" in payload, false);
  assert.equal("keep_indicators" in payload, false);
});

test("storage overrides are sent in the payload", () => {
  const payload = payloadOf({ equityResolution: "full", keepIndicators: true });
  assert.equal(payload.equity_resolution, "full");
  assert.equal(payload.keep_indicators, true);
});

test("re-running a backtest starts from the default storage options", () => {
  const prefill = prefillFromBacktest({ parameters: {} } as unknown as BacktestInfo, []);
  const form = { ...createDefaultForm(), ...prefill.patch };
  assert.equal(form.equityResolution, "daily");
  assert.equal(form.keepIndicators, false);
});
