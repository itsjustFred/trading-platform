import assert from "node:assert/strict";
import path from "node:path";
import test, { after } from "node:test";

import { act, createElement, type ComponentType } from "react";

import { bundleComponent, frontendRoot } from "./componentBundle.ts";
import { installJsdom } from "./killSwitchTestEnv.ts";

// Render test for the rebuilt BacktestsPage. The real page is bundled with
// esbuild (API client, toast and router swapped for shims, React Query real)
// and rendered into jsdom. It pins the rules a source-text check cannot see:
// an unmeasured metric is shown as an em dash and is never a zero, a narrowed
// range hides unmeasured rows, and the URL state drives the view.

declare global {
  var __btSearch: string | undefined;
  var __btRows: unknown[] | undefined;
  var __btPreviewCalls: string[][];
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const TOAST_SHIM = `
const showToast = () => {};
export function useToast() {
  return { showToast };
}
`;

// `useSearchParams` is stateful so the page's URL writes re-render it, the same
// way the real router does. The starting search comes from a global the test sets.
const ROUTER_SHIM = `
import { createElement, useCallback, useState } from "react";
export function Link({ to, children, ...rest }) {
  return createElement("a", { href: typeof to === "string" ? to : "#", ...rest }, children);
}
export function useNavigate() {
  return () => {};
}
export function useSearchParams() {
  const [search, setSearch] = useState(() => globalThis.__btSearch ?? "");
  const params = new URLSearchParams(search);
  const set = useCallback((next) => {
    setSearch((previous) => {
      const current = new URLSearchParams(previous);
      const out = typeof next === "function" ? next(current) : next;
      return out.toString();
    });
  }, []);
  return [params, set];
}
`;

const API_FUNCTIONS = [
  "getBacktestsAll",
  "getBacktestEquityPreviews",
  "getBacktestMatrix",
  "getBacktestDuplicates",
  "deduplicateBacktests",
  "removeEmptyBacktests",
  "deleteBacktestsBulk",
  "getSignalProcessors",
  "runBacktestFromSignals",
] as const;

const API_SHIM = `
${API_FUNCTIONS.map(
  (fn) => `export async function ${fn}(...args) {
  if ("${fn}" === "getBacktestsAll") return globalThis.__btRows ?? [];
  if ("${fn}" === "getBacktestEquityPreviews") {
    (globalThis.__btPreviewCalls ??= []).push(args[0]);
    return {};
  }
  if ("${fn}" === "getSignalProcessors") return [];
  return undefined;
}`,
).join("\n")}
export function getBacktestMatrixMatrixCsvUrl() { return "/matrix.csv"; }
export function getBacktestMatrixDailyEquityCsvUrl() { return "/daily.csv"; }
`;

// The harness is inline so the page and React Query come from the same bundle.
const HARNESS = `
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BacktestsPage } from ${JSON.stringify(path.join(frontendRoot, "src", "pages", "BacktestsPage.tsx"))};
export const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
export function Harness() {
  return <QueryClientProvider client={client}><BacktestsPage /></QueryClientProvider>;
}
`;

const { Harness, client } = (await bundleComponent(
  "backtests-page-test",
  { stdin: { contents: HARNESS, sourcefile: "backtests-page-harness.tsx" } },
  [
    { match: /toastContext$/, contents: TOAST_SHIM },
    { match: /api\/client$/, contents: API_SHIM },
    { match: /react-router-dom$/, contents: ROUTER_SHIM },
  ],
)) as {
  Harness: ComponentType;
  client: { clear(): void };
};

installJsdom();

const { createRoot } = await import("react-dom/client");

// ── fixtures ────────────────────────────────────────────────────────────────

function run(overrides: Record<string, unknown>) {
  return {
    symbols: ["EURUSD"],
    timeframe: "H1",
    total_return: 0.25,
    sharpe_ratio: 1.25,
    psr: 0.9,
    p_value: 0.02,
    cagr: 0.1,
    max_drawdown: -0.1,
    trade_count: 40,
    win_rate: 0.55,
    start_date: "2020-01-01",
    end_date: "2021-01-01",
    created_at: "2021-02-01T00:00:00Z",
    ...overrides,
  };
}

// Run B measured nothing but its identity: every metric is unknown.
const RUNS = [
  run({ id: "bt-alpha", strategy_name: "Alpha" }),
  run({
    id: "bt-beta",
    strategy_name: "Beta",
    sharpe_ratio: null,
    total_return: null,
    p_value: null,
    max_drawdown: null,
    win_rate: null,
    psr: null,
    cagr: null,
  }),
];

// ── render helpers ──────────────────────────────────────────────────────────

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let container: HTMLElement | null = null;
let root: ReturnType<typeof createRoot> | null = null;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function renderPage(search: string) {
  globalThis.__btSearch = search;
  globalThis.__btRows = RUNS;
  globalThis.__btPreviewCalls = [];
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(createElement(Harness));
  });
  await flush();
  await flush();
}

function rowFor(name: string): HTMLTableRowElement | undefined {
  return [...document.querySelectorAll("tbody tr")].find((row) =>
    row.textContent?.includes(name),
  ) as HTMLTableRowElement | undefined;
}

async function cleanup() {
  if (root) {
    await act(async () => {
      root!.unmount();
    });
    root = null;
  }
  container?.remove();
  container = null;
  document.body.innerHTML = "";
  client.clear();
}

after(() => {
  globalThis.__btSearch = undefined;
  globalThis.__btRows = undefined;
});

// ── tests ───────────────────────────────────────────────────────────────────

test("an unmeasured run shows em dashes in its row, never a zero", async () => {
  try {
    await renderPage("");
    assert.match(document.body.textContent ?? "", /2 runs · 2 shown/);

    const beta = rowFor("Beta");
    assert.ok(beta, "the Beta row renders");
    const cells = [...beta.querySelectorAll("td")].map((cell) => cell.textContent ?? "");
    assert.ok(cells.includes("—"), "unknown metrics render as an em dash");
    const text = beta.textContent ?? "";
    assert.doesNotMatch(text, /\b0\.00%/, "an unknown return is not 0.00%");
    assert.doesNotMatch(text, /\b0\.000\b/, "an unknown p-value is not 0.000");

    // The measured run keeps its real values.
    assert.match(rowFor("Alpha")?.textContent ?? "", /\+25\.00%/);
  } finally {
    await cleanup();
  }
});

test("a narrowed Sharpe range hides the run whose Sharpe is unmeasured", async () => {
  try {
    await renderPage("sharpe_min=0.5");
    assert.match(document.body.textContent ?? "", /2 runs · 1 shown/);
    assert.ok(rowFor("Alpha"));
    assert.equal(rowFor("Beta"), undefined);
  } finally {
    await cleanup();
  }
});

test("the URL can switch to cards, which follow the same unknown rules", async () => {
  try {
    await renderPage("view=cards");
    const cards = [...document.querySelectorAll("article")];
    assert.equal(cards.length, 2);
    const beta = cards.find((card) => card.textContent?.includes("Beta"));
    assert.ok(beta);
    assert.ok((beta.textContent ?? "").includes("—"));
    assert.doesNotMatch(beta.textContent ?? "", /\b0\.00%/);
  } finally {
    await cleanup();
  }
});

test("only the rows on screen request equity previews", async () => {
  try {
    await renderPage("");
    const requested = (globalThis.__btPreviewCalls ?? []).flat();
    assert.deepEqual(requested.sort(), ["bt-alpha", "bt-beta"]);
  } finally {
    await cleanup();
  }
});

test("Compare appears for two selected runs, and Delete for any selection", async () => {
  try {
    await renderPage("");
    const buttons = () => [...document.querySelectorAll("button")];
    assert.equal(buttons().find((b) => b.textContent?.includes("Compare")), undefined);

    const select = (name: string) => {
      const box = document.querySelector<HTMLInputElement>(
        `input[aria-label="Select ${name}"]`,
      );
      assert.ok(box, `checkbox for ${name} exists`);
      box.click();
    };
    await act(async () => {
      select("Alpha");
    });
    await flush();
    assert.ok(buttons().find((b) => b.textContent?.includes("Delete (1)")));
    assert.equal(buttons().find((b) => b.textContent?.includes("Compare")), undefined);

    await act(async () => {
      select("Beta");
    });
    await flush();
    const compare = buttons().find((b) => b.textContent?.includes("Compare (2)"));
    assert.ok(compare, "Compare shows for two selected runs");
    assert.equal(compare.disabled, false);
  } finally {
    await cleanup();
  }
});
