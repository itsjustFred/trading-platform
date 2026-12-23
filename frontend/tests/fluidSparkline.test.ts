import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { JSDOM } from "jsdom";

import { bundleComponent, frontendRoot } from "./componentBundle.ts";

const dom = new JSDOM("<!doctype html><div id='root'></div>");
Object.assign(globalThis, {
  window: dom.window,
  document: dom.window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});

let containerWidth = 640;
Object.defineProperty(dom.window.HTMLElement.prototype, "clientWidth", { get: () => containerWidth });
let notifyResize = () => {};
let observing = false;
Object.assign(globalThis, {
  ResizeObserver: class {
    constructor(callback: () => void) {
      notifyResize = callback;
    }
    observe() {
      observing = true;
    }
    disconnect() {
      observing = false;
    }
  },
});

const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { EquitySpark } = (await bundleComponent("fluid-sparkline-test", {
  entryPoint: path.join(frontendRoot, "src", "features", "backtests", "backtestCellParts.tsx"),
})) as { EquitySpark: Parameters<typeof createElement>[0] };

test("a filling equity preview is as wide as its card and follows a resize", async () => {
  const host = dom.window.document.getElementById("root")!;
  const root = createRoot(host);
  const svgWidth = () => host.querySelector("svg")?.getAttribute("width");
  await act(async () =>
    root.render(
      createElement(EquitySpark, {
        preview: [1, 2, 3],
        startDate: "2024-01-01",
        endDate: "2024-02-01",
        width: "fill",
        height: 96,
      } as never),
    ),
  );
  assert.equal(svgWidth(), "640");

  containerWidth = 410;
  await act(async () => notifyResize());
  assert.equal(svgWidth(), "410");

  await act(async () => root.unmount());
  assert.equal(observing, false);
});
