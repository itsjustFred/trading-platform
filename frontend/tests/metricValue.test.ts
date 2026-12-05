import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { act, createElement, type ComponentType } from "react";

import {
  formatMetricValue,
  isMissingMetricValue,
  metricValue,
  metricValueTooltip,
  missingMetric,
  missingReasonFor,
} from "../src/lib/metricValue.ts";
import { bundleComponent, frontendRoot } from "./componentBundle.ts";
import { installJsdom } from "./killSwitchTestEnv.ts";

// Behavioural tests for the "value or reason" contract (G22): a metric the
// API could not measure must render the shared "—" marker with the reason on
// the tooltip - never a coerced 0 - both in the lib helpers and in the
// MetricValueText component the pages render.

const { MetricValueText } = (await bundleComponent("metric-value-text", {
  entryPoint: path.join(
    frontendRoot,
    "src",
    "components",
    "MetricValueText.tsx",
  ),
})) as {
  MetricValueText: ComponentType<Record<string, unknown>>;
};

const window = installJsdom();
const { createRoot } = await import("react-dom/client");

test("metricValue keeps a measured number and drops non-finite input", () => {
  assert.deepEqual(metricValue(12.5), { value: 12.5, missingReason: null });
  assert.equal(metricValue(null).value, null);
  assert.equal(metricValue(Number.NaN).value, null);
  assert.equal(metricValue(Number.POSITIVE_INFINITY).value, null);
  assert.equal(metricValue(undefined).value, null);
});

test("missingMetric carries only the reason", () => {
  assert.deepEqual(missingMetric("fee unknown"), {
    value: null,
    missingReason: "fee unknown",
  });
  assert.equal(isMissingMetricValue(missingMetric()), true);
  assert.equal(isMissingMetricValue(metricValue(0)), false);
});

test("formatMetricValue renders the dash for missing and delegates for measured", () => {
  const usd = (v: number) => `$${v.toFixed(2)}`;
  assert.equal(formatMetricValue(metricValue(10), usd), "$10.00");
  assert.equal(formatMetricValue(missingMetric("nope"), usd), "—");
  // A real zero is a measurement, not a missing value.
  assert.equal(formatMetricValue(metricValue(0), usd), "$0.00");
});

test("metricValueTooltip exposes the reason only when missing", () => {
  assert.equal(metricValueTooltip(metricValue(3)), undefined);
  assert.equal(metricValueTooltip(missingMetric("fee unknown")), "fee unknown");
  assert.equal(metricValueTooltip(missingMetric()), "Not measured");
  assert.equal(metricValueTooltip(missingMetric("   ")), "Not measured");
});

test("missingReasonFor reads the payload map defensively", () => {
  assert.equal(missingReasonFor({ net_pnl: "fee unknown" }, "net_pnl"), "fee unknown");
  assert.equal(missingReasonFor({ net_pnl: "fee unknown" }, "total_pnl"), null);
  assert.equal(missingReasonFor(undefined, "net_pnl"), null);
  assert.equal(missingReasonFor({ net_pnl: "  " }, "net_pnl"), null);
});

test("MetricValueText renders — with the reason on the tooltip when missing", async () => {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  try {
    await act(async () => {
      root.render(
        createElement(MetricValueText, {
          metric: missingMetric("commission of a closed round trip is unknown"),
          format: (v: number) => `$${v.toFixed(2)}`,
        }),
      );
    });
    const el = container.querySelector("span");
    assert.ok(el);
    assert.equal(el.textContent, "—");
    assert.equal(
      el.getAttribute("title"),
      "commission of a closed round trip is unknown",
    );
  } finally {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  }
});

test("MetricValueText renders the formatted number without a tooltip", async () => {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  try {
    await act(async () => {
      root.render(
        createElement(MetricValueText, {
          metric: metricValue(-42.5),
          format: (v: number) => `$${v.toFixed(2)}`,
        }),
      );
    });
    const el = container.querySelector("span");
    assert.ok(el);
    assert.equal(el.textContent, "$-42.50");
    assert.equal(el.getAttribute("title"), null);
  } finally {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  }
});
