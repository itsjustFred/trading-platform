import assert from "node:assert/strict";
import { mkdirSync } from "node:fs";
import path from "node:path";
import test, { after, beforeEach } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import { build, type Plugin } from "esbuild";
import { act, createElement, type ComponentType } from "react";

import { installJsdom } from "./killSwitchTestEnv.ts";

// Behavioural tests for PortfoliosPage's destructive flows: the real page is
// bundled with esbuild (API client, toast context and router swapped for
// recording shims) and rendered into jsdom. These pin the two defects a
// source-text assertion cannot see: a ConfirmDialog that never closes after
// the delete settles, and a duplicates summary modal that stays stacked under
// the dry-run confirm modal.

declare global {
  var __pfApiCalls: Array<{ fn: string; args?: unknown }>;
  var __pfApiResponder: ((call: { fn: string; args?: unknown }) => unknown) | undefined;
  var __pfToasts: Array<{ message: string; tone?: string }>;
  var __pfNavCalls: unknown[];
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const here = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(here, "..");

// showToast and the navigate stub must be referentially stable: the page
// lists them in useCallback/useEffect deps, and a fresh function per render
// would re-fire the load effect forever.
const TOAST_SHIM = `
const showToast = (message, tone) => {
  (globalThis.__pfToasts ??= []).push({ message, tone });
};
export function useToast() {
  return { showToast };
}
`;

const ROUTER_SHIM = `
import { createElement } from "react";
const navigate = (...args) => {
  (globalThis.__pfNavCalls ??= []).push(args);
};
const location = { pathname: "/portfolios" };
const params = {};
export function Link({ to, children, ...rest }) {
  return createElement("a", { href: typeof to === "string" ? to : "#", ...rest }, children);
}
export function useNavigate() {
  return navigate;
}
export function useLocation() {
  return location;
}
export function useParams() {
  return params;
}
`;

const API_FUNCTIONS = [
  "createPortfolio",
  "deduplicatePortfolios",
  "deletePortfolio",
  "deletePortfoliosBulk",
  "getPortfolioDuplicates",
  "getPortfolios",
  "getSignalProcessors",
  "getStrategies",
  "getSymbols",
  "removeEmptyPortfolios",
] as const;

const API_SHIM = `
${API_FUNCTIONS.map(
  (fn) => `export async function ${fn}(...args) {
  const call = { fn: "${fn}", args: args[0] };
  (globalThis.__pfApiCalls ??= []).push(call);
  const responder = globalThis.__pfApiResponder;
  if (responder) return responder(call);
  return undefined;
}`,
).join("\n")}
`;

const shimPlugin: Plugin = {
  name: "portfolios-page-test-shims",
  setup(build) {
    build.onResolve({ filter: /toastContext$/ }, () => ({
      path: "toast-shim",
      namespace: "pf-shim",
    }));
    build.onResolve({ filter: /api\/client$/ }, () => ({
      path: "api-shim",
      namespace: "pf-shim",
    }));
    build.onResolve({ filter: /react-router-dom$/ }, () => ({
      path: "router-shim",
      namespace: "pf-shim",
    }));
    build.onLoad({ filter: /.*/, namespace: "pf-shim" }, (args) => ({
      contents:
        args.path === "toast-shim"
          ? TOAST_SHIM
          : args.path === "api-shim"
            ? API_SHIM
            : ROUTER_SHIM,
      loader: "js",
    }));
  },
};

const outDir = path.join(frontendRoot, "node_modules", ".cache", "portfolios-page-test");
mkdirSync(outDir, { recursive: true });
const outfile = path.join(outDir, "page.mjs");
await build({
  entryPoints: [path.join(frontendRoot, "src", "pages", "PortfoliosPage.tsx")],
  bundle: true,
  format: "esm",
  platform: "node",
  jsx: "automatic",
  mainFields: ["module", "main"],
  outfile,
  plugins: [shimPlugin],
  external: ["react", "react/jsx-runtime"],
  logLevel: "silent",
});

const { PortfoliosPage } = (await import(pathToFileURL(outfile).href)) as {
  PortfoliosPage: ComponentType<Record<string, unknown>>;
};

installJsdom();

const { createRoot } = await import("react-dom/client");

// ── fixtures ────────────────────────────────────────────────────────────────

const PORTFOLIO = {
  id: "p1",
  name: "Alpha",
  account_capital: 100000,
  strategy_count: 1,
  sharpe: null,
  cagr: null,
  net_profit: null,
  created_at: "2026-01-01T00:00:00Z",
};

const MAINTENANCE_ITEM = {
  id: "p1",
  status: "deleted",
  database: "portfolios",
  artifact: "",
};

const DEDUP_DRY_RUN = {
  dry_run: true,
  deleted_ids: [],
  kept_ids: ["p1"],
  candidate_ids: ["p1"],
  skipped_ids: [],
  groups_affected: 1,
  items: [
    {
      id: "p1",
      name: "Alpha",
      component_count: 1,
      fingerprint: "fp-duplicate-1",
    },
  ],
};

const DEDUP_CONFIRM = {
  dry_run: false,
  deleted_ids: ["p1"],
  kept_ids: [],
  candidate_ids: ["p1"],
  skipped_ids: [],
  groups_affected: 1,
  items: [MAINTENANCE_ITEM],
};

const DUPLICATES = {
  groups: [
    {
      fingerprint: "fp-duplicate-1",
      name: "Alpha",
      account_capital: 100000,
      component_count: 1,
      portfolios: [
        { id: "p1", name: "Alpha", created_at: "2026-01-01T00:00:00Z" },
      ],
    },
  ],
  total_groups: 1,
  total_portfolios: 1,
};

function defaultResponder(call: { fn: string; args?: unknown }) {
  const args = (call.args ?? {}) as Record<string, unknown>;
  switch (call.fn) {
    case "getPortfolios":
      return [PORTFOLIO];
    case "getStrategies":
      return [];
    case "getSymbols":
      return { symbols: [] };
    case "getSignalProcessors":
      return [];
    case "getPortfolioDuplicates":
      return DUPLICATES;
    case "deduplicatePortfolios":
      return args.dry_run ? DEDUP_DRY_RUN : DEDUP_CONFIRM;
    case "removeEmptyPortfolios":
      return args.dry_run
        ? { dry_run: true, candidates: [], candidate_ids: [] }
        : { dry_run: false, deleted: 0, skipped: 0, failed: 0, items: [] };
    case "deletePortfolio":
      return {};
    case "deletePortfoliosBulk":
      return { deleted: 1, skipped: 0, failed: 0, items: [MAINTENANCE_ITEM] };
    case "createPortfolio":
      return { id: "p2" };
    default:
      return undefined;
  }
}

// ── render helpers ──────────────────────────────────────────────────────────

let container: HTMLElement;
let root: ReturnType<typeof createRoot> | null = null;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function renderPage() {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(createElement(PortfoliosPage));
  });
  await flush();
  await flush();
}

async function cleanup() {
  if (root) {
    await act(async () => {
      root!.unmount();
    });
    root = null;
  }
  container?.remove();
  document.body.innerHTML = "";
  globalThis.__pfApiCalls = [];
  globalThis.__pfApiResponder = undefined;
  globalThis.__pfToasts = [];
  globalThis.__pfNavCalls = [];
}

function apiCalls(fn: string) {
  return (globalThis.__pfApiCalls ?? []).filter((call) => call.fn === fn);
}

function findButton(text: string): HTMLButtonElement {
  const el = Array.from(document.body.querySelectorAll("button")).find(
    (b) => (b.textContent ?? "").trim() === text,
  );
  assert.ok(el, `expected a '${text}' button`);
  return el as HTMLButtonElement;
}

function findButtonByLabel(label: string): HTMLButtonElement {
  const el = document.body.querySelector<HTMLButtonElement>(
    `button[aria-label="${label}"]`,
  );
  assert.ok(el, `expected a button labelled '${label}'`);
  return el;
}

async function click(el: Element) {
  await act(async () => {
    (el as HTMLElement).click();
    await Promise.resolve();
  });
  await flush();
}

function bodyText(): string {
  return document.body.textContent ?? "";
}

beforeEach(async () => {
  await cleanup();
  globalThis.__pfApiResponder = defaultResponder;
});

after(cleanup);

// ── tests ───────────────────────────────────────────────────────────────────

test("single portfolio delete closes the confirm dialog on success", async () => {
  await renderPage();
  assert.match(bodyText(), /Alpha/);

  await click(findButtonByLabel("Delete portfolio Alpha"));
  assert.match(bodyText(), /Delete this portfolio\?/);

  await click(findButton("Delete"));
  await flush();

  assert.equal(apiCalls("deletePortfolio").length, 1);
  assert.equal(apiCalls("deletePortfolio")[0].args, "p1");
  assert.doesNotMatch(bodyText(), /Delete this portfolio\?/);
  assert.doesNotMatch(bodyText(), /Deleting\.\.\./);
  assert.ok(
    (globalThis.__pfToasts ?? []).some((t) => t.message === "Portfolio deleted."),
  );
});

test("single portfolio delete closes the confirm dialog on failure", async () => {
  globalThis.__pfApiResponder = (call) => {
    if (call.fn === "deletePortfolio") {
      return Promise.reject(new Error("server says no"));
    }
    return defaultResponder(call);
  };
  await renderPage();

  await click(findButtonByLabel("Delete portfolio Alpha"));
  assert.match(bodyText(), /Delete this portfolio\?/);

  await click(findButton("Delete"));
  await flush();

  assert.doesNotMatch(bodyText(), /Delete this portfolio\?/);
  assert.doesNotMatch(bodyText(), /Deleting\.\.\./);
  assert.ok(
    (globalThis.__pfToasts ?? []).some(
      (t) => t.tone === "error" && /server says no/.test(t.message),
    ),
  );
});

test("bulk portfolio delete closes the confirm dialog", async () => {
  await renderPage();

  const checkbox = document.body.querySelector<HTMLInputElement>(
    'input[aria-label="Select portfolio Alpha"]',
  );
  assert.ok(checkbox, "expected the portfolio selection checkbox");
  await click(checkbox);

  await click(findButton("Delete Selected (1)"));
  assert.match(bodyText(), /Delete 1 selected portfolios\?/);

  await click(findButton("Delete"));
  await flush();

  assert.equal(apiCalls("deletePortfoliosBulk").length, 1);
  assert.doesNotMatch(bodyText(), /Delete 1 selected portfolios\?/);
  assert.doesNotMatch(bodyText(), /Deleting\.\.\./);
});

test("deduplicate flow closes the summary modal while the confirm modal is open", async () => {
  await renderPage();

  await click(findButton("Remove Duplicates"));
  await flush();
  assert.match(bodyText(), /Remove Portfolio Duplicates/);
  assert.match(bodyText(), /duplicate group\(s\) across/);

  await click(findButton("Confirm Remove Duplicates"));
  await flush();
  await flush();

  // The confirm modal lists the dry-run candidates; the summary modal must be
  // gone - two stacked modals with the same z-index was the regression.
  assert.match(bodyText(), /Confirm Remove Duplicate Portfolios/);
  assert.match(bodyText(), /will be deleted \(newest kept\)/);
  assert.doesNotMatch(bodyText(), /duplicate group\(s\) across/);

  // Cancelling returns to the summary modal.
  await click(findButton("Cancel"));
  await flush();
  assert.match(bodyText(), /Remove Portfolio Duplicates/);
  assert.doesNotMatch(bodyText(), /Confirm Remove Duplicate Portfolios/);

  // Confirming sends exactly the dry-run candidate ids.
  await click(findButton("Confirm Remove Duplicates"));
  await flush();
  await flush();
  await click(findButton("Confirm Delete"));
  await flush();

  const confirms = apiCalls("deduplicatePortfolios").filter(
    (call) => (call.args as { dry_run?: boolean })?.dry_run === false,
  );
  assert.equal(confirms.length, 1);
  assert.deepEqual((confirms[0].args as { ids?: string[] }).ids, ["p1"]);
  assert.doesNotMatch(bodyText(), /Confirm Remove Duplicate Portfolios/);
});
