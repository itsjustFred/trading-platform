import assert from "node:assert/strict";
import { mkdirSync } from "node:fs";
import path from "node:path";
import test, { after, beforeEach } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import { build, type Plugin } from "esbuild";
import { act, createElement, type ComponentType } from "react";

import { installJsdom } from "./killSwitchTestEnv.ts";

// Behavioural tests for useDryRunConfirm: a probe component bundled with
// esbuild calls the real hook and exposes start/confirm/cancel buttons, so
// the two-phase contract (dry run lists candidates, confirm deletes exactly
// those ids, cancel returns to the caller) is exercised through real React
// state transitions rather than source text.

declare global {
  var __drToasts: Array<{ message: string; tone?: string }>;
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const here = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(here, "..");

const TOAST_SHIM = `
const showToast = (message, tone) => {
  (globalThis.__drToasts ??= []).push({ message, tone });
};
export function useToast() {
  return { showToast };
}
`;

const shimPlugin: Plugin = {
  name: "dry-run-confirm-test-shims",
  setup(build) {
    build.onResolve({ filter: /toastContext$/ }, () => ({
      path: "toast-shim",
      namespace: "dr-shim",
    }));
    build.onLoad({ filter: /.*/, namespace: "dr-shim" }, () => ({
      contents: TOAST_SHIM,
      loader: "js",
    }));
  },
};

const PROBE = `
import { createElement } from "react";
import { useDryRunConfirm } from "./src/hooks/useDryRunConfirm";

let latest = null;
export function getFlow() {
  return latest;
}

export function Probe({ options }) {
  const flow = useDryRunConfirm(options);
  latest = flow;
  return createElement("div", null,
    createElement("button", { type: "button", onClick: () => void flow.start(), "data-probe": "start" }, "start"),
    createElement("button", { type: "button", onClick: () => void flow.confirm(), "data-probe": "confirm" }, "confirm"),
    createElement("button", { type: "button", onClick: () => flow.cancel(), "data-probe": "cancel" }, "cancel"),
    createElement("span", { "data-probe": "state" }, JSON.stringify({
      open: flow.confirmOpen,
      count: flow.candidateCount,
      running: flow.running,
    })),
  );
}
`;

const outDir = path.join(frontendRoot, "node_modules", ".cache", "dry-run-confirm-test");
mkdirSync(outDir, { recursive: true });
const outfile = path.join(outDir, "probe.mjs");
await build({
  stdin: {
    contents: PROBE,
    resolveDir: frontendRoot,
    loader: "tsx",
    sourcefile: "dryRunProbe.tsx",
  },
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

const { Probe } = (await import(pathToFileURL(outfile).href)) as {
  Probe: ComponentType<{ options: Record<string, unknown> }>;
};

installJsdom();

const { createRoot } = await import("react-dom/client");

interface DryRun {
  candidate_ids: string[];
  items?: unknown[];
}

interface ConfirmResult {
  deleted: number;
  items: unknown[];
}

let container: HTMLElement;
let root: ReturnType<typeof createRoot> | null = null;
let dryRunCalls = 0;
let confirmCalls: string[][] = [];
let onCandidatesCalls = 0;
let onEmptyCalls = 0;
let onCancelCalls = 0;
let onSuccessCalls = 0;
let dryRunImpl: () => Promise<DryRun>;
let confirmImpl: (ids: string[]) => Promise<ConfirmResult>;

function makeOptions(overrides: Record<string, unknown> = {}) {
  return {
    runDryRun: async () => {
      dryRunCalls += 1;
      return dryRunImpl();
    },
    runConfirm: async (ids: string[]) => {
      confirmCalls.push(ids);
      return confirmImpl(ids);
    },
    emptyMessage: "Nothing to remove.",
    dryRunErrorFallback: "Dry run failed",
    confirmErrorFallback: "Confirm failed",
    formatResult: () => ({ message: "Deleted 1 item.", tone: "success" as const }),
    describeRows: (dryRun: DryRun) =>
      dryRun.candidate_ids.map((id) => ({ key: id, primary: id })),
    onEmpty: () => {
      onEmptyCalls += 1;
    },
    onCandidates: () => {
      onCandidatesCalls += 1;
    },
    onSuccess: () => {
      onSuccessCalls += 1;
    },
    onCancel: () => {
      onCancelCalls += 1;
    },
    ...overrides,
  };
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function renderProbe(options: Record<string, unknown>) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(createElement(Probe, { options: makeOptions(options) }));
  });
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
  globalThis.__drToasts = [];
  dryRunCalls = 0;
  confirmCalls = [];
  onCandidatesCalls = 0;
  onEmptyCalls = 0;
  onCancelCalls = 0;
  onSuccessCalls = 0;
}

function probeButton(name: string): HTMLButtonElement {
  const el = container.querySelector<HTMLButtonElement>(`[data-probe="${name}"]`);
  assert.ok(el, `expected probe button '${name}'`);
  return el;
}

function probeState(): { open: boolean; count: number; running: boolean } {
  const el = container.querySelector<HTMLElement>('[data-probe="state"]');
  assert.ok(el, "expected probe state element");
  return JSON.parse(el.textContent ?? "{}") as {
    open: boolean;
    count: number;
    running: boolean;
  };
}

async function clickProbe(name: string) {
  await act(async () => {
    probeButton(name).click();
    await Promise.resolve();
  });
  await flush();
}

beforeEach(async () => {
  await cleanup();
  dryRunImpl = async () => ({ candidate_ids: ["a", "b"] });
  confirmImpl = async () => ({ deleted: 2, items: [] });
});

after(cleanup);

test("start with candidates opens the confirm modal and notifies onCandidates", async () => {
  await renderProbe();
  await clickProbe("start");
  const state = probeState();
  assert.equal(state.open, true);
  assert.equal(state.count, 2);
  assert.equal(onCandidatesCalls, 1);
  assert.equal(onEmptyCalls, 0);
});

test("confirm sends exactly the dry-run candidate ids, then closes and reports success", async () => {
  await renderProbe();
  await clickProbe("start");
  await clickProbe("confirm");
  assert.deepEqual(confirmCalls, [["a", "b"]]);
  assert.equal(probeState().open, false);
  assert.equal(onSuccessCalls, 1);
  assert.ok(
    (globalThis.__drToasts ?? []).some((t) => t.message === "Deleted 1 item."),
  );
});

test("an empty dry run toasts and calls onEmpty instead of opening", async () => {
  dryRunImpl = async () => ({ candidate_ids: [] });
  await renderProbe();
  await clickProbe("start");
  assert.equal(probeState().open, false);
  assert.equal(onEmptyCalls, 1);
  assert.equal(onCandidatesCalls, 0);
  assert.ok(
    (globalThis.__drToasts ?? []).some(
      (t) => t.tone === "info" && t.message === "Nothing to remove.",
    ),
  );
});

test("a failed dry run toasts the error and opens nothing", async () => {
  dryRunImpl = async () => {
    throw new Error("dry run exploded");
  };
  await renderProbe();
  await clickProbe("start");
  assert.equal(probeState().open, false);
  assert.ok(
    (globalThis.__drToasts ?? []).some(
      (t) => t.tone === "error" && /dry run exploded/.test(t.message),
    ),
  );
});

test("a failed confirm keeps the modal open and toasts the error", async () => {
  confirmImpl = async () => {
    throw new Error("confirm exploded");
  };
  await renderProbe();
  await clickProbe("start");
  await clickProbe("confirm");
  assert.equal(probeState().open, true);
  assert.equal(onSuccessCalls, 0);
  assert.ok(
    (globalThis.__drToasts ?? []).some(
      (t) => t.tone === "error" && /confirm exploded/.test(t.message),
    ),
  );
});

test("cancel closes the modal and calls onCancel", async () => {
  await renderProbe();
  await clickProbe("start");
  await clickProbe("cancel");
  assert.equal(probeState().open, false);
  assert.equal(onCancelCalls, 1);
});

test("a second start while running is ignored", async () => {
  let releaseDryRun: ((value: DryRun) => void) | undefined;
  dryRunImpl = () =>
    new Promise<DryRun>((resolve) => {
      releaseDryRun = resolve;
    });
  await renderProbe();
  // Two clicks in separate tasks: the second must see running=true and bail.
  await act(async () => {
    probeButton("start").click();
    await Promise.resolve();
  });
  await act(async () => {
    probeButton("start").click();
    await Promise.resolve();
  });
  assert.equal(dryRunCalls, 1);
  await act(async () => {
    releaseDryRun?.({ candidate_ids: ["a"] });
    await Promise.resolve();
  });
  await flush();
});

test("a throwing onSuccess does not turn a successful delete into an error", async () => {
  await renderProbe({
    onSuccess: () => {
      throw new Error("refresh exploded");
    },
  });
  await clickProbe("start");
  await clickProbe("confirm");
  assert.equal(probeState().open, false);
  assert.ok(
    (globalThis.__drToasts ?? []).some((t) => t.message === "Deleted 1 item."),
  );
  assert.ok(
    !(globalThis.__drToasts ?? []).some(
      (t) => t.tone === "error" && /Confirm failed/.test(t.message),
    ),
  );
});
