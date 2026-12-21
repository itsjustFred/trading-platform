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

const LIGHTWEIGHT_CHARTS_SHIM = `
export const createChart = () => ({
  addSeries: () => ({}),
  timeScale: () => ({}),
  applyOptions: () => {},
  remove: () => {},
});
export const AreaSeries = {};
export const LineSeries = {};
export const HistogramSeries = {};
export const ColorType = {};
export const CrosshairMode = {};
`;

const RECHARTS_SHIM = `
import { createElement } from "react";
export const CartesianGrid = () => null;
export const ReferenceLine = () =>
  createElement("div", { "data-reference-line": "present" });
export const Scatter = () =>
  createElement("div", { "data-recharts-scatter": "present" });
export const ScatterChart = ({ children }) =>
  createElement("div", { "data-testid": "capm-scatter-chart" }, children);
export const Tooltip = () => null;
export const XAxis = () => null;
export const YAxis = () => null;
`;

const ROUTER_SHIM = `
export function useNavigate() {
  return () => {};
}
export function useParams() {
  return {};
}
export function Link({ children }) {
  return children ?? null;
}
`;

const TRADE_TABLE_SHIM = `
export function TradeTable() {
  return null;
}
`;

const LUCIDE_SHIM = `
export const ArrowLeft = () => null;
export const ArrowUpRight = () => null;
export const Crosshair = () => null;
export const Loader2 = () => null;
export const PencilLine = () => null;
export const SlidersHorizontal = () => null;
export const Sparkles = () => null;
export const Target = () => null;
export const X = () => null;
`;

const { CapmSection } = (await bundleComponent(
  "capm-section-test",
  {
    entryPoint: path.join(
      frontendRoot,
      "src",
      "pages",
      "BacktestDetailPage.tsx",
    ),
  },
  [
    { match: /lightweight-charts$/, contents: LIGHTWEIGHT_CHARTS_SHIM },
    { match: /recharts$/, contents: RECHARTS_SHIM },
    { match: /lucide-react$/, contents: LUCIDE_SHIM },
    { match: /react-router-dom$/, contents: ROUTER_SHIM },
    { match: /components\/TradeTable$/, contents: TRADE_TABLE_SHIM },
  ],
)) as {
  CapmSection: ComponentType<Record<string, unknown>>;
};

installJsdom();
// Give chart containers a non-zero width so the scatter chart actually mounts
// in jsdom (its real ResizeObserver reports 0 width there).
Object.defineProperty(globalThis.HTMLElement.prototype, "clientWidth", {
  configurable: true,
  get: () => 800,
});
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
(globalThis as unknown as { ResizeObserver: typeof ResizeObserverStub })
  .ResizeObserver = ResizeObserverStub;

const { createRoot } = await import("react-dom/client");

async function renderCapmSection(data: Record<string, unknown>) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      createElement(CapmSection, { loading: false, error: "", data }),
    );
  });
  return { container, root };
}

test("CapmSection renders — for unmeasured CAPM metrics and a null regression line", async () => {
  const { container, root } = await renderCapmSection({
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
    assert.match(text, /Beta = — \| Alpha = — \(ann\.\) \| R² = —/);
    // Four stat tiles plus the three caption figures.
    assert.equal((text.match(/—/g) ?? []).length, 7);
    assert.doesNotMatch(text, /0\.00%|NaN|undefined/);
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

test("CapmSection still formats measured CAPM metrics", async () => {
  const { container, root } = await renderCapmSection({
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
    assert.match(
      text,
      /Beta = 0\.80 \| Alpha = 0\.02% \(ann\.\) \| R² = 1\.00/,
    );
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
