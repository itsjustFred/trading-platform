import assert from "node:assert/strict";
import test from "node:test";

import { parseLiveDetailTab } from "../src/lib/liveDetailTab.ts";

test("parseLiveDetailTab keeps known tabs from the URL", () => {
  assert.equal(parseLiveDetailTab("stats"), "stats");
  assert.equal(parseLiveDetailTab("deployments"), "deployments");
  assert.equal(parseLiveDetailTab("trades"), "trades");
});

test("parseLiveDetailTab falls back to trades for unknown or missing tabs", () => {
  assert.equal(parseLiveDetailTab(null), "trades");
  assert.equal(parseLiveDetailTab(undefined), "trades");
  assert.equal(parseLiveDetailTab(""), "trades");
  assert.equal(parseLiveDetailTab("Stats"), "trades");
  assert.equal(parseLiveDetailTab("config"), "trades");
});
