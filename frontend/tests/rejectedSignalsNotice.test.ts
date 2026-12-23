import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { bundleComponent, frontendRoot } from "./componentBundle.ts";

const { RejectedSignalsNotice } = (await bundleComponent(
  "rejected-signals-notice-test",
  {
    entryPoint: path.join(
      frontendRoot,
      "src",
      "components",
      "RejectedSignalsNotice.tsx",
    ),
  },
)) as {
  RejectedSignalsNotice: ComponentType<{ rejectedSignals?: unknown }>;
};

function render(rejectedSignals?: unknown): string {
  return renderToStaticMarkup(
    createElement(RejectedSignalsNotice, { rejectedSignals }),
  );
}

function entries(count: number) {
  return Array.from({ length: count }, (_, index) => ({
    time: `2024-01-01T00:${String(index).padStart(2, "0")}:00+00:00`,
    symbol: index % 2 === 0 ? "XAUUSD" : "EURUSD",
    reason: "stop_equals_entry",
  }));
}

test("rejected-signals notice shows the full count and first ten entries", () => {
  const html = render({ count: 12, entries: entries(12) });

  assert.match(
    html,
    /12 entries were skipped: their stop equals the entry price\./,
  );
  assert.match(html, /XAUUSD 2024-01-01T00:00:00\+00:00/);
  assert.match(html, /EURUSD 2024-01-01T00:09:00\+00:00/);
  assert.doesNotMatch(html, /2024-01-01T00:10:00/);
  assert.match(html, /and 2 more/);
});

test("rejected-signals notice counts entries omitted by the backend cap", () => {
  const html = render({ count: 1500, entries: entries(10) });

  assert.match(
    html,
    /1500 entries were skipped: their stop equals the entry price\./,
  );
  assert.match(html, /and 1490 more/);
});

test("rejected-signals notice is absent without a positive count", () => {
  for (const value of [
    undefined,
    null,
    {},
    { count: 0, entries: [] },
    { count: -2, entries: [] },
    { count: "2", entries: [] },
    { count: 1.5, entries: [] },
    [],
  ]) {
    assert.equal(render(value), "");
  }
});

test("rejected-signals notice survives malformed entries and singular counts", () => {
  assert.match(
    render({ count: 2, entries: "not-a-list" }),
    /2 entries were skipped: their stop equals the entry price\./,
  );
  assert.match(
    render({ count: 1, entries: [null, {}, { time: 5 }] }),
    /1 entry was skipped: its stop equals the entry price\./,
  );
});
