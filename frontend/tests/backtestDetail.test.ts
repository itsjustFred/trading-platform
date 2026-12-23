import assert from "node:assert/strict";
import test from "node:test";

import type { BacktestInfo, Trade } from "../src/api/types.ts";
import {
  breakerCountersFromStats,
  capmBenchmarkFor,
  exitReasonView,
  extractBacktestConfig,
  extractRuleSummary,
  isNoBenchmarkDataError,
  parseBacktestDetailTab,
  parseTradePage,
  toEquityPoints,
  tradePnlTexts,
  tradeRowView,
} from "../src/lib/backtestDetail.ts";

function makeInfo(overrides: Partial<BacktestInfo> = {}): BacktestInfo {
  return {
    id: "bt_1",
    title: "Run",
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

function makeTrade(overrides: Partial<Trade> = {}): Trade {
  return {
    nr: 7,
    symbol: "NAS100",
    direction: "long",
    entry_time: 1_700_000_000,
    entry_time_iso: "2023-11-14T22:13:20Z",
    entry_price: 15000,
    exit_time: 1_700_003_600,
    exit_time_iso: "2023-11-14T23:13:20Z",
    exit_price: 15050.5,
    quantity: 1,
    pnl: 125.5,
    pnl_pct: 0.84,
    duration: "1h",
    ...overrides,
  };
}

test("toEquityPoints sorts, dedupes (last wins) and drops non-finite points", () => {
  const out = toEquityPoints([
    { time: 3, equity: "103" },
    { time: 1, equity: 100 },
    { time: 2, equity: "nan" },
    { time: 3, equity: 104 },
    { time: "x", equity: 99 },
    null,
  ]);
  assert.deepEqual(out, [
    { time: 1, equity: 100 },
    { time: 3, equity: 104 },
  ]);
  assert.deepEqual(toEquityPoints(undefined), []);
});

test("loss_breaker exit reason is a warning badge with the flatten tooltip", () => {
  const view = exitReasonView("loss_breaker");
  assert.equal(view.tone, "warning");
  assert.equal(view.label, "Loss breaker");
  assert.equal(view.title, "closed by the loss breaker (flatten on trip)");

  assert.deepEqual(exitReasonView(""), { label: "—", tone: "neutral" });
  assert.equal(exitReasonView("custom_reason").label, "Custom reason");
});

test("tradeRowView maps direction, timestamps, prices and exit reason", () => {
  const trade = makeTrade({
    exits: [{ time: 1, price: 15050, quantity: 1, reason: "loss_breaker" }],
  });
  const row = tradeRowView(trade);
  assert.equal(row.nr, 7);
  assert.equal(row.direction, "LONG");
  assert.equal(row.entryTime, "2023-11-14 22:13");
  assert.equal(row.exitTime, "2023-11-14 23:13");
  assert.equal(row.entryPrice, 15000);
  assert.equal(row.exitPrice, 15050.5);
  assert.equal(row.exitReasonLabel, "Loss breaker");
  assert.equal(row.exitReasonTone, "warning");
  assert.equal(row.exitReasonTitle, "closed by the loss breaker (flatten on trip)");
  assert.deepEqual(tradePnlTexts(row), { pnl: "+$125.50", pnlPct: "+0.84%" });
});

test("tradeRowView marks unmeasured fields with the em dash", () => {
  const row = tradeRowView(
    makeTrade({ entry_price: null as unknown as number, pnl_pct: Number.NaN }),
  );
  assert.equal(row.entryPrice, null);
  assert.deepEqual(tradePnlTexts(row), { pnl: "+$125.50", pnlPct: "—" });
});

test("breakerCountersFromStats reads only numeric rule counters", () => {
  const counters = breakerCountersFromStats({
    loss_breaker_trips: 2,
    loss_breaker_refused_entries: 5,
    broker_volume_refusals: 1,
    broker_volume_dropped: 3,
    loss_breaker_other: "nope",
    sharpe: 1.2,
  });
  assert.deepEqual(
    counters.map((entry) => [entry.key, entry.label, entry.value]),
    [
      ["broker_volume_dropped", "Broker volume dropped", 3],
      ["broker_volume_refusals", "Broker volume refusals", 1],
      ["loss_breaker_refused_entries", "Loss breaker refused entries", 5],
      ["loss_breaker_trips", "Loss breaker trips", 2],
    ],
  );
  assert.deepEqual(breakerCountersFromStats(null), []);
});

test("rule summary: no rules is none, counters without rules is unknown", () => {
  assert.equal(extractRuleSummary(makeInfo({ rules: {} })).kind, "none");
  assert.equal(extractRuleSummary(makeInfo({ rules: { something_else: 1 } })).kind, "unknown");
  assert.equal(
    extractRuleSummary(makeInfo({ rules: {} }), { loss_breaker_trips: 1 }).kind,
    "unknown",
  );
  assert.equal(extractRuleSummary(makeInfo()).kind, "none");
});

test("rule summary reads configured loss breaker and broker volume fractions", () => {
  const summary = extractRuleSummary(
    makeInfo({
      rules: {
        loss_breaker: {
          enabled: true,
          daily_loss_fraction: 0.05,
          max_drawdown_fraction: 1,
          flatten_on_trip: true,
        },
        broker_volume: { mode: "round_up", min_volume: 0.01, volume_step: 0.01 },
      },
    }),
  );
  assert.equal(summary.kind, "configured");
  assert.deepEqual(summary.lossBreaker, {
    enabled: true,
    dailyLossPct: 5,
    maxDrawdownPct: null,
    flattenOnTrip: true,
  });
  assert.deepEqual(summary.brokerVolume, {
    mode: "round_up",
    minVolume: 0.01,
    volumeStep: 0.01,
  });
});

test("rule summary defaults broker volume mode and keeps unset limits off", () => {
  const summary = extractRuleSummary(
    makeInfo({ rules: { loss_breaker: { enabled: true, daily_loss_fraction: 1, max_drawdown_fraction: 1 } } }),
  );
  assert.equal(summary.lossBreaker?.enabled, false);
  assert.equal(summary.lossBreaker?.dailyLossPct, null);
  assert.equal(summary.lossBreaker?.maxDrawdownPct, null);

  const volumeOnly = extractRuleSummary(makeInfo({ rules: { broker_volume: {} } }));
  assert.deepEqual(volumeOnly.brokerVolume, { mode: "refuse", minVolume: null, volumeStep: null });
});

test("config summary extracts risk, costs, parameters and resolved slippage", () => {
  const config = extractBacktestConfig(
    makeInfo({
      risk_config: {
        risk_per_trade_pct: 0.01,
        max_position_exposure_pct: 1.5,
        max_leverage: 20,
        modeling_resolution: "1m",
      },
      parameters: { zeta: 1, alpha: "x" },
      rules: { loss_breaker: { daily_loss_fraction: 0.05 } },
    }),
  );
  assert.equal(config.strategy, "Example SMA");
  assert.deepEqual(config.symbols, ["NAS100", "AAPL"]);
  assert.equal(config.timeframe, "1h");
  assert.equal(config.start, "2020-01-01");
  assert.equal(config.end, "2025-06-30");
  assert.equal(config.capital, 50000);
  assert.equal(config.riskPerTradePct, 1);
  assert.equal(config.maxPositionPct, 150);
  assert.equal(config.maxLeverage, 20);
  assert.equal(config.modelingResolution, "1m");
  assert.equal(config.fees, null);
  assert.deepEqual(config.parameters, [
    { key: "alpha", value: "x" },
    { key: "zeta", value: "1" },
  ]);
  assert.equal(config.rules.kind, "configured");

  const costs = extractBacktestConfig(
    makeInfo({
      parameters: {
        fee_rate: 0.0005,
        fee_flat_per_trade: 2,
        slippage: "bps",
        slippage_bps: 3,
        zeta: 1,
      },
    }),
  );
  assert.equal(costs.fees, "0.050% of notional + $2 flat per trade");
  assert.equal(costs.slippage, "bps · 3 bps");
  assert.deepEqual(costs.parameters, [{ key: "zeta", value: "1" }]);

  const resolved = extractBacktestConfig(
    makeInfo({
      rules: {},
      slippage: {
        models: {
          AAPL: { model: "fixed_bps", bps: 2 },
          NAS100: { model: "fixed_bps", bps: 2 },
        },
      },
    }),
  );
  assert.equal(resolved.slippage, "AAPL: fixed_bps @ 2 bps · NAS100: fixed_bps @ 2 bps");

  const spread = extractBacktestConfig(
    makeInfo({
      rules: {},
      slippage: {
        models: {
          EURUSD: { model: "bar_spread", default_bps: 2, spread_source: "quote_columns" },
          USDJPY: { model: "none", reason: "explicit_opt_out" },
        },
      },
    }),
  );
  assert.equal(
    spread.slippage,
    "EURUSD: bar_spread default 2 bps (quote_columns) · USDJPY: None",
  );
});

test("detail URL params only accept known tabs and positive page numbers", () => {
  assert.equal(parseBacktestDetailTab("capm"), "capm");
  assert.equal(parseBacktestDetailTab("config"), "config");
  assert.equal(parseBacktestDetailTab("nope"), "trades");
  assert.equal(parseBacktestDetailTab(null), "trades");

  assert.equal(parseTradePage("3"), 3);
  assert.equal(parseTradePage("0"), 1);
  assert.equal(parseTradePage("-4"), 1);
  assert.equal(parseTradePage("abc"), 1);
});

test("CAPM regresses against SPY by default, never against the traded instrument", () => {
  // The defect: with no pick the backend defaulted to the traded symbol, so
  // CAPM ran against itself ("No data for XAUUSD").
  assert.equal(capmBenchmarkFor("", ["XAUUSD"]), "SPY");
  assert.equal(capmBenchmarkFor("", []), "SPY");
  assert.equal(capmBenchmarkFor("", ["spy"]), "QQQ");
});

test("an explicit benchmark pick wins over the default", () => {
  assert.equal(capmBenchmarkFor("GLD", ["XAUUSD"]), "GLD");
  assert.equal(capmBenchmarkFor("  TLT ", ["SPY"]), "TLT");
});

test("a 404 from the CAPM endpoint means no benchmark data, not a failure", () => {
  assert.equal(isNoBenchmarkDataError({ status: 404, message: "No data for SPY" }), true);
  assert.equal(isNoBenchmarkDataError({ status: 500 }), false);
  assert.equal(isNoBenchmarkDataError(new Error("boom")), false);
  assert.equal(isNoBenchmarkDataError(null), false);
});
