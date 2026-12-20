import assert from "node:assert/strict";
import test from "node:test";

import {
  backtestResultId,
  formatDuration,
  formatRelativeTime,
  taskCategory,
  taskCategoryLabel,
  taskMessage,
  taskProgressPercent,
  taskTypeLabel,
} from "../src/lib/taskView.ts";
import type { DataTaskStatusResponse } from "../src/api/types.ts";

function task(overrides: Partial<DataTaskStatusResponse> = {}): DataTaskStatusResponse {
  return {
    id: "task-1",
    name: "Refresh data",
    status: "running",
    ...overrides,
  };
}

test("task types come from category and fall back to kind/source", () => {
  assert.equal(taskTypeLabel(task({ category: "backtest" })), "Backtest");
  assert.equal(taskTypeLabel(task({ category: "optimization" })), "Optimization");
  assert.equal(taskTypeLabel(task({ category: "download" })), "Data download");
  assert.equal(taskTypeLabel(task({ category: "resample" })), "Resample");
  assert.equal(taskCategory(task({ kind: "backtest" })), "backtest");
  assert.equal(taskCategory(task({ kind: "optimization" })), "optimization");
  assert.equal(taskCategory(task({ kind: "agent_conversion" })), "optimization");
  assert.equal(taskCategory(task({ source: "resample" })), "resample");
  assert.equal(taskCategory(task({ kind: "data" })), "download");
  assert.equal(taskCategoryLabel("resample"), "Resample");
});

test("unknown task categories never guess a type", () => {
  assert.equal(taskCategory(task({ category: "mystery", kind: "mystery" })), "download");
  assert.equal(taskTypeLabel(task({ category: "", kind: "" })), "Data download");
});

test("progress is unknown when neither field is a finite number", () => {
  assert.equal(taskProgressPercent(task({ progress_percent: 42.5 })), 42.5);
  assert.equal(
    taskProgressPercent(task({ progress_percent: null, progress: { percent: 7 } })),
    7,
  );
  assert.equal(taskProgressPercent(task({ progress_percent: null, progress: null })), null);
  assert.equal(
    taskProgressPercent(task({ progress_percent: Number.NaN, progress: null })),
    null,
  );
  assert.equal(taskProgressPercent(task({ progress_percent: -5 })), 0);
  assert.equal(taskProgressPercent(task({ progress_percent: 150 })), 100);
});

test("duration formats whole units and never renders unknown as zero", () => {
  assert.equal(formatDuration(null), "—");
  assert.equal(formatDuration(undefined), "—");
  assert.equal(formatDuration(Number.NaN), "—");
  assert.equal(formatDuration(-1), "—");
  assert.equal(formatDuration(0), "0s");
  assert.equal(formatDuration(90), "1m 30s");
  assert.equal(formatDuration(3_600), "1h");
  assert.equal(formatDuration(3_661), "1h 1m");
  assert.equal(formatDuration(86_400 + 3_600), "1d 1h");
});

test("relative time handles missing, invalid and future values", () => {
  const now = Date.now();
  assert.equal(formatRelativeTime(null), "—");
  assert.equal(formatRelativeTime("not-a-date"), "—");
  assert.equal(formatRelativeTime(new Date(now + 60_000).toISOString()), "just now");
  assert.equal(formatRelativeTime(new Date(now - 45_000).toISOString()), "45s ago");
  assert.match(formatRelativeTime(new Date(now - 90_000).toISOString()), /min(s)? ago/);
  assert.match(
    formatRelativeTime(new Date(now - 3_600_000).toISOString()),
    /hour(s)? ago/,
  );
  assert.match(
    formatRelativeTime(new Date(now - 86_400_000).toISOString()),
    /day(s)? ago/,
  );
});

test("task message prefers progress text and falls back gracefully", () => {
  assert.equal(
    taskMessage(task({ progress_message: "Downloading bars" })),
    "Downloading bars",
  );
  assert.equal(
    taskMessage(task({ progress: { current: "Fetching" } as DataTaskStatusResponse["progress"] })),
    "Fetching",
  );
  assert.equal(taskMessage(task({ description: "Backtest EURUSD" })), "Backtest EURUSD");
  assert.equal(taskMessage(task({})), "Waiting for task output...");
});

test("backtest result links only read an id the payload actually has", () => {
  assert.equal(
    backtestResultId(task({ backtest_id: "bt-123" })),
    "bt-123",
  );
  assert.equal(
    backtestResultId(task({ result: { backtest_id: "bt-456" } })),
    "bt-456",
  );
  assert.equal(
    backtestResultId(task({ config: { backtest_id: "bt-789" } })),
    "bt-789",
  );
  assert.equal(
    backtestResultId(
      task({ config_json: JSON.stringify({ config: { backtest_id: "bt-999" } }) }),
    ),
    "bt-999",
  );
  assert.equal(backtestResultId(task({ result: null, config: null })), null);
  assert.equal(backtestResultId(task({})), null);
});