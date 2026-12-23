import assert from "node:assert/strict";
import test from "node:test";

import type { StrategyMeta } from "../src/api/types.ts";
import {
  parseNewBacktestLink,
  resolveStrategyKey,
} from "../src/lib/newBacktestLink.ts";

function strategy(overrides: Partial<StrategyMeta>): StrategyMeta {
  return {
    slug: "channel_breakout",
    name: "Channel Breakout",
    file: "channel_breakout/strategy.py",
    ...overrides,
  } as StrategyMeta;
}

test("the matrix run link prefills strategy, symbol and timeframe", () => {
  const link = parseNewBacktestLink(
    new URLSearchParams("strategy=channel_breakout&symbol=eurusd&timeframe=1h"),
  );
  assert.deepEqual(link, {
    strategy: "channel_breakout",
    symbols: "EURUSD",
    timeframe: "1h",
  });
});

test("an unknown timeframe is dropped instead of reaching the form", () => {
  const link = parseNewBacktestLink(new URLSearchParams("timeframe=2h&symbol=EURUSD"));
  assert.equal(link.timeframe, "");
  assert.equal(link.symbols, "EURUSD");
});

test("a link with no parameters prefills nothing", () => {
  assert.deepEqual(parseNewBacktestLink(new URLSearchParams("")), {
    strategy: "",
    symbols: "",
    timeframe: "",
  });
});

test("a slug resolves to the key the strategy select stores (file, then slug)", () => {
  const strategies = [strategy({})];
  assert.equal(
    resolveStrategyKey("channel_breakout", strategies),
    "channel_breakout/strategy.py",
  );
  assert.equal(resolveStrategyKey("Channel Breakout", strategies), "channel_breakout/strategy.py");
});

test("a strategy without a file keys on its slug", () => {
  const strategies = [strategy({ file: "" })];
  assert.equal(resolveStrategyKey("channel_breakout", strategies), "channel_breakout");
});

test("an unmatched strategy value is kept as written", () => {
  assert.equal(resolveStrategyKey("gone_strategy", [strategy({})]), "gone_strategy");
  assert.equal(resolveStrategyKey("", [strategy({})]), "");
});
