import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { QueryClient } from "@tanstack/react-query";

import {
  BACKTEST_METADATA_QUERY_KEY,
  BACKTESTS_ALL_QUERY_KEY,
  BACKTEST_LIST_QUERY_KEY,
} from "../src/api/queryKeys.ts";

const source = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");

test("refreshing the backtest list also refreshes every page built from the same endpoint", async () => {
  const client = new QueryClient();
  client.setQueryData(BACKTEST_LIST_QUERY_KEY, []);
  client.setQueryData(BACKTEST_METADATA_QUERY_KEY, []);

  await client.invalidateQueries({ queryKey: BACKTESTS_ALL_QUERY_KEY });

  assert.equal(client.getQueryState(BACKTEST_LIST_QUERY_KEY)?.isInvalidated, true);
  assert.equal(client.getQueryState(BACKTEST_METADATA_QUERY_KEY)?.isInvalidated, true);
});

test("both backtest list hooks use the shared keys and neither caches for minutes", () => {
  const queries = source("../src/api/queries.ts");
  const listData = source("../src/features/backtests/useBacktestListData.ts");
  assert.match(queries, /queryKey: BACKTEST_METADATA_QUERY_KEY/);
  assert.match(listData, /queryKey: BACKTEST_LIST_QUERY_KEY/);
  const hook = queries.slice(queries.indexOf("export function useBacktestsAll"));
  assert.doesNotMatch(hook.slice(0, hook.indexOf("\n}\n")), /staleTime/);
});

test("renaming or deleting on the detail page refreshes the backtest list", () => {
  const detail = source("../src/pages/BacktestDetailPage.tsx");
  const afterCall = (call: string) => detail.slice(detail.indexOf(call), detail.indexOf(call) + 400);
  assert.match(afterCall("await renameBacktest("), /invalidateQueries\(\{ queryKey: BACKTESTS_ALL_QUERY_KEY \}\)/);
  assert.match(afterCall("await deleteBacktest("), /invalidateQueries\(\{ queryKey: BACKTESTS_ALL_QUERY_KEY \}\)/);
});
