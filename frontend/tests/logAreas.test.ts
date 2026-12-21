import assert from "node:assert/strict";
import test from "node:test";

import {
  ALL_AREAS,
  countLogFiles,
  filterLogFilesByArea,
  logAreaOf,
  logStem,
} from "../src/lib/logAreas.ts";

const AGGREGATE = "ALL_LOGS";

test("live files map to Live, including the live runner and account discovery", () => {
  assert.equal(logAreaOf("live-runner.log"), "Live");
  assert.equal(logAreaOf("live-runner.log.2"), "Live");
  assert.equal(logAreaOf("live_runner.shutdown.log"), "Live");
  assert.equal(logAreaOf("live-account-discovery.log"), "Live");
  assert.equal(logAreaOf("risk.log"), "Live");
});

test("backtest engine files map to Backtests by dotted prefix", () => {
  assert.equal(logAreaOf("runner.log"), "Backtests");
  assert.equal(logAreaOf("runner.engines.base.log"), "Backtests");
  assert.equal(logAreaOf("runner.grid.log"), "Backtests");
  assert.equal(logAreaOf("runner.matrix.log"), "Backtests");
});

test("prefix rules only match whole tokens, not longer words", () => {
  assert.equal(logAreaOf("runners-audit.log"), "Other");
  assert.equal(logAreaOf("database.log"), "Other");
  assert.equal(logAreaOf("livestock.log"), "Other");
});

test("signal archive files map to Live, the feed that drives live trading", () => {
  assert.equal(logAreaOf("signal-archive.log"), "Live");
});

test("data, viewer and scheduler files map to their areas", () => {
  assert.equal(logAreaOf("data-tools.log"), "Data");
  assert.equal(logAreaOf("data_tools.cache.log"), "Data");
  assert.equal(logAreaOf("dukascopy.log"), "Data");
  assert.equal(logAreaOf("viewer.log"), "Viewer/API");
  assert.equal(logAreaOf("scheduler.log"), "Scheduler");
});

test("unknown and script files fall back to Other", () => {
  assert.equal(logAreaOf("alerts.log"), "Other");
  assert.equal(logAreaOf("scripts.dedupe-executions.log"), "Other");
});

test("logStem strips the .log suffix and rotation index, case-insensitively", () => {
  assert.equal(logStem("Live-Runner.log"), "live-runner");
  assert.equal(logStem("runner.log.1"), "runner");
  assert.equal(logStem("runner"), "runner");
});

test("filterLogFilesByArea keeps every real file when no area is selected", () => {
  const files = [AGGREGATE, "live-runner.log", "viewer.log", "alerts.log"];
  assert.deepEqual(filterLogFilesByArea(files, ALL_AREAS, AGGREGATE), files);
});

test("filterLogFilesByArea narrows to one area and drops the aggregate", () => {
  const files = [AGGREGATE, "live-runner.log", "viewer.log", "live-account-discovery.log"];
  assert.deepEqual(filterLogFilesByArea(files, "Live", AGGREGATE), [
    "live-runner.log",
    "live-account-discovery.log",
  ]);
  assert.deepEqual(filterLogFilesByArea(files, "Scheduler", AGGREGATE), []);
});

test("the files count leaves out the aggregate stream", () => {
  // The defect: the Files panel counted "All logs" too, so it read 4 while the
  // page header said 3 files.
  assert.equal(countLogFiles(["ALL_LOGS", "a.log", "b.log", "c.log"], AGGREGATE), 3);
  assert.equal(countLogFiles([AGGREGATE], AGGREGATE), 0);
  assert.equal(countLogFiles([], AGGREGATE), 0);
});
