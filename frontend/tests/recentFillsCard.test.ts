import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { bundleComponent, frontendRoot } from "./componentBundle.ts";

const { RecentFillsCard } = (await bundleComponent("recent-fills-card-test", {
  entryPoint: path.join(frontendRoot, "src", "features", "live", "RecentFillsCard.tsx"),
})) as { RecentFillsCard: ComponentType<Record<string, unknown>> };

test("a sell filled below its signal price reads as worse, like on the account page", () => {
  // The raw slippage_bps is actual minus signal price: -1.8 looked like a gain for a sell.
  const html = renderToStaticMarkup(
    createElement(RecentFillsCard, {
      status: "ready",
      fills: [
        {
          execution_id: "e1",
          symbol: "EURUSD",
          action: "sell",
          theoretical_price: 1.1,
          actual_price: 1.0998,
          slippage_bps: -1.8,
          filled_qty: 1000,
          signal_metadata: {},
        },
      ],
    }),
  );

  assert.match(html, /\+ = worse/);
  assert.match(html, />1\.8</);
  assert.doesNotMatch(html, /-1\.8/);
});
