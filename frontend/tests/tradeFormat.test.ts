import assert from "node:assert/strict";
import test from "node:test";

import { formatTradePrice, formatTradeQuantity, formatTradeSize } from "../src/lib/tradeFormat.ts";

test("prices of 1000 or more show two decimals", () => {
  // The defect: raw floats such as "$1,314.82598" (up to 5 decimals everywhere).
  assert.equal(formatTradePrice(1314.82598), "$1,314.83");
  assert.equal(formatTradePrice(4344.59591), "$4,344.60");
  assert.equal(formatTradePrice(1000), "$1,000.00");
});

test("prices from 10 to below 1000 show three decimals", () => {
  assert.equal(formatTradePrice(12.5), "$12.500");
  assert.equal(formatTradePrice(999.5), "$999.500");
});

test("prices below 10 keep at least two and at most five decimals", () => {
  assert.equal(formatTradePrice(9.99999), "$9.99999");
  assert.equal(formatTradePrice(1.2), "$1.20");
  assert.equal(formatTradePrice(0.123456789), "$0.12346");
});

test("a negative price keeps its sign in front of the currency symbol", () => {
  assert.equal(formatTradePrice(-1819.73), "-$1,819.73");
});

test("an unknown price renders as the em dash, never as $0", () => {
  assert.equal(formatTradePrice(null), "—");
  assert.equal(formatTradePrice(undefined), "—");
  assert.equal(formatTradePrice(Number.NaN), "—");
  assert.equal(formatTradePrice(Number.POSITIVE_INFINITY), "—");
});

test("quantities show up to four decimals and drop trailing zeros", () => {
  assert.equal(formatTradeQuantity(67024.1287), "67,024.1287");
  assert.equal(formatTradeQuantity(1.5), "1.5");
  assert.equal(formatTradeQuantity(2), "2");
  assert.equal(formatTradeQuantity(1.00000), "1");
  assert.equal(formatTradeQuantity(-3.5), "-3.5");
});

test("an unknown quantity renders as the em dash", () => {
  assert.equal(formatTradeQuantity(null), "—");
  assert.equal(formatTradeQuantity(Number.NaN), "—");
});

test("sizes round by magnitude and unknown is the em dash", () => {
  assert.equal(formatTradeSize(107708.3456), "107,708");
  assert.equal(formatTradeSize(28.7461), "28.75");
  assert.equal(formatTradeSize(0.123456), "0.1235");
  assert.equal(formatTradeSize(null), "—");
});
