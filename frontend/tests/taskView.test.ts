import assert from "node:assert/strict";
import test from "node:test";

import { act, createElement, type ComponentType } from "react";

import {
  backtestResultId,
  formatDuration,
  formatRelativeTime,
  runningTaskCount,
  taskCategory,
  taskCategoryLabel,
  taskMessage,
  taskProgressPercent,
  taskStatusCounts,
  taskTypeLabel,
} from "../src/lib/taskView.ts";
import type { DataTaskStatusResponse } from "../src/api/types.ts";
import { bundleComponent } from "./componentBundle.ts";
import { installJsdom } from "./killSwitchTestEnv.ts";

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
// ── task list limit (#786): the real page and sidebar entry in jsdom ────────

type ListedTask = { id: string; name: string; status: string; source?: string };
type TaskListPayload = { tasks: ListedTask[]; status_counts?: Record<string, number> };

declare global {
  var __taskListUrl: string;
  var __taskListCalls: Array<number | "counts" | undefined>;
  var __taskListRespond: (limit: number | "counts" | undefined) => Promise<TaskListPayload>;
}

const { TaskHubPage, TaskManager, QueryClient, QueryClientProvider } =
  (await bundleComponent(
    "task-list-limit-test",
    {
      stdin: {
        contents: `
          export { TaskHubPage } from "./src/pages/TaskHub";
          export { TaskManager } from "./src/components/TaskManager";
          export { QueryClient, QueryClientProvider } from "@tanstack/react-query";
        `,
        sourcefile: "task-list-limit-probe.tsx",
      },
    },
    [
      { match: /toastContext$/, contents: "export const useToast = () => ({ showToast() {} });" },
      {
        // The real router bundles react-dom's CJS build, which esbuild cannot
        // inline here. Search params keep their state, as in the real hook.
        match: /react-router-dom$/,
        contents: `
          import { createElement, useState } from "react";
          export const Link = ({ to, children, ...rest }) =>
            createElement("a", { href: to, ...rest }, children);
          export const useSearchParams = () => {
            const [params, setParams] = useState(
              () => new URL(globalThis.__taskListUrl, "http://localhost").searchParams,
            );
            return [params, (next) =>
              setParams((previous) =>
                new URLSearchParams(typeof next === "function" ? next(previous) : next))];
          };
        `,
      },
      { match: /LiveTerminal$/, contents: "export const LiveTerminal = () => null;" },
      {
        match: /api\/client$/,
        contents: `
          const unused = async () => ({});
          export { unused as cancelDataTask, unused as getDataTask, unused as pauseDataTask };
          export { unused as restartDataTask, unused as resumeDataTask };
          export const listDataTasks = (limit) => {
            globalThis.__taskListCalls.push(limit);
            return globalThis.__taskListRespond(limit);
          };
          export const listTasks = () => listDataTasks();
          export const getDataTaskCounts = () => {
            globalThis.__taskListCalls.push("counts");
            return globalThis.__taskListRespond("counts");
          };
        `,
      },
    ],
  )) as Record<string, ComponentType<Record<string, unknown>>> & {
    QueryClient: new (options: unknown) => { clear(): void };
  };

installJsdom();
const { createRoot } = await import("react-dom/client");

const HISTORY: ListedTask[] = [
  { id: "run", name: "Running job", status: "running" },
  // Newest first. "Old failure" and "Old resample" are beyond any limit of 50.
  ...Array.from({ length: 58 }, (_, index) => ({
    id: `done-${index}`,
    name: `Finished job ${index}`,
    status: "completed",
  })),
  { id: "old-failure", name: "Old failure", status: "failed" },
  { id: "old-resample", name: "Old resample", status: "completed", source: "resample" },
];
const HISTORY_COUNTS = { running: 1, completed: 59, failed: 1 };

/** What the server does: every open task plus the newest finished ones. */
function listed(limit: number | "counts" | undefined, history = HISTORY): TaskListPayload {
  const finished = history.filter((entry) => entry.status !== "running");
  const kept = new Set(finished.slice(0, typeof limit === "number" ? limit : finished.length));
  const status_counts: Record<string, number> = {};
  for (const { status } of history) status_counts[status] = (status_counts[status] ?? 0) + 1;
  return {
    tasks: history.filter((entry) => entry.status === "running" || kept.has(entry)),
    status_counts,
  };
}

async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

async function mount(
  t: { after(fn: () => Promise<void>): void },
  component: ComponentType<Record<string, unknown>>,
  url = "/tasks",
) {
  globalThis.__taskListCalls = [];
  globalThis.__taskListUrl = url;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  t.after(async () => {
    await act(async () => root.unmount());
    client.clear();
    host.remove();
  });
  await act(async () => {
    root.render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(component),
      ),
    );
  });
  await settle();
  return host;
}

function button(host: HTMLElement, label: string): HTMLButtonElement | undefined {
  return Array.from(host.querySelectorAll("button")).find(
    (candidate) => candidate.textContent?.trim() === label,
  );
}

function statCard(host: HTMLElement, label: string): string | undefined {
  const title = Array.from(host.querySelectorAll("div.truncate")).find(
    (candidate) => candidate.textContent === label,
  );
  return title?.nextElementSibling?.textContent ?? undefined;
}

const NOTICE = /Showing the 50 most recent finished tasks/;

test("the task hub asks for 50 finished tasks, says so, and loads all on request", async (t) => {
  globalThis.__taskListRespond = async (limit) => listed(limit);
  const host = await mount(t, TaskHubPage);

  assert.deepEqual(globalThis.__taskListCalls, [50]);
  assert.match(host.textContent ?? "", NOTICE);
  assert.match(host.textContent ?? "", /10 older ones are not loaded/);
  assert.doesNotMatch(host.textContent ?? "", /Old failure/);

  await act(async () => button(host, "Load all")!.click());
  await settle();

  assert.deepEqual(globalThis.__taskListCalls, [50, undefined]);
  assert.match(host.textContent ?? "", /Old failure/);
  assert.doesNotMatch(host.textContent ?? "", NOTICE);
  assert.equal(button(host, "Load all"), undefined);
});

test("the task hub totals count the finished tasks that are not loaded", async (t) => {
  globalThis.__taskListRespond = async (limit) => listed(limit);
  const host = await mount(t, TaskHubPage);

  assert.equal(statCard(host, "Running"), "1");
  assert.equal(statCard(host, "Completed"), "59");
  assert.equal(statCard(host, "Failed"), "1");
  assert.equal(statCard(host, "Loaded"), "51");
});

for (const [filter, expected] of [
  ["q=old%20failure", /Old failure/],
  ["status=failed", /Old failure/],
  ["status=terminal", /Old failure/],
  ["type=resample", /Old resample/],
] as const) {
  test(`the task hub filter ${filter} searches the whole history`, async (t) => {
    globalThis.__taskListRespond = async (limit) => listed(limit);
    const host = await mount(t, TaskHubPage, `/tasks?${filter}`);

    assert.deepEqual(globalThis.__taskListCalls, [undefined]);
    assert.match(host.textContent ?? "", expected);
    assert.doesNotMatch(host.textContent ?? "", NOTICE);
  });
}

test("the active filter needs no finished tasks and shows no notice", async (t) => {
  globalThis.__taskListRespond = async (limit) => listed(limit);
  const host = await mount(t, TaskHubPage, "/tasks?status=active");

  assert.deepEqual(globalThis.__taskListCalls, [50]);
  assert.match(host.textContent ?? "", /Running job/);
  assert.doesNotMatch(host.textContent ?? "", NOTICE);
});

test("a filter does not claim 'no match' while the whole history is loading", async (t) => {
  globalThis.__taskListRespond = (limit) =>
    limit === undefined ? new Promise(() => {}) : Promise.resolve(listed(limit));
  const host = await mount(t, TaskHubPage);

  const status = Array.from(host.querySelectorAll("select")).find((select) =>
    Array.from(select.options).some((option) => option.value === "failed"),
  )!;
  await act(async () => {
    status.value = "failed";
    status.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  await settle();

  assert.deepEqual(globalThis.__taskListCalls, [50, undefined]);
  assert.doesNotMatch(host.textContent ?? "", /No tasks match/);
  assert.match(host.textContent ?? "", /Loading all tasks/);
});

test("a complete history shows no notice", async (t) => {
  globalThis.__taskListRespond = async (limit) => listed(limit, HISTORY.slice(0, 51));
  const host = await mount(t, TaskHubPage);

  assert.match(host.textContent ?? "", /Finished job 49/);
  assert.doesNotMatch(host.textContent ?? "", NOTICE);
});

test("the sidebar polls the counts only, never the task list", async (t) => {
  globalThis.__taskListRespond = async () => ({ tasks: [], status_counts: HISTORY_COUNTS });
  const host = await mount(t, TaskManager);

  assert.deepEqual(globalThis.__taskListCalls, ["counts"]);
  assert.match(host.textContent ?? "", /1 running · 61 total/);
});

test("the sidebar still counts when an older server answers with every task", async (t) => {
  globalThis.__taskListRespond = async () => ({ tasks: HISTORY });
  const host = await mount(t, TaskManager);

  assert.match(host.textContent ?? "", /1 running · 61 total/);
});

test("queued and starting tasks count as running, paused and finished ones do not", () => {
  const status_counts = { queued: 1, starting: 2, running: 4, paused: 8, completed: 16, manual_required: 32 };
  assert.equal(runningTaskCount({ tasks: [], status_counts }), 7);
  assert.equal(runningTaskCount({ tasks: [], status_counts: {} }), 0);
});

test("a server without status counts falls back to counting the listed tasks", () => {
  const tasks = HISTORY.map((entry) => task(entry));
  assert.deepEqual(taskStatusCounts({ tasks }), HISTORY_COUNTS);
  assert.deepEqual(
    taskStatusCounts({ tasks: tasks.slice(0, 1), status_counts: HISTORY_COUNTS }),
    HISTORY_COUNTS,
  );
});
