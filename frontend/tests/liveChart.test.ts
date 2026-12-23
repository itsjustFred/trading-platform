import assert from "node:assert/strict";
import test from "node:test";

import type { LiveSignalLog, LiveTradeSlippage } from "../src/api/types.ts";
import {
  liveBarsNote,
  liveBarsNoteClass,
  liveBarsWindow,
  liveChartMarkers,
  markersInWindow,
  signalsWithOpenLevels,
} from "../src/lib/liveChart.ts";

function signal(overrides: Partial<LiveSignalLog> = {}): LiveSignalLog {
  return {
    signal_id: "entry",
    deployment_id: "dep",
    symbol: "EURUSD",
    action: "buy",
    status: "filled",
    source: "internal",
    signal_timestamp: "",
    signal_time: 1_000,
    execution_timestamp: "",
    execution_time: 1_010,
    theoretical_price: 1.07023,
    actual_price: 1.07025,
    filled_qty: 93,
    commission: 4.48,
    broker_order_id: "1",
    signal_metadata: {},
    raw_message: null,
    waiting_for_candle_close: false,
    waiting_countdown_seconds: null,
    ...overrides,
  } as LiveSignalLog;
}

const brokerClose = signal({
  signal_id: "close",
  action: "sell",
  source: "broker_close",
  signal_time: 1_200,
  execution_time: 1_200,
  theoretical_price: 0,
  actual_price: 1.07034,
  signal_metadata: { parent_signal_id: "entry" },
});

test("an entry gets one marker, at its fill time and fill price", () => {
  // The viewer drew "EXIT" on top of the BUY of a position that was still open.
  assert.deepEqual(liveChartMarkers([signal()]), [
    { id: "entry", time: 1_010, side: "BUY", filled: true, qty: 93, price: 1.07025 },
  ]);
});

test("a broker close is its own SELL marker at the price it filled", () => {
  const markers = liveChartMarkers([brokerClose, signal()]);

  assert.deepEqual(markers.map(({ id, side, price }) => [id, side, price]), [
    ["entry", "BUY", 1.07025],
    ["close", "SELL", 1.07034],
  ]);
});

test("a broker close filled in parts gets one marker per part (#799)", () => {
  const part = (execution_id: string, overrides: Partial<LiveTradeSlippage> = {}) =>
    ({
      signal_id: "close",
      execution_id,
      action: "sell",
      signal_time: 1_200,
      execution_time: 1_200,
      actual_price: 1.07034,
      filled_qty: 40,
      signal_metadata: { broker_side_close: true },
      ...overrides,
    }) as LiveTradeSlippage;
  const second = part("part-2", { execution_time: 1_260, actual_price: 1.0704, filled_qty: 53 });

  assert.deepEqual(
    liveChartMarkers([brokerClose, signal()], [part("part-1"), second]).map(
      ({ id, time, qty, price }) => [id, time, qty, price],
    ),
    [
      ["entry", 1_010, 93, 1.07025],
      ["part-1", 1_200, 40, 1.07034],
      ["part-2", 1_260, 53, 1.0704],
    ],
  );

  // One part, or a part without a price, keeps the signal's own marker.
  for (const fills of [[part("part-1")], [part("part-1"), part("part-2", { actual_price: null })]]) {
    assert.deepEqual(liveChartMarkers([brokerClose], fills).map(({ id }) => id), ["close"]);
  }
  // Our own orders keep one marker per signal.
  const own = { signal_id: "entry", signal_metadata: {} };
  assert.deepEqual(
    liveChartMarkers([signal()], [part("a", own), part("b", own)]).map(({ id }) => id),
    ["entry"],
  );
});

test("a fill whose signal is not loaded still gets its marker (#799)", () => {
  // The page keeps the newest signals only; a broker close further back vanished.
  const older = {
    signal_id: "older-close",
    execution_id: "older-exec",
    action: "sell",
    signal_time: 900,
    execution_time: 905,
    actual_price: 1.069,
    filled_qty: 10,
    signal_metadata: { broker_side_close: true },
  } as unknown as LiveTradeSlippage;

  assert.deepEqual(liveChartMarkers([signal()], [older]).map(({ id, side, price }) => [id, side, price]), [
    ["older-exec", "SELL", 1.069],
    ["entry", "BUY", 1.07025],
  ]);
  assert.equal(liveChartMarkers([], [{ ...older, actual_price: null }]).length, 0);
});

test("a signal without a priced fill stays at its signal time and price", () => {
  const [marker] = liveChartMarkers([
    signal({ actual_price: null, filled_qty: null, execution_time: 0 }),
  ]);

  assert.equal(marker.filled, false);
  assert.equal(marker.time, 1_000);
  assert.equal(marker.price, 1.07023);
  assert.equal(marker.qty, null);
});

test("stop and target lines end with the broker close", () => {
  const other = signal({ signal_id: "other" });

  assert.deepEqual(
    signalsWithOpenLevels([brokerClose, signal(), other]).map((entry) => entry.signal_id),
    ["other"],
  );
});

test("the bars window ends one interval after the newest bar", () => {
  const bars = [0, 300, 600].map((offset) => ({ time: 1_000_000 + offset }));

  assert.equal(liveBarsWindow(bars)?.endTime, 1_000_900);
  assert.equal(liveBarsWindow([]), null);
});

test("the chart note states source and age as the server judged them", () => {
  const threeDaysAgo = new Date(Date.now() - 3 * 86_400_000).toISOString();
  const quote = { source: "live_stream", stale: false, last_bar_at: threeDaysAgo } as const;

  // The page does not judge the age itself, however old the bar is.
  assert.equal(liveBarsNote(quote), "");
  assert.equal(liveBarsNote({ ...quote, stale: true }), " · 3 days ago");
  assert.equal(
    liveBarsNote({ ...quote, source: "stored" }),
    " · stored bars, not live prices",
  );
  assert.equal(
    liveBarsNote({ ...quote, source: "stored", stale: true }),
    " · 3 days ago · stored bars, not live prices",
  );
});

test("stored bars stand out, an old bar of the live stream does not", () => {
  assert.equal(liveBarsNoteClass({ source: "stored" }), "text-warning");
  // An old streamed bar is what a closed market looks like.
  assert.equal(liveBarsNoteClass({ source: "live_stream" }), "text-muted-foreground");
});

test("a fill outside the loaded bars is not pinned to the last candle", () => {
  const window = liveBarsWindow([{ time: 900 }, { time: 960 }]);

  assert.deepEqual(markersInWindow(liveChartMarkers([signal(), brokerClose]), window).map((m) => m.id), [
    "entry",
  ]);
  assert.deepEqual(markersInWindow(liveChartMarkers([signal()]), null), []);
});
