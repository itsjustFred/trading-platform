import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import type { LiveSignalLog, LiveSignalRejection } from "../src/api/types.ts";
import {
  refusalStageLabel,
  signalLogDescription,
  signalLogEntries,
} from "../src/lib/liveSignalRefusals.ts";
import { bundleComponent, frontendRoot } from "./componentBundle.ts";

const { LiveSignalLogSection } = (await bundleComponent("live-signal-refusals-test", {
  entryPoint: path.join(frontendRoot, "src", "features", "live-viewer", "LiveSignalLogSection.tsx"),
})) as { LiveSignalLogSection: ComponentType<Record<string, unknown>> };

function signal(overrides: Partial<LiveSignalLog> = {}): LiveSignalLog {
  return {
    signal_id: "s1",
    deployment_id: "d1",
    symbol: "EURUSD",
    action: "buy",
    status: "Filled",
    source: "internal",
    signal_timestamp: "2026-01-05T12:00:00+00:00",
    signal_time: 1_767_614_400,
    execution_timestamp: "",
    execution_time: 0,
    theoretical_price: 1.1,
    actual_price: 1.1,
    filled_qty: 1,
    commission: null,
    broker_order_id: null,
    signal_metadata: {},
    raw_message: "signal text",
    waiting_for_candle_close: false,
    waiting_countdown_seconds: null,
    ...overrides,
  } as LiveSignalLog;
}

function refusal(overrides: Partial<LiveSignalRejection> = {}): LiveSignalRejection {
  return {
    id: "r1",
    signal_id: "rs1",
    deployment_id: "d1",
    account_id: "demo",
    symbol: "GBPUSD",
    action: "buy",
    stage: "prepare",
    rule: "quote_at_or_beyond_stop_loss",
    reason: "spread wider than the stop distance",
    timestamp: "2026-01-05T12:01:00+00:00",
    time: 1_767_614_460,
    ...overrides,
  };
}

function render(props: Record<string, unknown> = {}): string {
  return renderToStaticMarkup(
    createElement(LiveSignalLogSection, {
      signals: [],
      signalsFetching: false,
      refusals: [],
      refusalsError: null,
      ...props,
    }),
  );
}

test("refusals and signals share one list, newest first", () => {
  const entries = signalLogEntries(
    [signal({ signal_id: "new", signal_time: 300 }), signal({ signal_id: "old", signal_time: 100 })],
    [refusal({ id: "mid", time: 200 }), refusal({ id: "undated", time: 0 })],
  );

  assert.deepEqual(
    entries.map((entry) => entry.key),
    ["signal-new", "refused-mid", "signal-old", "refused-undated"],
  );
});

test("many refusals never push a signal out of the log", () => {
  const signals = Array.from({ length: 200 }, (_, index) =>
    signal({ signal_id: `s${index}`, signal_time: index + 1 }),
  );
  const refusals = Array.from({ length: 100 }, (_, index) =>
    refusal({ id: `r${index}`, time: 1_000 + index }),
  );
  const entries = signalLogEntries(signals, refusals);
  assert.equal(entries.filter((entry) => entry.kind === "signal").length, 200);
  assert.equal(entries.filter((entry) => entry.kind === "refused").length, 100);
});

test("the header counts refusals apart from the signals", () => {
  assert.equal(signalLogDescription(3, [refusal()], 100), "3 entries · 1 refused");
  assert.equal(signalLogDescription(3, [], 100), "3 entries · 0 refused");
  // A full page means there may be more.
  assert.equal(signalLogDescription(3, [refusal(), refusal()], 2), "3 entries · newest 2 refused");
  // Loading or failed: unknown is not zero.
  assert.equal(signalLogDescription(3, undefined, 100), "3 entries");
});

test("stage names are readable, an unknown one stays as it is", () => {
  assert.equal(refusalStageLabel("prepare"), "entry, before submit");
  assert.equal(refusalStageLabel("prepare_exit"), "exit, before submit");
  assert.equal(refusalStageLabel("submit"), "entry, at submit");
  assert.equal(refusalStageLabel("submit_exit"), "exit, at submit");
  assert.equal(refusalStageLabel("something_new"), "something_new");
  assert.equal(refusalStageLabel(""), "stage unknown");
});

test("a refused row states the refusal and its reason and no order status", () => {
  const html = render({ refusals: [refusal()] });

  assert.match(html, /Refused/);
  assert.match(html, /spread wider than the stop distance/);
  assert.match(html, /entry, before submit/);
  assert.match(html, /quote_at_or_beyond_stop_loss/);
  assert.match(html, /GBPUSD/);
  assert.match(html, /2026-01-05 12:01:00/);
  assert.doesNotMatch(html, /Filled|Pending|Waiting/);
});

test("a refusal without a rule or reason says so instead of showing null", () => {
  const html = render({ refusals: [refusal({ rule: null, reason: "" })] });

  assert.match(html, /No reason recorded/);
  assert.doesNotMatch(html, /null|undefined/);
});

test("only a loaded empty list says there are no refusals", () => {
  assert.match(render(), /No signal entries/);
  assert.match(render(), /No refused signals/);

  const loading = render({ refusals: undefined });
  assert.match(loading, /Loading refused signals/);
  assert.doesNotMatch(loading, /No refused signals/);

  const failed = render({ refusals: undefined, refusalsError: new Error("HTTP 500") });
  assert.match(failed, /role="alert"/);
  assert.match(failed, /Refused signals could not be loaded: HTTP 500/);
  assert.doesNotMatch(failed, /No refused signals|Loading refused signals/);
});

test("a failed refusal request keeps the signals, and a failed refresh keeps the old refusals", () => {
  const first = render({
    signals: [signal()],
    refusals: undefined,
    refusalsError: new Error("HTTP 500"),
  });
  assert.match(first, /role="alert"/);
  assert.match(first, /EURUSD/);

  const refresh = render({ refusals: [refusal()], refusalsError: new Error("HTTP 500") });
  assert.match(refresh, /could not be refreshed: HTTP 500/);
  assert.match(refresh, /GBPUSD/);
});
