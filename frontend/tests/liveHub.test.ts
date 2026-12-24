import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import { act, createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import type { LiveAccount, LiveDeploymentConfig, LiveDeploymentStats } from "../src/api/types.ts";
import {
  countDeployments,
  deploymentDisplayStatus,
  deploymentProblems,
  filterDeployments,
  parseDeploymentFilters,
  serializeDeploymentFilters,
} from "../src/lib/liveHub.ts";
import { formatLivePrice } from "../src/features/live/liveFormat.ts";
import { createSerialQueue, type DeploymentStatsState } from "../src/lib/liveDeploymentStats.ts";
import { buildLiveHubFallbackStats } from "../src/lib/liveHubStats.ts";
import { bundleComponent, frontendRoot } from "./componentBundle.ts";
import { installJsdom } from "./killSwitchTestEnv.ts";

const LINK_SHIM = `
  import { createElement } from "react";
  export const Link = ({ to, children }) => createElement("a", { href: to }, children);
`;

const tables = (await bundleComponent(
  "live-deployment-tables-test",
  {
    stdin: {
      contents: `
        export { DeploymentsTable } from "./src/features/live/DeploymentsTable";
        export { LiveDetailDeploymentsTab } from "./src/features/live-detail/LiveDetailDeploymentsTab";
      `,
      sourcefile: path.join(frontendRoot, "live-deployment-tables.tsx"),
    },
  },
  [{ match: /react-router-dom$/, contents: LINK_SHIM }],
)) as Record<string, ComponentType<Record<string, unknown>>>;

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

test("a forex fill price keeps its pips", () => {
  // Recent fills printed 1.07025 as "1.07".
  assert.equal(formatLivePrice(1.07025), "1.07025");
  assert.equal(formatLivePrice(140.7), "140.70");
  assert.equal(formatLivePrice(null), "—");
});

const DEPLOYMENT_STATS: LiveDeploymentStats = {
  deployment_id: "dep-1",
  total_trades: 12,
  winning_trades: 7,
  losing_trades: 5,
  win_rate: 58.33,
  total_pnl: -41.5,
  last_signal_at: new Date(Date.now() - 3 * 3_600_000 - 60_000).toISOString(),
  last_signal_refused: false,
  missing_reasons: {},
};

/** The deployment row of the hub table and of the account page, as HTML. */
function deploymentRows(state: DeploymentStatsState): string[] {
  const statsOf = () => state;
  const noop = () => undefined;
  const pages: [string, Record<string, unknown>][] = [
    [
      "DeploymentsTable",
      {
        accounts: ACCOUNTS,
        filters: parseDeploymentFilters(new URLSearchParams()),
        busyIds: new Set(),
        onFiltersChange: noop,
        onPlay: noop,
        onPause: noop,
        onStop: noop,
        onDelete: noop,
      },
    ],
    ["LiveDetailDeploymentsTab", { fillDeploymentIds: [], loading: false, error: null }],
  ];
  return pages.map(([name, props]) => {
    const html = renderToStaticMarkup(
      createElement(tables[name], { ...props, statsOf, deployments: [deployment()] }),
    );
    return html.slice(html.indexOf("<tbody>"));
  });
}

test("both deployment tables show P&L, trades, win rate and the age of the last signal", () => {
  for (const row of deploymentRows({ status: "ready", stats: DEPLOYMENT_STATS })) {
    assert.match(row, /text-destructive[^>]*>-\$41\.50</);
    assert.match(row, />12 · 58%</);
    assert.match(row, />3 hours ago</);
  }
});

test("a refused last signal is labelled", () => {
  const stats = { ...DEPLOYMENT_STATS, last_signal_refused: true };
  for (const row of deploymentRows({ status: "ready", stats })) {
    assert.match(row, /3 hours ago · refused/);
  }
});

test("unknown deployment figures are a dash with the server's reason, never 0", () => {
  const stats: LiveDeploymentStats = {
    ...DEPLOYMENT_STATS,
    total_trades: null,
    win_rate: null,
    total_pnl: null,
    last_signal_at: null,
    last_signal_refused: null,
    missing_reasons: {
      total_pnl: "shared position",
      total_trades: "shared position",
      win_rate: "shared position",
      last_signal_at: "no signal recorded yet",
    },
  };
  for (const row of deploymentRows({ status: "ready", stats })) {
    assert.equal(row.match(/title="shared position"[^>]*>—</g)?.length, 2);
    assert.match(row, /title="no signal recorded yet"[^>]*>—</);
    assert.doesNotMatch(row, /\$0|>0/);
  }
});

test("no closed trade reads as 0 trades without a win rate", () => {
  const stats: LiveDeploymentStats = {
    ...DEPLOYMENT_STATS,
    total_trades: 0,
    win_rate: null,
    total_pnl: 0,
    missing_reasons: { win_rate: "no closed round trips to measure" },
  };
  for (const row of deploymentRows({ status: "ready", stats })) {
    assert.match(row, /title="no closed round trips to measure"[^>]*>0 · —</);
  }
});

test("a loading or failed stats read keeps the row and an enabled stop button", () => {
  for (const [state, reason] of [
    [{ status: "loading" }, "loading…"],
    [{ status: "error" }, "deployment stats could not be loaded"],
  ] as const) {
    const [hub, detail] = deploymentRows(state);
    for (const row of [hub, detail]) {
      assert.match(row, /donchian\.py/);
      assert.equal(row.split(`title="${reason}"`).length - 1, 3);
    }
    const stop = /<button[^>]*aria-label="Set status STOPPED"[^>]*>/.exec(hub)?.[0] ?? "";
    assert.ok(stop);
    assert.doesNotMatch(stop, /disabled=""/);
    // The table can be wider than the page: the controls must not scroll out of view.
    assert.match(hub, /<td[^>]*sticky right-0[^>]*><div[^>]*>(?:(?!<td).)*Set status STOPPED/);
  }
});

test("stats reads run one at a time and a failed one does not block the next", async () => {
  const inSequence = createSerialQueue(1_000);
  let running = 0;
  let most = 0;
  const read = (value: string, fails = false) =>
    inSequence(async () => {
      running += 1;
      most = Math.max(most, running);
      await new Promise((resolve) => setTimeout(resolve, 1));
      running -= 1;
      if (fails) throw new Error(value);
      return value;
    }, new AbortController().signal);
  const results = await Promise.allSettled([read("a"), read("b", true), read("c")]);
  assert.deepEqual(results.map((result) => result.status), ["fulfilled", "rejected", "fulfilled"]);
  assert.equal(most, 1);
});

test("a hung stats read ends after the time limit and the next one runs", async () => {
  const inSequence = createSerialQueue(20);
  const page = new AbortController().signal;
  const hung = inSequence(
    (signal) =>
      new Promise<string>((_resolve, reject) => {
        signal.addEventListener("abort", () => reject(new Error("timed out")));
      }),
    page,
  );
  const next = inSequence(async () => "read", page);
  const patience = new Promise<string>((resolve) => setTimeout(() => resolve("still waiting"), 1_000));

  await assert.rejects(Promise.race([hung, patience.then(() => undefined)]), /timed out/);
  assert.equal(await Promise.race([next, patience]), "read");
});

test("a read nobody waits for any more is not started", async () => {
  const inSequence = createSerialQueue(1_000);
  let started = false;
  const left = new AbortController();
  left.abort();
  await assert.rejects(
    inSequence(async () => {
      started = true;
    }, left.signal),
  );
  assert.equal(started, false);
});

type StatsAnswer = { deployments: Partial<LiveDeploymentStats>[] };

test("a new deployment is read at once while the other rows keep their figures", async () => {
  const probe = (await bundleComponent(
    "live-deployment-stats-hook-test",
    {
      stdin: {
        contents: `
          import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
          import { useLiveDeploymentStats } from "./src/features/live/useLiveDeploymentStats";
          export const client = new QueryClient();
          function Rows({ deployments }) {
            const statsOf = useLiveDeploymentStats(deployments);
            return deployments.map((item) => {
              const state = statsOf(item);
              return item.id + "=" + (state.status === "ready" ? state.stats.total_pnl : state.status);
            }).join(" ");
          }
          export function Harness(props) {
            return <QueryClientProvider client={client}><Rows {...props} /></QueryClientProvider>;
          }
        `,
        sourcefile: path.join(frontendRoot, "live-deployment-stats-hook.tsx"),
      },
    },
    [
      {
        match: /api\/client$/,
        contents: "export const getLiveDeploymentStats = (id) => globalThis.__readDeploymentStats(id);",
      },
    ],
  )) as { Harness: ComponentType<Record<string, unknown>>; client: { clear(): void } };
  installJsdom();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { createRoot } = await import("react-dom/client");

  const answers: ((answer: StatsAnswer) => void)[] = [];
  Object.assign(globalThis, {
    __readDeploymentStats: () =>
      new Promise<StatsAnswer>((resolve) => {
        answers.push(resolve);
      }),
  });
  const container = document.createElement("div");
  const root = createRoot(container);
  const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 5)));
  // An answer reaches the page over several timers, so its delay varies with the load.
  const shows = async (text: string) => {
    const deadline = Date.now() + 5_000;
    while (container.textContent !== text && Date.now() < deadline) await settle();
    assert.equal(container.textContent, text);
  };
  const show = async (...ids: string[]) => {
    const deployments = ids.map((id) => ({ id, account_id: "acc-1" }));
    await act(async () => root.render(createElement(probe.Harness, { deployments })));
    await settle();
  };

  try {
    await show("dep-1");
    answers[0]({ deployments: [{ deployment_id: "dep-1", total_pnl: 5 }] });
    await shows("dep-1=5");

    // The hub lists deployments anew every few seconds, in any order.
    await show("dep-1");
    assert.equal(answers.length, 1);

    await show("dep-2", "dep-1");
    assert.equal(container.textContent, "dep-2=loading dep-1=5");
    assert.equal(answers.length, 2);
    answers[1]({
      deployments: [
        { deployment_id: "dep-1", total_pnl: 6 },
        { deployment_id: "dep-2", total_pnl: 0 },
      ],
    });
    await shows("dep-2=0 dep-1=6");

    await show("dep-1", "dep-2");
    assert.equal(answers.length, 2);
  } finally {
    await act(async () => root.unmount());
    probe.client.clear();
  }
});
