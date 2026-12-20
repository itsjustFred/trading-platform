import assert from "node:assert/strict";
import test from "node:test";

import type { BacktestMetadataItem } from "../src/api/types.ts";

function item(overrides: Partial<BacktestMetadataItem> = {}): BacktestMetadataItem {
  return {
    id: "bt-1",
    strategy_name: "Alpha",
    symbols: ["EURUSD"],
    timeframe: "H1",
    total_return: 0.1,
    sharpe_ratio: 1.2,
    psr: 0.9,
    p_value: 0.03,
    cagr: 0.08,
    max_drawdown: -0.2,
    trade_count: 10,
    win_rate: 0.55,
    start_date: "2020-01-01",
    end_date: "2021-01-01",
    created_at: "2021-02-01T00:00:00Z",
    ...overrides,
  };
}

const params = (search: string) => new URLSearchParams(search);

test("an empty URL parses to the default list state", async () => {
  const { parseBacktestListQuery } = await import("../src/lib/backtestListQuery.ts");
  const query = parseBacktestListQuery(params(""));

  assert.equal(query.search, "");
  assert.deepEqual(query.strategies, []);
  assert.equal(query.sort, "created_at");
  assert.equal(query.order, "desc");
  assert.equal(query.view, "table");
  assert.equal(query.page, 1);
  assert.deepEqual(query.ranges, {});
});

test("unknown sort, view and page values fall back to the defaults", async () => {
  const { parseBacktestListQuery } = await import("../src/lib/backtestListQuery.ts");
  const query = parseBacktestListQuery(
    params("sort=bogus&order=sideways&view=grid&page=0"),
  );

  assert.equal(query.sort, "created_at");
  assert.equal(query.order, "desc");
  assert.equal(query.view, "table");
  assert.equal(query.page, 1);
});

test("repeated facet parameters and numeric bounds are read from the URL", async () => {
  const { parseBacktestListQuery } = await import("../src/lib/backtestListQuery.ts");
  const query = parseBacktestListQuery(
    params("strategy=A&strategy=B&symbol=EURUSD&tf=H1&sharpe_min=0.5&max_dd_max=20&trades_min=abc"),
  );

  assert.deepEqual(query.strategies, ["A", "B"]);
  assert.deepEqual(query.symbols, ["EURUSD"]);
  assert.deepEqual(query.timeframes, ["H1"]);
  assert.deepEqual(query.ranges.sharpe, { min: 0.5 });
  assert.deepEqual(query.ranges.maxDrawdown, { max: 20 });
  // A non-numeric bound is ignored rather than read as 0.
  assert.equal(query.ranges.tradeCount, undefined);
});

test("applying the default state removes owned parameters and keeps foreign ones", async () => {
  const { applyBacktestListQuery, parseBacktestListQuery } = await import(
    "../src/lib/backtestListQuery.ts"
  );
  const current = params("q=alpha&sort=sharpe_ratio&sharpe_min=1&other=kept");
  const query = parseBacktestListQuery(current);
  const cleared = applyBacktestListQuery(current, {
    ...query,
    search: "",
    sort: "created_at",
    ranges: {},
  });

  assert.equal(cleared.toString(), "other=kept");
});

test("apply then parse round-trips every owned field", async () => {
  const { applyBacktestListQuery, parseBacktestListQuery } = await import(
    "../src/lib/backtestListQuery.ts"
  );
  const query = {
    search: "alpha",
    strategies: ["A", "B"],
    symbols: ["EURUSD", "GBPUSD"],
    timeframes: ["H1"],
    sort: "p_value" as const,
    order: "asc" as const,
    view: "cards" as const,
    page: 3,
    ranges: { pValue: { min: 0.01, max: 0.2 }, tradeCount: { min: 5 } },
  };
  const written = applyBacktestListQuery(params(""), query);
  assert.deepEqual(parseBacktestListQuery(written), query);
});

test("text search matches strategy, symbol or id case-insensitively", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "bt-aaa", strategy_name: "MomentumAlpha", symbols: ["EURUSD"] }),
    item({ id: "bt-bbb", strategy_name: "Reversion", symbols: ["XAUUSD"] }),
  ];
  const bounds = buildBacktestListBounds(rows);
  const ids = (search: string) =>
    filterBacktestRows(rows, parseBacktestListQuery(params(`q=${search}`)), bounds).map(
      (row) => row.id,
    );

  assert.deepEqual(ids("momentum"), ["bt-aaa"]);
  assert.deepEqual(ids("xauusd"), ["bt-bbb"]);
  assert.deepEqual(ids("BT-BBB"), ["bt-bbb"]);
  assert.deepEqual(ids("nothing-matches"), []);
});

test("strategy and timeframe facets match any selected value, symbols need all of them", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "1", strategy_name: "A", timeframe: "H1", symbols: ["EURUSD", "GBPUSD"] }),
    item({ id: "2", strategy_name: "B", timeframe: "D1", symbols: ["EURUSD"] }),
    item({ id: "3", strategy_name: "C", timeframe: "M5", symbols: ["GBPUSD"] }),
  ];
  const bounds = buildBacktestListBounds(rows);
  const ids = (search: string) =>
    filterBacktestRows(rows, parseBacktestListQuery(params(search)), bounds).map(
      (row) => row.id,
    );

  assert.deepEqual(ids("strategy=A&strategy=C").sort(), ["1", "3"]);
  assert.deepEqual(ids("tf=H1&tf=D1").sort(), ["1", "2"]);
  assert.deepEqual(ids("symbol=EURUSD&symbol=GBPUSD"), ["1"]);
});

test("with default ranges, rows with unmeasured metrics stay visible", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "measured", sharpe_ratio: 1.0 }),
    item({ id: "unknown", sharpe_ratio: null }),
  ];
  const bounds = buildBacktestListBounds(rows);
  const visible = filterBacktestRows(rows, parseBacktestListQuery(params("")), bounds);

  assert.deepEqual(visible.map((row) => row.id).sort(), ["measured", "unknown"]);
});

test("a narrowed range never lets an unmeasured row through", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "low", sharpe_ratio: 0.2 }),
    item({ id: "high", sharpe_ratio: 2.0 }),
    item({ id: "unknown", sharpe_ratio: null }),
  ];
  const bounds = buildBacktestListBounds(rows);
  const visible = filterBacktestRows(
    rows,
    parseBacktestListQuery(params("sharpe_min=1")),
    bounds,
  );

  assert.deepEqual(visible.map((row) => row.id), ["high"]);
});

test("a bound outside the data span does not count as narrowing", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "measured", sharpe_ratio: 1.0 }),
    item({ id: "unknown", sharpe_ratio: null }),
  ];
  const bounds = buildBacktestListBounds(rows);
  // Below the lowest measured Sharpe: nothing is excluded, so the unknown stays.
  const visible = filterBacktestRows(
    rows,
    parseBacktestListQuery(params("sharpe_min=-100")),
    bounds,
  );

  assert.deepEqual(visible.map((row) => row.id).sort(), ["measured", "unknown"]);
});

test("percent metrics are filtered in display points, like the table shows them", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "ten", total_return: 0.1 }),
    item({ id: "forty", total_return: 0.4 }),
  ];
  const bounds = buildBacktestListBounds(rows);
  const visible = filterBacktestRows(
    rows,
    parseBacktestListQuery(params("return_min=20")),
    bounds,
  );

  assert.deepEqual(visible.map((row) => row.id), ["forty"]);
});

test("the trade-count range is applied", async () => {
  const { buildBacktestListBounds, filterBacktestRows, parseBacktestListQuery } =
    await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "few", trade_count: 2 }),
    item({ id: "many", trade_count: 40 }),
  ];
  const bounds = buildBacktestListBounds(rows);
  const visible = filterBacktestRows(
    rows,
    parseBacktestListQuery(params("trades_min=10")),
    bounds,
  );

  assert.deepEqual(visible.map((row) => row.id), ["many"]);
});

test("unmeasured values sort last in both directions", async () => {
  const { sortBacktestRows } = await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "unknown", sharpe_ratio: null }),
    item({ id: "low", sharpe_ratio: 0.5 }),
    item({ id: "high", sharpe_ratio: 2 }),
  ];

  assert.deepEqual(
    sortBacktestRows(rows, "sharpe_ratio", "asc").map((row) => row.id),
    ["low", "high", "unknown"],
  );
  assert.deepEqual(
    sortBacktestRows(rows, "sharpe_ratio", "desc").map((row) => row.id),
    ["high", "low", "unknown"],
  );
});

test("max drawdown sorts by magnitude, the figure the table shows", async () => {
  const { sortBacktestRows } = await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "shallow", max_drawdown: -0.05 }),
    item({ id: "deep", max_drawdown: -0.4 }),
    item({ id: "middle", max_drawdown: 0.2 }),
  ];

  assert.deepEqual(
    sortBacktestRows(rows, "max_drawdown", "asc").map((row) => row.id),
    ["shallow", "middle", "deep"],
  );
});

test("created date and strategy name sort, with id as the stable tie-break", async () => {
  const { sortBacktestRows } = await import("../src/lib/backtestListQuery.ts");
  const rows = [
    item({ id: "b", strategy_name: "Zeta", created_at: "2021-01-02T00:00:00Z" }),
    item({ id: "a", strategy_name: "Alpha", created_at: "2021-01-02T00:00:00Z" }),
    item({ id: "c", strategy_name: "Alpha", created_at: "2020-01-01T00:00:00Z" }),
  ];

  assert.deepEqual(
    sortBacktestRows(rows, "created_at", "desc").map((row) => row.id),
    ["a", "b", "c"],
  );
  assert.deepEqual(
    sortBacktestRows(rows, "strategy_name", "asc").map((row) => row.id),
    ["a", "c", "b"],
  );
});

test("paging: 50 rows per page, the last page holds the rest, out-of-range pages clamp", async () => {
  const { clampPage, pageCount, pageRows } = await import(
    "../src/lib/backtestListQuery.ts"
  );
  const rows = Array.from({ length: 120 }, (_, index) => index);

  assert.equal(pageCount(120), 3);
  assert.equal(pageCount(0), 1);
  assert.equal(pageRows(rows, 1).length, 50);
  assert.equal(pageRows(rows, 3).length, 20);
  assert.equal(clampPage(9, 120), 3);
  assert.equal(clampPage(0, 120), 1);
  assert.deepEqual(pageRows(rows, 9), pageRows(rows, 3));
});

test("bounds come from measured values only and fall back when nothing was measured", async () => {
  const { buildBacktestListBounds } = await import("../src/lib/backtestListQuery.ts");
  const bounds = buildBacktestListBounds([
    item({ sharpe_ratio: null }),
    item({ sharpe_ratio: 0.5 }),
    item({ sharpe_ratio: 1.5 }),
  ]);
  assert.deepEqual(bounds.sharpe, { min: 0.5, max: 1.5 });

  const none = buildBacktestListBounds([item({ sharpe_ratio: null })]);
  assert.deepEqual(none.sharpe, { min: -2, max: 3 });
});

test("active filter count and clear keep sort and view", async () => {
  const {
    buildBacktestListBounds,
    clearBacktestFilters,
    countActiveFilters,
    parseBacktestListQuery,
  } = await import("../src/lib/backtestListQuery.ts");
  const rows = [item({ sharpe_ratio: 0 }), item({ sharpe_ratio: 2 })];
  const bounds = buildBacktestListBounds(rows);
  const query = parseBacktestListQuery(
    params("q=x&strategy=A&sharpe_min=1&sharpe_max=5&sort=sharpe_ratio&view=cards"),
  );

  // Search, one facet, and one narrowed range. sharpe_max=5 is above the data
  // bound (2), so it does not narrow and is not counted.
  assert.equal(countActiveFilters(query, bounds), 3);

  const cleared = clearBacktestFilters(query);
  assert.equal(countActiveFilters(cleared, bounds), 0);
  assert.equal(cleared.sort, "sharpe_ratio");
  assert.equal(cleared.view, "cards");
});

test("sort clicks: a new key takes its default order, the active key flips", async () => {
  const { defaultSortOrder, parseBacktestListQuery, sortPatch } = await import(
    "../src/lib/backtestListQuery.ts"
  );
  const query = parseBacktestListQuery(params("sort=sharpe_ratio&order=desc&page=4"));

  assert.equal(defaultSortOrder("p_value"), "asc");
  assert.equal(defaultSortOrder("max_drawdown"), "asc");
  assert.equal(defaultSortOrder("sharpe_ratio"), "desc");
  assert.deepEqual(sortPatch(query, "sharpe_ratio"), { sort: "sharpe_ratio", order: "asc", page: 1 });
  assert.deepEqual(sortPatch(query, "p_value"), { sort: "p_value", order: "asc", page: 1 });
});

test("withUserRange sets one range and removes it once both ends are empty", async () => {
  const { withUserRange } = await import("../src/lib/backtestListQuery.ts");
  const set = withUserRange({}, "sharpe", { min: 1 });
  assert.deepEqual(set, { sharpe: { min: 1 } });
  assert.deepEqual(withUserRange(set, "sharpe", {}), {});
  // Other ranges are untouched.
  assert.deepEqual(withUserRange({ psr: { max: 0.5 } }, "sharpe", { max: 2 }), {
    psr: { max: 0.5 },
    sharpe: { max: 2 },
  });
});

test("facet options are unique and sorted, and skip empty values", async () => {
  const { listFacetOptions } = await import("../src/lib/backtestListQuery.ts");
  const options = listFacetOptions([
    item({ strategy_name: "Beta", timeframe: "H1", symbols: ["GBPUSD", "EURUSD"] }),
    item({ strategy_name: "Alpha", timeframe: "H1", symbols: ["EURUSD"] }),
    item({ strategy_name: "", timeframe: "", symbols: [] }),
  ]);

  assert.deepEqual(options.strategies, ["Alpha", "Beta"]);
  assert.deepEqual(options.symbols, ["EURUSD", "GBPUSD"]);
  assert.deepEqual(options.timeframes, ["H1"]);
});
