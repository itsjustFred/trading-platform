import assert from "node:assert/strict";
import path from "node:path";
import test, { after, beforeEach } from "node:test";

import { act, createElement, type ComponentType } from "react";

import type { LiveAccount } from "../src/api/types";
import { bundleComponent, frontendRoot } from "./componentBundle.ts";
import { installJsdom } from "./killSwitchTestEnv.ts";

// Behavioural tests for the shared SignalReplayModal: the real component is
// bundled with esbuild, the API client and toast context are swapped for
// recording shims, and the form is rendered into jsdom and submitted. This
// pins the contract LiveHub and LiveDetail rely on: processors load on open
// (with a warning toast on failure), validation toasts fire before any API
// call, a successful submit echoes the form payload and reports the task id,
// and an API failure surfaces through describeError.

declare global {
  var __srpApiCalls: Array<Record<string, unknown>>;
  var __srpProcessorsResponder:
    | (() => Promise<unknown>)
    | undefined;
  var __srpRunResponder:
    | ((payload: Record<string, unknown>) => Promise<unknown>)
    | undefined;
  var __srpToasts: Array<{ message: string; tone?: string }>;
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

// showToast must be a stable reference: SignalReplayModal lists it in a
// useEffect dependency array, and a fresh closure per render would loop.
const TOAST_SHIM = `
const showToast = (message, tone) => {
  (globalThis.__srpToasts ??= []).push({ message, tone });
};
export function useToast() {
  return { showToast };
}
`;

const API_SHIM = `
export async function getSignalProcessors() {
  const responder = globalThis.__srpProcessorsResponder;
  if (responder) return responder();
  return [
    { id: "proc-1", label: "Momentum Hunter" },
    { id: "proc-2", label: "Mean Revert" },
  ];
}
export async function runBacktestSignals(payload) {
  (globalThis.__srpApiCalls ??= []).push({ fn: "run", payload });
  const responder = globalThis.__srpRunResponder;
  if (responder) return responder(payload);
  return { task_id: "task-1" };
}
`;

const { SignalReplayModal } = (await bundleComponent(
  "signal-replay-modal-test",
  {
    entryPoint: path.join(
      frontendRoot,
      "src",
      "components",
      "SignalReplayModal.tsx",
    ),
  },
  [
    { match: /toastContext$/, contents: TOAST_SHIM },
    { match: /api\/client$/, contents: API_SHIM },
  ],
)) as {
  SignalReplayModal: ComponentType<Record<string, unknown>>;
};

const window = installJsdom();

const { createRoot } = await import("react-dom/client");

const ACCOUNTS: LiveAccount[] = [
  {
    id: "acc-1",
    name: "Paper 1",
    broker: "alpaca",
    balance: 10000,
    is_demo: true,
  },
];

let container: HTMLElement;
let root: ReturnType<typeof createRoot> | null = null;
let closeCalls = 0;
let startedCalls: string[] = [];

async function renderModal(props: Record<string, unknown> = {}) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(
      createElement(SignalReplayModal, {
        open: true,
        onClose: () => {
          closeCalls += 1;
        },
        accounts: ACCOUNTS,
        onStarted: (taskId: string) => {
          startedCalls.push(taskId);
        },
        ...props,
      }),
    );
    // Let the open-effect processor fetch settle.
    await Promise.resolve();
    await Promise.resolve();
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
  closeCalls = 0;
  startedCalls = [];
  globalThis.__srpApiCalls = [];
  globalThis.__srpProcessorsResponder = undefined;
  globalThis.__srpRunResponder = undefined;
  globalThis.__srpToasts = [];
}

function toasts(): Array<{ message: string; tone?: string }> {
  return globalThis.__srpToasts ?? [];
}

function submitButton(): HTMLButtonElement {
  const el = Array.from(container.querySelectorAll("button")).find(
    (b) => (b.textContent ?? "").trim() === "Start Replay",
  );
  assert.ok(el, "expected a 'Start Replay' button");
  return el as HTMLButtonElement;
}

async function click(el: Element) {
  await act(async () => {
    (el as HTMLElement).click();
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function chooseAccount(accountId: string) {
  const select = container.querySelector<HTMLSelectElement>(
    'select[required]',
  );
  assert.ok(select, "expected the account select");
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLSelectElement.prototype,
    "value",
  )!.set!;
  await act(async () => {
    setter.call(select, accountId);
    select.dispatchEvent(new window.Event("change", { bubbles: true }));
    select.dispatchEvent(new window.Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}

async function typeInto(label: string, value: string) {
  const input = Array.from(container.querySelectorAll<HTMLInputElement>("input")).find(
    (el) => el.getAttribute("aria-label") === label,
  );
  assert.ok(input, `expected an input labelled '${label}'`);
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    "value",
  )!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}

async function chooseFeesMode(mode: string) {
  const select = container.querySelector<HTMLSelectElement>('select[aria-label="Trading costs"]');
  assert.ok(select, "expected the trading-costs select");
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLSelectElement.prototype,
    "value",
  )!.set!;
  await act(async () => {
    setter.call(select, mode);
    select.dispatchEvent(new window.Event("change", { bubbles: true }));
    await Promise.resolve();
  });
}

beforeEach(cleanup);
after(cleanup);

test("a closed modal renders nothing", async () => {
  await renderModal({ open: false });
  assert.equal(container.querySelectorAll("button").length, 0);
});

test("opening loads the signal processors into the dropdown", async () => {
  await renderModal();
  const options = Array.from(
    container.querySelectorAll<HTMLOptionElement>("option"),
  ).map((o) => o.textContent);
  assert.ok(options.includes("Momentum Hunter"));
  assert.ok(options.includes("Mean Revert"));
});

test("a processor-load failure warns but keeps the modal usable", async () => {
  globalThis.__srpProcessorsResponder = async () => {
    throw new Error("boom");
  };
  await renderModal();
  assert.ok(
    toasts().some(
      (t) => t.message === "Could not load signal processors." && t.tone === "warning",
    ),
  );
});

test("submitting without an account warns and never calls the API", async () => {
  await renderModal();
  await click(submitButton());
  assert.ok(
    toasts().some(
      (t) =>
        t.message === "Please select an account for replay." &&
        t.tone === "warning",
    ),
  );
  assert.equal((globalThis.__srpApiCalls ?? []).length, 0);
  assert.equal(closeCalls, 0);
});

test("submitting without a fee declaration warns and never calls the API", async () => {
  // The backend refuses a replay without declared costs (400, #84 fail-closed).
  await renderModal();
  await chooseAccount("acc-1");
  await click(submitButton());
  assert.ok(
    toasts().some((t) => t.tone === "warning" && /trading costs/i.test(t.message)),
  );
  assert.equal((globalThis.__srpApiCalls ?? []).length, 0);
});

test("a declared fee rate is sent as a fraction of notional", async () => {
  await renderModal();
  await chooseAccount("acc-1");
  await chooseFeesMode("custom");
  await typeInto("Fee rate (%)", "0.01");
  await click(submitButton());
  const calls = globalThis.__srpApiCalls ?? [];
  assert.equal(calls.length, 1);
  const payload = calls[0].payload as Record<string, unknown>;
  assert.equal(payload.fee_rate, 0.0001);
  assert.equal("fees_zero" in payload, false);
});

test("a conscious zero-cost replay sends fees_zero", async () => {
  await renderModal();
  await chooseAccount("acc-1");
  await chooseFeesMode("zero");
  await click(submitButton());
  const payload = (globalThis.__srpApiCalls ?? [])[0]?.payload as Record<string, unknown>;
  assert.equal(payload.fees_zero, true);
  assert.equal("fee_rate" in payload, false);
});

test("a valid submit posts the form and reports the task id", async () => {
  await renderModal();
  await chooseAccount("acc-1");
  await chooseFeesMode("zero");
  await click(submitButton());
  const calls = globalThis.__srpApiCalls ?? [];
  assert.equal(calls.length, 1);
  const payload = calls[0].payload as Record<string, unknown>;
  assert.equal(payload.signal_source, "discord");
  assert.equal(payload.account_id, "acc-1");
  assert.equal(payload.timeframe, "1h");
  assert.equal(payload.auto_download, true);
  assert.ok(toasts().some((t) => t.tone === "success"));
  assert.equal(closeCalls, 1);
  assert.deepEqual(startedCalls, ["task-1"]);
});

test("an API failure surfaces the error and keeps the modal open", async () => {
  globalThis.__srpRunResponder = async () => {
    throw new Error("replay exploded");
  };
  await renderModal();
  await chooseAccount("acc-1");
  await chooseFeesMode("zero");
  await click(submitButton());
  assert.ok(
    toasts().some(
      (t) => t.tone === "error" && /replay exploded/.test(t.message),
    ),
  );
  assert.equal(closeCalls, 0);
  assert.equal(startedCalls.length, 0);
});
