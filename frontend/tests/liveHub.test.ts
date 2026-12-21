import assert from "node:assert/strict";
import test from "node:test";

import type { LiveAccount, LiveDeploymentConfig } from "../src/api/types.ts";
import {
  countDeployments,
  deploymentDisplayStatus,
  deploymentProblems,
  filterDeployments,
  parseDeploymentFilters,
  serializeDeploymentFilters,
} from "../src/lib/liveHub.ts";
import { formatLivePrice } from "../src/features/live/liveFormat.ts";
import { buildLiveHubFallbackStats, withoutUnpricedPnl } from "../src/lib/liveHubStats.ts";

const ACCOUNTS: LiveAccount[] = [
  { id: "acc-1", name: "Main", broker: "alpaca", balance: 1000, is_demo: true },
  { id: "acc-2", name: "", broker: "ctrader", balance: 0, is_demo: false },
];

function deployment(overrides: Partial<LiveDeploymentConfig> = {}): LiveDeploymentConfig {
  return {
    id: "dep-1",
    strategy_name: "donchian.py",
    account_id: "acc-1",
    symbols: ["EURUSD", "GBPUSD"],
    timeframe: "1h",
    status: "ACTIVE",
    signal_source: "internal",
    signal_config: {},
    settings: {},
    ...overrides,
  };
}

test("URL filters fall back to 'all' for unknown values and round-trip", () => {
  const parsed = parseDeploymentFilters(new URLSearchParams("status=paused&account=acc-2&q=  eur "));
  assert.deepEqual(parsed, { status: "PAUSED", accountId: "acc-2", search: "eur" });

  const unknown = parseDeploymentFilters(new URLSearchParams("status=DELETED"));
  assert.deepEqual(unknown, { status: "all", accountId: "all", search: "" });

  assert.deepEqual(serializeDeploymentFilters(unknown), {});
  assert.deepEqual(serializeDeploymentFilters(parsed), {
    status: "PAUSED",
    account: "acc-2",
    q: "eur",
  });
});

test("filters combine by AND and search is case-insensitive over symbols and account name", () => {
  const rows = [
    deployment({ id: "a", status: "ACTIVE", account_id: "acc-1", symbols: ["EURUSD"] }),
    deployment({ id: "b", status: "PAUSED", account_id: "acc-1", symbols: ["AAPL"] }),
    deployment({ id: "c", status: "PAUSED", account_id: "acc-2", symbols: ["EURUSD"] }),
  ];
  const ids = (filters: Parameters<typeof filterDeployments>[1]) =>
    filterDeployments(rows, filters, ACCOUNTS).map((row) => row.id);

  assert.deepEqual(ids({ status: "all", accountId: "all", search: "" }), ["a", "b", "c"]);
  assert.deepEqual(ids({ status: "PAUSED", accountId: "all", search: "" }), ["b", "c"]);
  assert.deepEqual(ids({ status: "PAUSED", accountId: "acc-2", search: "eurusd" }), ["c"]);
  // acc-2 has no configured name, so its label is the broker descriptor.
  assert.deepEqual(ids({ status: "all", accountId: "all", search: "CTRADER" }), ["c"]);
  assert.deepEqual(ids({ status: "all", accountId: "all", search: "main" }), ["a", "b"]);
});

test("a halted entries flag and a conflict halt are problems; an empty list is no problem", () => {
  assert.deepEqual(deploymentProblems(deployment()), []);

  const halted = deploymentProblems(
    deployment({
      entries_halted: true,
      entries_halted_by: "reconciliation",
      entries_halted_at: "2026-12-20T10:00:00+00:00",
    }),
  );
  assert.equal(halted.length, 1);
  assert.equal(halted[0].key, "entries_halted");
  assert.equal(halted[0].tone, "danger");
  assert.match(halted[0].detail, /by reconciliation/);

  const conflictHalt = deploymentProblems(
    deployment({
      status: "PAUSED",
      broker_order_conflicts: [{ broker_order_id: "9" }],
      halted_for_broker_order_conflict: true,
    }),
  );
  assert.deepEqual(conflictHalt.map((problem) => problem.key), ["conflict_halt"]);
  assert.match(conflictHalt[0].detail, /1 unresolved broker order id conflict/);
});

test("a conflict on an ACTIVE deployment is a warning, and a truncated list says so", () => {
  const [warning] = deploymentProblems(
    deployment({
      broker_order_conflicts: [{}],
      broker_order_conflicts_truncated: true,
    }),
  );
  assert.equal(warning.key, "broker_conflict");
  assert.equal(warning.tone, "warning");
  assert.match(warning.detail, /1\+ unresolved/);
});

test("a STOPPED deployment without a confirmed sweep reads STOPPING, not STOPPED", () => {
  assert.deepEqual(
    deploymentDisplayStatus({ status: "STOPPED", exposure_may_be_open: true }).label,
    "STOPPING",
  );
  const confirmed = deploymentDisplayStatus({ status: "STOPPED", exposure_may_be_open: false });
  assert.equal(confirmed.label, "STOPPED");
  assert.equal(confirmed.tone, "danger");
  assert.equal(deploymentDisplayStatus({ status: "ACTIVE" }).tone, "success");
});

test("counts report total and active deployments", () => {
  assert.deepEqual(
    countDeployments([{ status: "ACTIVE" }, { status: "PAUSED" }, { status: "ACTIVE" }]),
    { total: 3, active: 2 },
  );
});

test("fallback stats with no trades report an unknown win rate, not 0%", () => {
  const stats = buildLiveHubFallbackStats([], [], null);
  assert.equal(stats.tradesCount, 0);
  assert.ok(Number.isNaN(stats.winRate));
});

test("an unpriced P&L is unknown with its reason, the other figures stay", () => {
  const stats = { ...buildLiveHubFallbackStats([], [], null), tradesCount: 3, totalPnl: -170_303 };

  const gated = withoutUnpricedPnl(stats, "no contract size");
  assert.ok(Number.isNaN(gated.totalPnl));
  assert.equal(gated.missingReasons?.total_pnl, "no contract size");
  assert.equal(gated.tradesCount, 3);
  assert.equal(withoutUnpricedPnl(stats, null).totalPnl, -170_303);
});

test("a forex fill price keeps its pips", () => {
  // Recent fills printed 1.07025 as "1.07".
  assert.equal(formatLivePrice(1.07025), "1.07025");
  assert.equal(formatLivePrice(140.7), "140.70");
  assert.equal(formatLivePrice(null), "—");
});
