import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { act, createElement, type ComponentType } from "react";

import { bundleComponent, frontendRoot } from "./componentBundle.ts";
import { installJsdom } from "./killSwitchTestEnv.ts";

// Behavioural tests for CAPM unknown values: the API now returns null for an
// unmeasured beta/alpha/R²/p-value (and a null regression line), so the page
// must render the shared "—" marker instead of throwing or showing 0.

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const RECHARTS_SHIM = `
import { createElement } from "react";
export const CartesianGrid = () => null;
export const ReferenceLine = () =>
  createElement("div", { "data-reference-line": "present" });
export const ResponsiveContainer = ({ children }) => children;
export const Scatter = () =>
  createElement("div", { "data-recharts-scatter": "present" });
export const ScatterChart = ({ children }) =>
  createElement("div", { "data-testid": "capm-scatter-chart" }, children);
export const Tooltip = () => null;
export const XAxis = () => null;
export const YAxis = () => null;
`;

const { BacktestCapmTab } = (await bundleComponent(
  "capm-section-test",
  {
    entryPoint: path.join(
      frontendRoot,
      "src",
      "features",
      "backtest-detail",
      "BacktestCapmTab.tsx",
    ),
  },
  [{ match: /recharts$/, contents: RECHARTS_SHIM }],
)) as {
  BacktestCapmTab: ComponentType<Record<string, unknown>>;
};

installJsdom();
const { createRoot } = await import("react-dom/client");

async function renderCapmTab(data: Record<string, unknown>) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      createElement(BacktestCapmTab, {
        loading: false,
        error: "",
        noBenchmarkData: false,
        data,
        fallbackBenchmark: "SPY",
        onBenchmarkChange: () => {},
      }),
    );
  });
  return { container, root };
}

test("the CAPM tab renders — for unmeasured CAPM metrics and a null regression line", async () => {
  const { container, root } = await renderCapmTab({
    alpha: null,
    beta: null,
    r_squared: null,
    p_value: null,
    scatter_data: [
      { x: 0, y: 0.01 },
      { x: 0, y: -0.02 },
    ],
    regression_line: null,
    benchmark_symbol: "FLAT",
  });
  try {
    const text = container.textContent ?? "";
    // Alpha, beta and R²; the p-value tile says N/A.
    assert.equal((text.match(/—/g) ?? []).length, 3);
    assert.match(text, /N\/A/);
    assert.doesNotMatch(text, /0\.00|NaN|undefined/);
    const chart = container.querySelector('[data-testid="capm-scatter-chart"]');
    assert.ok(chart, "scatter chart must mount in jsdom");
    assert.ok(chart.querySelector('[data-recharts-scatter="present"]'));
    assert.equal(chart.querySelector('[data-reference-line="present"]'), null);
  } finally {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  }
});

test("the CAPM tab still formats measured CAPM metrics", async () => {
  const { container, root } = await renderCapmTab({
    alpha: 0.0002,
    beta: 0.8,
    r_squared: 1.0,
    p_value: 0.0001,
    scatter_data: [
      { x: 0.01, y: 0.008 },
      { x: -0.01, y: -0.008 },
    ],
    regression_line: { slope: 0.8, intercept: 0.0002 },
    benchmark_symbol: "SPY",
  });
  try {
    const text = container.textContent ?? "";
    assert.match(text, /0\.80/);
    assert.match(text, /1\.00/);
    assert.match(text, /0\.02%/);
    assert.match(text, /0\.000/);
    assert.doesNotMatch(text, /—/);
    const chart = container.querySelector('[data-testid="capm-scatter-chart"]');
    assert.ok(chart, "scatter chart must mount in jsdom");
    assert.ok(chart.querySelector('[data-recharts-scatter="present"]'));
    assert.ok(chart.querySelector('[data-reference-line="present"]'));
  } finally {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  }
});
