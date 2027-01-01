import assert from "node:assert/strict";
import test from "node:test";

import {
  hasRecordedExit,
  tradeExits,
  buildTradeMarkers,
  buildTradeLine,
  buildTradeSegment,
  centeredRange,
  exitReasonLabel,
  findBarIndex,
  formatAxisUtc,
  formatChartPrice,
  formatR,
  formatSignedMoney,
  formatUtcTime,
  inferPriceDecimals,
  panelDecimals,
  panelGroupKey,
  tradeLevels,
  tradeZoomRange,
  unanchoredFills,
  type ChartTrade,
} from "../src/lib/tradeReplayChart.ts";
import { flattenTradeMeta } from "../src/lib/tradeReplay.ts";

const DAY = 86_400;
const T0 = 1_538_524_800; // 2018-10-03T00:00:00Z
const times = Array.from({ length: 40 }, (_, i) => T0 + i * DAY);

function trade(overrides: Partial<ChartTrade> = {}): ChartTrade {
  return {
    nr: 1,
    symbol: "EURUSD",
    direction: "SHORT",
    entry_time: times[10],
    entry_price: 1.14765,
    exit_time: times[20],
    exit_price: 1.10289,
    exit_reason: "tp",
    pnl: 3000,
    r_multiple: 3,
    ...overrides,
  };
}

test("findBarIndex returns the exact candle, else the last candle before the time", () => {
  assert.deepEqual(findBarIndex(times, times[7]), { index: 7, exact: true });
  assert.deepEqual(findBarIndex(times, times[7] + 3600), { index: 7, exact: false });
  assert.deepEqual(findBarIndex(times, times[0] - 5), { index: 0, exact: false });
  assert.deepEqual(findBarIndex(times, times[39] + DAY * 9), { index: 39, exact: false });
  assert.deepEqual(findBarIndex([], 1), { index: -1, exact: false });
});

test("entry and exit markers sit on the fill candle at the fill price", () => {
  const markers = buildTradeMarkers([trade()], { times, activeNr: 1, decimals: 5 });
  const entry = markers.find((marker) => marker.kind === "entry");
  const exit = markers.find((marker) => marker.kind === "exit");
  assert.ok(entry && exit);
  assert.equal(entry.time, times[10]);
  assert.equal(entry.price, 1.14765);
  assert.equal(entry.exactBar, true);
  assert.equal(exit.time, times[20]);
  assert.equal(exit.price, 1.10289);
});

test("a fill outside its bid candle keeps its real price", () => {
  // The long fills at the ask, above the bid candle's high; the marker must not be clamped.
  const markers = buildTradeMarkers([trade({ direction: "LONG", entry_price: 99_999 })], {
    times,
    activeNr: 1,
    decimals: 2,
  });
  assert.equal(markers.find((marker) => marker.kind === "entry")?.price, 99_999);
});

test("a fill time without a candle is moved to the nearest earlier candle and flagged", () => {
  const markers = buildTradeMarkers([trade({ entry_time: times[10] + 1800 })], { times, activeNr: 1, decimals: 5 });
  const entry = markers.find((marker) => marker.kind === "entry");
  assert.equal(entry?.time, times[10]);
  assert.equal(entry?.exactBar, false);
});

test("long entries point up from below the price, short entries down from above", () => {
  const [shortEntry] = buildTradeMarkers([trade({ direction: "SHORT" })], { times, activeNr: 1, decimals: 5 });
  const [longEntry] = buildTradeMarkers([trade({ direction: "LONG" })], { times, activeNr: 1, decimals: 5 });
  assert.equal(shortEntry.shape, "arrowDown");
  assert.equal(shortEntry.position, "atPriceTop");
  assert.equal(longEntry.shape, "arrowUp");
  assert.equal(longEntry.position, "atPriceBottom");
});

test("only the selected trade carries text; exits are labelled with their reason", () => {
  const trades = [trade({ nr: 1 }), trade({ nr: 2, exit_reason: "stop_loss", pnl: -1000 })];
  const markers = buildTradeMarkers(trades, { times, activeNr: 2, decimals: 5 });
  assert.equal(markers.filter((marker) => marker.tradeNr === 1).every((marker) => marker.text === ""), true);
  const exit = markers.find((marker) => marker.id === "exit-2-0");
  assert.equal(exit?.text, "SL 1.10289");
  assert.match(exit?.detail ?? "", /P&L: −\$1,000\.00/);
});

test("partial exits are circles on their own candle and only the last exit is an arrow", () => {
  const partial = trade({
    exits: [
      { time: times[14], price: 1.12, pnl: 500, reason: "tp" },
      { time: times[20], price: 1.1, pnl: -100, reason: "signal" },
    ],
  });
  const markers = buildTradeMarkers([partial], { times, activeNr: 1, decimals: 5 });
  const first = markers.find((marker) => marker.id === "exit-1-0");
  const last = markers.find((marker) => marker.id === "exit-1-1");
  assert.equal(first?.kind, "partial");
  assert.equal(first?.shape, "circle");
  assert.equal(first?.time, times[14]);
  assert.equal(last?.kind, "exit");
  assert.equal(last?.shape, "arrowUp");
});

test("a trade without an exit yields an entry marker only", () => {
  const open = trade({ exit_time: null, exit_price: null, exit_reason: null });
  const markers = buildTradeMarkers([open], { times, activeNr: 1, decimals: 5 });
  assert.deepEqual(markers.map((marker) => marker.kind), ["entry"]);
});

test("exit reasons read as TP, SL, trailing SL, end of data or signal", () => {
  assert.equal(exitReasonLabel("tp"), "TP");
  assert.equal(exitReasonLabel("take_profit"), "TP");
  assert.equal(exitReasonLabel("stop_loss"), "SL");
  assert.equal(exitReasonLabel("trailing_stop"), "Trailing SL");
  assert.equal(exitReasonLabel("end_of_data"), "End of data");
  assert.equal(exitReasonLabel("supertrend_flip_down"), "Signal");
  assert.equal(exitReasonLabel(null), "Signal");
});

test("the trade segment runs entry fill to exit fill, and is absent for a single-candle trade", () => {
  assert.deepEqual(buildTradeSegment(trade(), times), [
    { time: times[10], value: 1.14765 },
    { time: times[20], value: 1.10289 },
  ]);
  assert.equal(buildTradeSegment(trade({ exit_time: times[10] }), times), null);
  assert.equal(buildTradeSegment(trade({ exit_time: null }), times), null);
});

test("a trade closed on its entry candle still gets a line, an open one does not", () => {
  const line = buildTradeLine(trade({ exit_time: times[10] }), times);
  assert.deepEqual([line?.from.time, line?.to.time], [times[10], times[10]]);
  assert.notEqual(line?.from.value, line?.to.value);
  assert.equal(buildTradeLine(trade({ exit_time: null }), times), null);
  // Closed before the candles start: no line pinned to the first one.
  assert.equal(buildTradeLine(trade({ entry_time: T0 - 5 * DAY, exit_time: T0 - DAY }), times), null);
});

test("stop and target levels come only from what the run recorded", () => {
  assert.deepEqual(tradeLevels(trade({ meta: { sizing_stop_loss: 1.16257 } })), [{ label: "SL", price: 1.16257 }]);
  assert.deepEqual(tradeLevels(trade({ meta: { sizing_stop_loss: 1.1, take_profit: 1.3 } })), [
    { label: "SL", price: 1.1 },
    { label: "TP", price: 1.3 },
  ]);
  assert.deepEqual(tradeLevels(trade({ meta: { sizing_stop_loss: "n/a" } })), []);
  assert.deepEqual(tradeLevels(trade({ meta: null })), []);
});

test("the zoom window spans entry to exit with proportional padding", () => {
  // 10 bars held: pad = max(12, ceil(10 * 0.3)) = 12
  assert.deepEqual(tradeZoomRange(times, times[15], times[25]), { from: 3, to: 37 });
  // a long hold pads by a share of its length: 100 bars held -> 30 either side
  const long = Array.from({ length: 400 }, (_, i) => T0 + i * DAY);
  assert.deepEqual(tradeZoomRange(long, long[100], long[200]), { from: 70, to: 230 });
});

test("the zoom window is clamped to the loaded candles and handles a missing exit", () => {
  assert.deepEqual(tradeZoomRange(times, times[2], times[4]), { from: 0, to: 16 });
  assert.deepEqual(tradeZoomRange(times, times[38], times[39]), { from: 26, to: 39 });
  assert.deepEqual(tradeZoomRange(times, times[20], null), { from: 8, to: 32 });
  assert.equal(tradeZoomRange([], 1, 2), null);
});

test("fixed-width presets are centred on the trade and clamped", () => {
  assert.deepEqual(centeredRange(times, times[20], 10), { from: 15, to: 25 });
  assert.deepEqual(centeredRange(times, times[1], 100), { from: 0, to: 39 });
});

test("price decimals follow the instrument and never fall below two", () => {
  assert.equal(inferPriceDecimals([1.14765, 1.1, 1.2]), 5);
  assert.equal(inferPriceDecimals([1347.528, 1300]), 3);
  assert.equal(inferPriceDecimals([100, 200]), 2);
  assert.equal(inferPriceDecimals([1.123456789]), 6);
  assert.equal(inferPriceDecimals([]), 2);
});

test("prices carry no currency sign and unknown values show a dash", () => {
  assert.equal(formatChartPrice(1.14765, 5), "1.14765");
  assert.equal(formatChartPrice(1347.5, 3), "1,347.500");
  assert.equal(formatChartPrice(null, 5), "—");
  assert.equal(formatChartPrice(Number.NaN, 5), "—");
  assert.equal(formatSignedMoney(-1030), "−$1,030.00");
  assert.equal(formatSignedMoney(undefined), "—");
  assert.equal(formatR(3), "+3.00R");
  assert.equal(formatR(null), "—");
});

test("chart formatters pin the en-US output the cached Intl.NumberFormat must keep", () => {
  // Expected strings are what Number.prototype.toLocaleString("en-US", …)
  // produced before the formatters were cached; a regression shows up here.
  for (const decimals of [0, 1, 2, 5, 8]) {
    assert.equal(
      formatChartPrice(-0, decimals),
      decimals === 0 ? "-0" : `-0.${"0".repeat(decimals)}`,
      `decimals=${decimals}`,
    );
  }
  assert.equal(formatChartPrice(123456789.123456, 2), "123,456,789.12");
  assert.equal(formatChartPrice(123456789.123456, 5), "123,456,789.12346");
  assert.equal(formatChartPrice(1.005, 8), "1.00500000");
  assert.equal(formatChartPrice(1e21, 2), "1,000,000,000,000,000,000,000.00");
  assert.equal(formatChartPrice(null, 5), "—");
  assert.equal(formatChartPrice(Number.NaN, 5), "—");
  assert.equal(formatSignedMoney(-0), "+$0.00");
  assert.equal(formatSignedMoney(-1234567.891), "−$1,234,567.89");
  assert.equal(formatSignedMoney(0.004), "+$0.00");
  assert.equal(formatSignedMoney(1e21), "+$1,000,000,000,000,000,000,000.00");
  assert.equal(formatSignedMoney(-1e-7), "−$0.00");
  assert.equal(formatSignedMoney(Number.NaN), "—");
});

test("times are shown in UTC", () => {
  assert.equal(formatUtcTime(1_538_611_200), "2018-10-04 00:00 UTC");
  assert.equal(formatAxisUtc(1_538_611_200 + 3600 * 5 + 60 * 7), "2018-10-04 05:07");
  assert.equal(formatUtcTime(null), "—");
});

test("a MACD line and its signal share a pane, other panel series get their own", () => {
  assert.equal(panelGroupKey("MACD"), panelGroupKey("Signal"));
  assert.notEqual(panelGroupKey("ATR(14)"), panelGroupKey("RSI(14)"));
  assert.equal(panelDecimals("RSI(14)", 5), 2);
  assert.equal(panelDecimals("ATR(14)", 5), 6);
});

test("unanchored fills counts entries and exits that have no candle", () => {
  assert.equal(unanchoredFills([trade()], times), 0);
  assert.equal(unanchoredFills([trade({ entry_time: times[10] + 60 })], times), 1);
  assert.equal(unanchoredFills([trade({ entry_time: 1, exit_time: 2 })], times), 2);
});

test("trade meta is flattened to dotted keys, skipping what is shown elsewhere", () => {
  const rows = flattenTradeMeta(
    { risk_math: { a: 1 }, exit_reason: "tp", execution_model: { market_order_timing: "next_bar_open", x: null } },
    ["risk_math"],
  );
  assert.deepEqual(rows, [
    ["exit_reason", "tp"],
    ["execution_model.market_order_timing", "next_bar_open"],
  ].sort(([a], [b]) => String(a).localeCompare(String(b))));
});

test("the viewer's no-exit sentinel (time 0, price 0) is not an exit", () => {
  const open = { nr: 1, direction: "LONG", entry_time: 100, entry_price: 1.1, exit_time: 0, exit_price: 0 };
  assert.equal(hasRecordedExit(open), false);
  assert.deepEqual(tradeExits(open as never), []);
  const closed = { ...open, exit_time: 200, exit_price: 1.2 };
  assert.equal(hasRecordedExit(closed), true);
  assert.equal(tradeExits(closed as never).length, 1);
});
