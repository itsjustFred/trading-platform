import assert from "node:assert/strict";
import test from "node:test";

import type { LiveTradeSlippage } from "../src/api/types.ts";
import {
  closedTradePnlSummary,
  brokerClosesMarkedPerFill,
  needsExitMarker,
  positionPnlPercent,
  toTradeHistoryRows,
  unknownReasonLabel,
} from "../src/lib/liveViewerTrades.ts";

function fill(overrides: Partial<LiveTradeSlippage> = {}): LiveTradeSlippage {
  return {
    signal_id: "sig-1",
    execution_id: "exec-1",
    deployment_id: "dep-1",
    account_id: "acct-1",
    symbol: "EURUSD",
    action: "buy",
    theoretical_price: 1.1,
    actual_price: 1.1005,
    slippage: 0.0005,
    slippage_bps: 4.5,
    filled_qty: 2,
    commission: 1.0,
    signal_timestamp: "2026-01-01T00:00:00Z",
    signal_time: 1767225600,
    execution_timestamp: "2026-01-01T00:00:01Z",
    execution_time: 1767225601,
    broker_order_id: "order-1",
    signal_metadata: {},
    realized_pnl: null,
    realized_pnl_missing_reason: null,
    realized_outcome: null,
    ...overrides,
  };
}

test("a closing fill shows the server's realized PnL, not a price difference", () => {
  const [row] = toTradeHistoryRows(
    [
      fill({
        realized_pnl: 12.5,
        realized_pnl_missing_reason: null,
        realized_outcome: "win",
      }),
    ],
    false,
  );

  assert.equal(row.pnl, 12.5);
  assert.equal(row.pnlUnknownReason, null);
});

test("an opening fill shows an em dash, never 0", () => {
  const [row] = toTradeHistoryRows(
    [fill({ realized_pnl: null, realized_pnl_missing_reason: null })],
    false,
  );

  assert.equal(row.pnl, null);
  assert.equal(row.pnlUnknownReason, null);
});

test("a missing pip value keeps the em dash and names the reason", () => {
  const [row] = toTradeHistoryRows(
    [
      fill({
        realized_pnl: null,
        realized_pnl_missing_reason: "pip_value",
        realized_outcome: "win",
      }),
    ],
    true,
  );

  assert.equal(row.pnl, null);
  assert.equal(row.pnlUnknownReason, "pip_value");
});

test("a missing price keeps the em dash and names the reason", () => {
  const [row] = toTradeHistoryRows(
    [
      fill({
        realized_pnl: null,
        realized_pnl_missing_reason: "price",
        realized_outcome: null,
      }),
    ],
    false,
  );

  assert.equal(row.pnl, null);
  assert.equal(row.pnlUnknownReason, "price");
});

test("a stored 0.0 or rejected-verdict price is not displayed as a price", () => {
  for (const overrides of [
    { actual_price: 0.0, actual_price_observed: "sent_bad" },
    { actual_price: -1.1 },
    { actual_price: 1.1005, actual_price_observed: "derived_unavailable" },
    { actual_price: null },
  ] as const) {
    const [row] = toTradeHistoryRows([fill(overrides)], false);
    assert.equal(row.exit, null, JSON.stringify(overrides));
  }
});

test("a stored 0.0 entry price is not displayed as a price either", () => {
  const [row] = toTradeHistoryRows(
    [
      fill({
        theoretical_price: 0.0,
        actual_price: 95.0,
        realized_pnl: -50,
        realized_outcome: "loss",
      }),
    ],
    false,
  );

  assert.equal(row.entry, null);
  assert.equal(row.pnl, -50);
});

test("slippage is in its own field and em dash when the signal price is missing", () => {
  const [buy] = toTradeHistoryRows(
    [fill({ theoretical_price: 100, actual_price: 100.5, slippage: 0.5, filled_qty: 2 })],
    false,
  );
  assert.equal(buy.slippage, -1);

  const [missingSignal] = toTradeHistoryRows(
    [fill({ theoretical_price: null, slippage: 0.5 })],
    false,
  );
  assert.equal(missingSignal.slippage, null);
});

test("opening fills do not make the header total unknown", () => {
  const rows = toTradeHistoryRows(
    [
      fill({ execution_id: "exec-1", realized_pnl: null }),
      fill({
        execution_id: "exec-2",
        realized_pnl: 10,
        realized_outcome: "win",
      }),
    ],
    false,
  );

  const summary = closedTradePnlSummary(rows);

  assert.equal(summary.unknownCount, 0);
  assert.equal(summary.total, 10);
});

test("one unknown closing fill makes the header total unknown, not smaller", () => {
  const rows = toTradeHistoryRows(
    [
      fill({
        execution_id: "exec-1",
        realized_pnl: 10,
        realized_outcome: "win",
      }),
      fill({
        execution_id: "exec-2",
        realized_pnl: null,
        realized_pnl_missing_reason: "price",
        realized_outcome: null,
      }),
    ],
    false,
  );

  const summary = closedTradePnlSummary(rows);

  assert.equal(summary.unknownCount, 1);
  assert.equal(summary.total, null);
  assert.deepEqual(summary.unknownReasons, ["price"]);
  assert.equal(unknownReasonLabel(summary.unknownReasons), "fill price");
});

test("all-known closing fills still sum to a measured total", () => {
  const rows = toTradeHistoryRows(
    [
      fill({ execution_id: "exec-1", realized_pnl: 10, realized_outcome: "win" }),
      fill({ execution_id: "exec-2", realized_pnl: -4, realized_outcome: "loss" }),
    ],
    false,
  );

  const summary = closedTradePnlSummary(rows);

  assert.equal(summary.unknownCount, 0);
  assert.equal(summary.total, 6);
});

test("positionPnlPercent prices a fully stated position", () => {
  const pct = positionPnlPercent({
    symbol: "EURUSD",
    qty: 2,
    entry_price: 1.1,
    current_price: 1.101,
    unrealized_pnl: 0.002,
  });

  // 0.002 / (1.1 * 2) * 100
  assert.ok(pct !== null);
  assert.ok(Math.abs(pct - (0.002 / 2.2) * 100) < 1e-9);
});

test("positionPnlPercent is unknown, not 0%, when entry or size is unstated", () => {
  // The payload folds a missing entry_price/qty to 0.0; a broker that leaves
  // them out must not read as a measured flat position (G22).
  for (const position of [
    { symbol: "EURUSD", qty: 2, entry_price: 0, current_price: 1.1, unrealized_pnl: 0.002 },
    { symbol: "EURUSD", qty: 0, entry_price: 1.1, current_price: 1.1, unrealized_pnl: 0.002 },
    { symbol: "EURUSD", qty: 2, entry_price: 1.1, current_price: 1.1, unrealized_pnl: null },
  ]) {
    assert.equal(positionPnlPercent(position), null);
  }
});

test("an unstated fill size renders null and leaves the server PnL unknown", () => {
  const [row] = toTradeHistoryRows(
    [fill({ filled_qty: null, realized_pnl: null, realized_pnl_missing_reason: null })],
    false,
  );

  assert.equal(row.size, null);
  assert.equal(row.pnl, null);
});

test("an unstated pip value requirement leaves slippage unknown, never scale 1 (#784)", () => {
  const rows = toTradeHistoryRows as unknown as (
    ...args: unknown[]
  ) => ReturnType<typeof toTradeHistoryRows>;
  const [row] = rows([fill({ slippage: 0.0005 })]);

  assert.equal(row.slippage, null);
});

test("a broker close keeps its exit marker unless its signal marker is drawn", () => {
  const [close, own] = toTradeHistoryRows(
    [
      fill({ signal_id: "close-1", signal_metadata: { broker_side_close: true } }),
      fill({ signal_id: "sig-2", execution_id: "exec-2" }),
    ],
    false,
  );

  assert.equal(needsExitMarker(close, new Set(["close-1", "sig-2"])), false);
  // Outside the chart's signal window the trade row is the only source.
  assert.equal(needsExitMarker(close, new Set()), true);
  assert.equal(needsExitMarker(own, new Set(["sig-2"])), true);
});

test("partial broker closes sharing one signal are marked per fill", () => {
  const broker = { signal_metadata: { broker_side_close: true } };
  const rows = toTradeHistoryRows(
    [
      fill({ ...broker, signal_id: "close-1", execution_id: "exec-1" }),
      fill({ ...broker, signal_id: "close-1", execution_id: "exec-2" }),
      fill({ ...broker, signal_id: "close-2", execution_id: "exec-3" }),
      fill({ signal_id: "sig-4", execution_id: "exec-4" }),
      fill({ signal_id: "sig-4", execution_id: "exec-5" }),
    ],
    false,
  );
  const perFill = brokerClosesMarkedPerFill(rows);
  assert.deepEqual([...perFill], ["close-1"]);

  // Every signal is in the chart window; the page skips those marked per fill.
  const marked = new Set(["close-1", "close-2", "sig-4"].filter((id) => !perFill.has(id)));
  assert.deepEqual(
    rows.filter((row) => needsExitMarker(row, marked)).map((row) => row.id),
    ["exec-1", "exec-2", "exec-4", "exec-5"],
  );
});

test("a partial broker close without a price keeps the shared signal marker", () => {
  const broker = { signal_id: "close-1", signal_metadata: { broker_side_close: true } };
  const rows = toTradeHistoryRows(
    [
      fill({ ...broker, execution_id: "exec-1" }),
      fill({ ...broker, execution_id: "exec-2", actual_price: null }),
    ],
    false,
  );
  // The unpriced fill has no marker of its own and must not vanish from the chart.
  assert.equal(brokerClosesMarkedPerFill(rows).size, 0);
});

test("partial broker closes without any price keep the signal marker", () => {
  const broker = { signal_id: "close-1", signal_metadata: { broker_side_close: true } };
  const rows = toTradeHistoryRows(
    [
      fill({ ...broker, execution_id: "exec-1", actual_price: null }),
      fill({ ...broker, execution_id: "exec-2", actual_price: null }),
    ],
    false,
  );
  assert.equal(brokerClosesMarkedPerFill(rows).size, 0);
});
