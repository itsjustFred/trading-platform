import assert from "node:assert/strict";
import test from "node:test";

import type { OHLCVBar, Trade } from "../src/api/types.ts";
import {
  formatTradePnlSummary,
  buildRiskMathNarrative,
  formatTradeMetaValue,
  indicatorIsPanel,
  isMissingOHLCVDetail,
  resolveRequestedTradeNr,
  sanitizeOHLCVBars,
  sourceButtonLabel,
  tradeSummaryTone,
} from "../src/lib/tradeReplay.ts";

function bar(overrides: Partial<OHLCVBar> & { time: unknown }): OHLCVBar {
  return { open: 1, high: 2, low: 0.5, close: 1.5, volume: 10, ...overrides } as OHLCVBar;
}

function trade(overrides: Partial<Trade>): Trade {
  return { nr: 1, symbol: "EURUSD", direction: "LONG", pnl: 10, ...overrides } as Trade;
}

test("a MISSING_OHLCV detail is recognised only when it names a symbol and timeframe", () => {
  assert.equal(
    isMissingOHLCVDetail({ code: "MISSING_OHLCV", symbol: "EURUSD", timeframe: "1h", message: "m" }),
    true,
  );
  assert.equal(isMissingOHLCVDetail({ code: "MISSING_OHLCV", symbol: "EURUSD" }), false);
  assert.equal(isMissingOHLCVDetail({ code: "OTHER", symbol: "EURUSD", timeframe: "1h" }), false);
  assert.equal(isMissingOHLCVDetail("MISSING_OHLCV"), false);
  assert.equal(isMissingOHLCVDetail(null), false);
});

test("the download offer names the source the backend suggests", () => {
  assert.equal(sourceButtonLabel("dukascopy"), "Download from Dukascopy");
  assert.equal(sourceButtonLabel("yfinance"), "Download from Yahoo Finance");
  assert.equal(sourceButtonLabel("dolthub"), "Sync from DoltHub");
  assert.equal(sourceButtonLabel("unknown"), "Download data");
});

test("bars with a non-finite price are dropped rather than drawn as zero", () => {
  const bars = sanitizeOHLCVBars([
    bar({ time: 1700000200, close: Number.NaN }),
    bar({ time: 1700000100 }),
    bar({ time: 1700000100, close: 9 }),
  ]);

  assert.equal(bars.length, 1);
  assert.equal(bars[0].time, 1700000100);
  // Later duplicates replace earlier ones for the same time.
  assert.equal(bars[0].close, 9);
});

test("bars arrive sorted by time, and a missing volume becomes 0", () => {
  const bars = sanitizeOHLCVBars([
    bar({ time: 1700000300, volume: undefined as unknown as number }),
    bar({ time: 1700000100 }),
  ]);
  assert.deepEqual(bars.map((item) => item.time), [1700000100, 1700000300]);
  assert.equal(bars[1].volume, 0);
});

test("a requested trade number that does not exist falls back to the first trade", () => {
  const trades = [trade({ nr: 3 }), trade({ nr: 7 })];

  assert.deepEqual(resolveRequestedTradeNr(trades, 7, 3), { nr: 7, changed: false });
  assert.deepEqual(resolveRequestedTradeNr(trades, 99, 3), { nr: 3, changed: true });
  assert.deepEqual(resolveRequestedTradeNr(trades, Number.NaN, 7), { nr: 7, changed: false });
});

test("metadata values render as readable text, not raw JSON", () => {
  assert.equal(formatTradeMetaValue(null), "—");
  assert.equal(formatTradeMetaValue(true), "True");
  assert.equal(formatTradeMetaValue([1, "a"]), "1, a");
  assert.equal(formatTradeMetaValue(1234), "1,234");
  assert.equal(formatTradeMetaValue({ k: 1 }), "{\"k\":1}");
});

test("the trade summary tone follows direction and the sign of P&L", () => {
  assert.equal(tradeSummaryTone("Direction", trade({ direction: "LONG" })), "success");
  assert.equal(tradeSummaryTone("Direction", trade({ direction: "SHORT" })), "danger");
  assert.equal(tradeSummaryTone("P&L", trade({ pnl: -2 })), "danger");
  assert.equal(tradeSummaryTone("Entry", trade({})), "neutral");
});

test("risk math narration omits what it cannot measure", () => {
  const narrative = buildRiskMathNarrative({
    risk_target_usd: 100,
    position_size: Number.NaN,
    capped_by_max_leverage: true,
  } as Parameters<typeof buildRiskMathNarrative>[0]);

  assert.equal(narrative, "Target Risk: $100.00 | Size capped by max leverage");
});

test("panel placement recognises oscillators by name and keeps overlays on the price pane", () => {
  assert.equal(indicatorIsPanel({ name: "RSI", type: "line" } as never), true);
  assert.equal(indicatorIsPanel({ name: "+DI", type: "line" } as never), true);
  assert.equal(indicatorIsPanel({ name: "EMA 20", type: "line", pane: "main" } as never), false);
});

test("trade P&L summary puts the sign before the dollar and keeps unknowns as dashes", () => {
  assert.equal(formatTradePnlSummary({ pnl: -1030.5, pnl_pct: -1.0305 } as Trade), "-$1,030.50 (-1.03%)");
  assert.equal(formatTradePnlSummary({ pnl: 3000, pnl_pct: 3.9 } as Trade), "+$3,000.00 (+3.90%)");
  assert.equal(formatTradePnlSummary({ pnl: null, pnl_pct: null } as unknown as Trade), "— (—)");
});
