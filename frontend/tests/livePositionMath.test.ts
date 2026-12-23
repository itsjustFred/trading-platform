import assert from "node:assert/strict";
import test from "node:test";

import {
  fillPriceIsUsable,
  pipValueScale,
  signalPriceIsUsable,
  slippagePnl,
} from "../src/lib/livePositionMath.ts";

const trade = (
  action: string,
  price: number | null,
  qty: number,
  time: number,
  observed: string | null = "observed",
) => ({
  action,
  symbol: "AAPL",
  actual_price: price,
  actual_price_observed: observed,
  filled_qty: qty,
  execution_time: time,
});

test("fillPriceIsUsable accepts observed, derived and unlabelled legacy prices", () => {
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "observed")), true);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "derived")), true);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, null)), true);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "sent_bad")), false);
  assert.equal(fillPriceIsUsable(trade("buy", Number.NaN, 1, 1, "observed")), false);
});

test("fillPriceIsUsable rejects a verdict it does not know", () => {
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "observd")), false);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "")), false);
  assert.equal(fillPriceIsUsable(trade("buy", 100, 1, 1, "something_new")), false);
});

test("signalPriceIsUsable requires a finite positive number", () => {
  assert.equal(signalPriceIsUsable(100), true);
  assert.equal(signalPriceIsUsable(0), false);
  assert.equal(signalPriceIsUsable(-5), false);
  assert.equal(signalPriceIsUsable(null), false);
  assert.equal(signalPriceIsUsable(Number.NaN), false);
});

test("pipValueScale uses a usable stored value and requires one when needed", () => {
  assert.equal(pipValueScale({ pip_value: 1000 }, true), 1000);
  assert.equal(pipValueScale({ pip_value: null }, true), null);
  assert.equal(pipValueScale({ pip_value: null }, false), 1);
  assert.equal(pipValueScale({ pip_value: 0 }, true), null);
});

test("slippagePnl scales the fill's slippage into account money (#784)", () => {
  const fill = { action: "buy", slippage: 0.001, filled_qty: 2, pip_value: 1000 };
  assert.equal(slippagePnl(fill, true), -2);
  assert.equal(slippagePnl({ ...fill, action: "SELL" }, true), 2);
});

test("slippagePnl is unknown, not scaled by 1, without a required pip value (#784)", () => {
  const fill = { action: "buy", slippage: 0.001, filled_qty: 2, pip_value: null };
  assert.equal(slippagePnl(fill, true), null);
  assert.equal(slippagePnl(fill, false), -0.002);
  assert.equal(slippagePnl({ ...fill, slippage: null }, false), null);
});
