import assert from "node:assert/strict";
import test from "node:test";

import {
  formatLogModified,
  formatLogSize,
  isPollingLog,
  normalizeLevel,
  parseLogLine,
} from "../src/lib/logLines.ts";

test("normalizeLevel maps aliases onto the four viewer levels", () => {
  assert.equal(normalizeLevel("error"), "ERROR");
  assert.equal(normalizeLevel("WARN"), "WARNING");
  assert.equal(normalizeLevel("debug"), "DEBUG");
  assert.equal(normalizeLevel("notice"), "INFO");
  assert.equal(normalizeLevel(undefined), "INFO");
});

test("a JSON line keeps its level, module, function and data", () => {
  const line = JSON.stringify({
    timestamp: "2026-12-20T14:03:09+00:00",
    level: "warning",
    module: "live-runner",
    function: "poll",
    message: "broker slow",
    data: { path: "/api/live/trades/1" },
  });
  const entry = parseLogLine(line);
  assert.equal(entry.isJson, true);
  assert.equal(entry.level, "WARNING");
  assert.equal(entry.module, "live-runner");
  assert.equal(entry.func, "poll");
  assert.equal(entry.message, "broker slow");
  assert.deepEqual(entry.data, { path: "/api/live/trades/1" });
  assert.equal(entry.timestampShort, "14:03:09");
});

test("a plain uvicorn line strips its level prefix and is attributed to uvicorn", () => {
  const entry = parseLogLine("INFO:     127.0.0.1:5000 - \"GET /api/tasks HTTP/1.1\" 200");
  assert.equal(entry.isJson, false);
  assert.equal(entry.level, "INFO");
  assert.equal(entry.module, "uvicorn");
  assert.ok(!entry.message.startsWith("INFO"));
});

test("a plain line with a dotted module and timestamp is parsed", () => {
  const entry = parseLogLine("2026-12-20 14:03:09 ERROR runner.grid: grid failed");
  assert.equal(entry.level, "ERROR");
  assert.equal(entry.timestampLong, "2026-12-20 14:03:09");
  assert.equal(entry.module, "runner");
  assert.equal(entry.func, "grid");
});

test("polling requests are recognised from JSON path data and from plain text", () => {
  const polling = parseLogLine(
    JSON.stringify({ message: "request", data: { path: "/api/data/tasks?limit=5" } }),
  );
  const trades = parseLogLine(
    JSON.stringify({ message: "request", data: { path: "/api/live/trades/42" } }),
  );
  const backtest = parseLogLine(
    JSON.stringify({ message: "request", data: { path: "/api/backtests/all" } }),
  );
  assert.equal(isPollingLog(polling), true);
  assert.equal(isPollingLog(trades), true);
  const deploymentStats = parseLogLine(
    JSON.stringify({ message: "request", data: { path: "/api/live/deployment-stats/42" } }),
  );
  assert.equal(isPollingLog(deploymentStats), true);
  assert.equal(isPollingLog(backtest), false);
  assert.equal(
    isPollingLog(parseLogLine('INFO: "GET /api/data/tasks HTTP/1.1" 200')),
    true,
  );
});

test("formatLogSize shows unknown sizes as a dash and scales units", () => {
  assert.equal(formatLogSize(null), "—");
  assert.equal(formatLogSize(undefined), "—");
  assert.equal(formatLogSize(Number.NaN), "—");
  assert.equal(formatLogSize(512), "512 B");
  assert.equal(formatLogSize(3584), "3.5 KB");
  assert.equal(formatLogSize(5 * 1024 * 1024), "5.0 MB");
});

test("formatLogModified shows missing or invalid dates as a dash", () => {
  assert.equal(formatLogModified(null), "—");
  assert.equal(formatLogModified("not a date"), "—");
  assert.match(formatLogModified("2026-12-20T14:03:00"), /^2026-12-20 \d{2}:03$/);
});
