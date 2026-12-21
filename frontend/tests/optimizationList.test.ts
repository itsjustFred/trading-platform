import assert from "node:assert/strict";
import test from "node:test";

import type { OptimizationOosEvidence } from "../src/lib/optimizationEvidence.ts";
import {
  DEFAULT_OPTIMIZATION_LIST_QUERY,
  defaultOrderFor,
  filterOptimizationRows,
  formatCreatedAt,
  formatOptimizationScore,
  formatSplit,
  numericStat,
  parseOptimizationListQuery,
  rowSymbols,
  serializeOptimizationListQuery,
  sortOptimizationRows,
  type OptimizationListRow,
} from "../src/lib/optimizationList.ts";

const EVIDENCE: OptimizationOosEvidence = {
  state: "available",
  label: "OOS available",
  message: "",
  tone: "",
  background: "",
  border: "",
  metricKey: "sharpe_ratio",
  oosValue: null,
} as OptimizationOosEvidence;

function row(overrides: Partial<OptimizationListRow>): OptimizationListRow {
  return {
    id: "opt-1",
    baseBacktestId: "bt-1",
    strategy: "EMA Cross",
    symbols: ["EURUSD"],
    timeframe: "1h",
    metric: "sharpe",
    metricKey: "sharpe_ratio",
    bestInSample: 1.5,
    bestOos: 0.8,
    nTrials: 100,
    split: "60 / 20 / 20",
    createdAt: "2026-01-02T00:00:00",
    oosEvidence: EVIDENCE,
    ...overrides,
  };
}

const ROWS = [
  row({ id: "a", strategy: "Donchian", bestInSample: 2, bestOos: null, createdAt: "2026-01-01T00:00:00" }),
  row({ id: "b", strategy: null, bestInSample: null, bestOos: 1, nTrials: 50, createdAt: "2026-03-01T00:00:00" }),
  row({ id: "c", strategy: "EMA Cross", bestInSample: 0.5, bestOos: 3, metric: "p_value", symbols: ["BTCUSDT"], createdAt: "2026-02-01T00:00:00" }),
];

test("default query is the table sorted newest first, and a bare URL parses to it", () => {
  assert.deepEqual(parseOptimizationListQuery(new URLSearchParams()), DEFAULT_OPTIMIZATION_LIST_QUERY);
  assert.equal(serializeOptimizationListQuery(DEFAULT_OPTIMIZATION_LIST_QUERY).toString(), "");
});

test("URL state round-trips and only non-default values are written", () => {
  const query = {
    strategy: "ema",
    symbol: "eur",
    metric: "p_value",
    sort: "best_oos" as const,
    order: "asc" as const,
    view: "cards" as const,
  };
  const params = serializeOptimizationListQuery(query);
  assert.deepEqual(parseOptimizationListQuery(params), query);
  assert.equal(params.get("order"), "asc");

  const nameSort = serializeOptimizationListQuery({
    ...DEFAULT_OPTIMIZATION_LIST_QUERY,
    sort: "strategy",
    order: "asc",
  });
  assert.equal(nameSort.get("order"), null, "a name column's default order is asc, so it is not written");
  assert.equal(nameSort.get("sort"), "strategy");
});

test("unknown sort keys and orders fall back to the defaults", () => {
  const query = parseOptimizationListQuery(new URLSearchParams("sort=bogus&order=sideways&view=grid"));
  assert.equal(query.sort, "created");
  assert.equal(query.order, "desc");
  assert.equal(query.view, "table");
});

test("default direction: scores and dates best-first, names A to Z", () => {
  assert.equal(defaultOrderFor("best_in_sample"), "desc");
  assert.equal(defaultOrderFor("created"), "desc");
  assert.equal(defaultOrderFor("strategy"), "asc");
});

test("filters match strategy and symbol by substring and metric exactly", () => {
  assert.deepEqual(
    filterOptimizationRows(ROWS, { strategy: "ema", symbol: "", metric: "" }).map((item) => item.id),
    ["c"],
  );
  assert.deepEqual(
    filterOptimizationRows(ROWS, { strategy: "", symbol: "usd", metric: "" }).map((item) => item.id),
    ["a", "b", "c"],
  );
  assert.deepEqual(
    filterOptimizationRows(ROWS, { strategy: "", symbol: "btc", metric: "" }).map((item) => item.id),
    ["c"],
  );
  assert.deepEqual(
    filterOptimizationRows(ROWS, { strategy: "", symbol: "", metric: "p_value" }).map((item) => item.id),
    ["c"],
  );
  // An unknown strategy (base run gone) does not match a strategy filter.
  assert.deepEqual(
    filterOptimizationRows(ROWS, { strategy: "don", symbol: "", metric: "" }).map((item) => item.id),
    ["a"],
  );
});

test("unknown scores sort last in both directions, never as zero", () => {
  const byScoreDesc = sortOptimizationRows(ROWS, "best_in_sample", "desc").map((item) => item.id);
  assert.deepEqual(byScoreDesc, ["a", "c", "b"]);

  const byScoreAsc = sortOptimizationRows(ROWS, "best_in_sample", "asc").map((item) => item.id);
  assert.deepEqual(byScoreAsc, ["c", "a", "b"]);

  const byOosAsc = sortOptimizationRows(ROWS, "best_oos", "asc").map((item) => item.id);
  assert.deepEqual(byOosAsc, ["b", "c", "a"]);
});

test("unknown strategy names sort last in both directions", () => {
  assert.deepEqual(sortOptimizationRows(ROWS, "strategy", "asc").map((item) => item.id), ["a", "c", "b"]);
  assert.deepEqual(sortOptimizationRows(ROWS, "strategy", "desc").map((item) => item.id), ["c", "a", "b"]);
});

test("created sort orders by date and does not reorder the input", () => {
  const before = ROWS.map((item) => item.id);
  assert.deepEqual(sortOptimizationRows(ROWS, "created", "desc").map((item) => item.id), ["b", "c", "a"]);
  assert.deepEqual(sortOptimizationRows(ROWS, "created", "asc").map((item) => item.id), ["a", "c", "b"]);
  assert.deepEqual(ROWS.map((item) => item.id), before);
});

test("trial count sort treats an unknown count as unmeasured", () => {
  const rows = [row({ id: "x", nTrials: null }), row({ id: "y", nTrials: 10 }), row({ id: "z", nTrials: 200 })];
  assert.deepEqual(sortOptimizationRows(rows, "trials", "desc").map((item) => item.id), ["z", "y", "x"]);
});

test("formatOptimizationScore shows null for unknown values and keeps the scales", () => {
  assert.equal(formatOptimizationScore("sharpe_ratio", null), null);
  assert.equal(formatOptimizationScore("sharpe_ratio", Number.NaN), null);
  assert.equal(formatOptimizationScore("sharpe_ratio", 1.23456), "1.235");
  assert.equal(formatOptimizationScore("total_pnl", 1234.5), "$1,234.50");
  assert.equal(formatOptimizationScore("p_value", 0.0123), "0.012");
});

test("formatSplit prints two-way and three-way splits", () => {
  assert.equal(formatSplit(0.6, 0.2, 0.2), "60 / 20 / 20");
  assert.equal(formatSplit(0.6, null, null), "60 / 40");
  assert.equal(formatSplit(0.7, undefined, 0), "70 / 30");
});

test("numericStat accepts finite numbers only", () => {
  assert.equal(numericStat({ sharpe_ratio: 1.5 }, "sharpe_ratio"), 1.5);
  assert.equal(numericStat({ sharpe_ratio: "1.5" }, "sharpe_ratio"), null);
  assert.equal(numericStat({ sharpe_ratio: Number.POSITIVE_INFINITY }, "sharpe_ratio"), null);
  assert.equal(numericStat(undefined, "sharpe_ratio"), null);
});

test("rowSymbols prefers the best run's symbols, then the base run's", () => {
  assert.deepEqual(rowSymbols({ best_symbols: [" EURUSD "], symbols: ["GBPUSD"] }, ["X"]), ["EURUSD"]);
  assert.deepEqual(rowSymbols({ best_symbols: [], symbols: ["GBPUSD"] }, ["X"]), ["GBPUSD"]);
  assert.deepEqual(rowSymbols({ best_symbols: [], symbols: [] }, ["X"]), ["X"]);
  assert.deepEqual(rowSymbols({}, undefined), []);
});

test("formatCreatedAt trims an ISO timestamp to minutes and keeps unknown text", () => {
  assert.equal(formatCreatedAt("2026-01-02T13:45:09.123456"), "2026-01-02 13:45");
  assert.equal(formatCreatedAt(""), "—");
  assert.equal(formatCreatedAt("yesterday"), "yesterday");
});
