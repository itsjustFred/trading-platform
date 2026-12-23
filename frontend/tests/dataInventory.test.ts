import assert from "node:assert/strict";
import test from "node:test";

import {
  filterInventory,
  summarizeProviders,
  type DataSourceRow,
} from "../src/lib/dataInventory.ts";

const row = (overrides: Partial<DataSourceRow>): DataSourceRow => ({
  provider: "dukascopy",
  category: "Forex",
  symbol: "EURUSD",
  timeframe: "1h",
  start: "2020-01-01",
  end: "2020-06-30",
  rows: 1000,
  sizeMb: 10,
  ...overrides,
});

test("summarizeProviders totals files, distinct instruments, size and range per provider", () => {
  const summaries = summarizeProviders([
    row({ symbol: "EURUSD", timeframe: "1h", sizeMb: 10, start: "2020-01-01", end: "2020-06-30" }),
    row({ symbol: "EURUSD", timeframe: "1d", sizeMb: 2, start: "2019-06-01", end: "2020-03-01" }),
    row({ provider: "yfinance", category: "Equities", symbol: "AAPL", sizeMb: 5 }),
  ]);

  assert.deepEqual(
    summaries.map((item) => item.provider),
    ["dukascopy", "yfinance"],
  );
  const dukascopy = summaries[0];
  assert.equal(dukascopy.label, "Dukascopy");
  assert.equal(dukascopy.symbols, 1);
  assert.equal(dukascopy.files, 2);
  assert.equal(dukascopy.sizeMb, 12);
  assert.equal(dukascopy.start, "2019-06-01");
  assert.equal(dukascopy.end, "2020-06-30");
});

test("summarizeProviders skips the synthetic mixed label and blank providers", () => {
  const summaries = summarizeProviders([
    row({ provider: "mixed" }),
    row({ provider: "" }),
    row({ provider: "alpaca", symbol: "SPY" }),
  ]);
  assert.deepEqual(
    summaries.map((item) => item.provider),
    ["alpaca"],
  );
});

test("summarizeProviders keeps an unknown range as null instead of inventing one", () => {
  const [only] = summarizeProviders([row({ provider: "dolthub", start: null, end: null, sizeMb: 0 })]);
  assert.equal(only.start, null);
  assert.equal(only.end, null);
  assert.equal(only.sizeMb, 0);
});

test("filterInventory filters by provider and search, keeping input order", () => {
  const rows = [
    { symbol: "EURUSD", category: "Forex", sources: ["dukascopy"] },
    { symbol: "AAPL", category: "Equities", sources: ["yfinance", "alpaca"] },
    { symbol: "XAUUSD", category: "Metals", sources: ["dukascopy"] },
  ];

  assert.deepEqual(
    filterInventory(rows, { provider: "dukascopy", search: "" }).map((item) => item.symbol),
    ["EURUSD", "XAUUSD"],
  );
  assert.deepEqual(
    filterInventory(rows, { provider: "alpaca", search: "" }).map((item) => item.symbol),
    ["AAPL"],
  );
  assert.deepEqual(
    filterInventory(rows, { provider: null, search: "  metals " }).map((item) => item.symbol),
    ["XAUUSD"],
  );
  assert.deepEqual(
    filterInventory(rows, { provider: null, search: "usd" }).map((item) => item.symbol),
    ["EURUSD", "XAUUSD"],
  );
});
