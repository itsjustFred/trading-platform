import assert from "node:assert/strict";
import path from "node:path";
import test, { after, beforeEach } from "node:test";

import { act, createElement, type ComponentType } from "react";

import type { LiveAccount, LiveKillSwitchState } from "../src/api/types";
import { bundleComponent, frontendRoot } from "./componentBundle.ts";
import { installJsdom, killSwitchState } from "./killSwitchTestEnv.ts";

// Behavioural tests for the kill-switch panel: the real component is bundled
// with esbuild (so the .tsx imports resolve the way Vite resolves them), the
// API client and toast context are swapped for recording shims, and the panel
// is rendered into jsdom and clicked. Source-text assertions cannot catch the
// defects this file pins - which buttons a halted row offers, what an
// unreadable or stale state renders, or whether a confirmation actually sends
// the echoed scope - because none of that is visible in the source alone.

declare global {
  var __ksApiCalls: Array<Record<string, unknown>>;
  var __ksApiState: unknown;
  var __ksApiResponder: ((call: Record<string, unknown>) => unknown) | undefined;
  var __ksToasts: Array<{ message: string; tone?: string }>;
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const TOAST_SHIM = `
export function useToast() {
  return {
    showToast: (message, tone) => {
      (globalThis.__ksToasts ??= []).push({ message, tone });
    },
  };
}
`;

const API_SHIM = `
export async function haltLiveKillSwitch(scope, mode, options) {
  const call = { fn: "halt", scope, mode, options };
  (globalThis.__ksApiCalls ??= []).push(call);
  const responder = globalThis.__ksApiResponder;
  if (responder) {
    return responder(call);
  }
  return { halted: true, scope, mode, state: globalThis.__ksApiState };
}
export async function resumeLiveKillSwitch(scope, confirmedScope) {
  const call = { fn: "resume", scope, confirmedScope };
  (globalThis.__ksApiCalls ??= []).push(call);
  const responder = globalThis.__ksApiResponder;
  if (responder) {
    return responder(call);
  }
  return { halted: false, lifted: true, scope, state: globalThis.__ksApiState };
}
`;

const { LiveKillSwitchPanel } = (await bundleComponent(
  "ks-panel-test",
  {
    entryPoint: path.join(
      frontendRoot,
      "src",
      "components",
      "LiveKillSwitchPanel.tsx",
    ),
  },
  [
    { match: /toastContext$/, contents: TOAST_SHIM },
    { match: /api\/client$/, contents: API_SHIM },
  ],
)) as {
  LiveKillSwitchPanel: ComponentType<Record<string, unknown>>;
};

// ── jsdom globals (shared install; react-dom is imported after it) ───────────

const window = installJsdom();

// react-dom must be imported AFTER the DOM globals exist: it decides at module
// init whether `input` events are supported (canUseDOM), and without them it
// falls back to the IE propertychange path where onChange can never fire -
// which would make typeReason() a silent no-op.
const { createRoot } = await import("react-dom/client");

// ── fixtures and helpers ─────────────────────────────────────────────────────

const ACCOUNT: LiveAccount = {
  id: "acc-1",
  name: "Main",
  broker: "alpaca",
  balance: 100_000,
  is_demo: true,
};

function haltedState(scope: string, mode: string): LiveKillSwitchState {
  return killSwitchState({
    halts: [{ scope, mode }],
    halt_details: [
      {
        scope,
        mode,
        halted_at: "2026-11-23T10:00:00+00:00",
        halted_by: "operator",
        reason: "",
        history_available: true,
      },
    ],
  });
}

let container: HTMLElement;
let root: ReturnType<typeof createRoot> | null = null;

async function renderPanel(props: Record<string, unknown> = {}) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(
      createElement(LiveKillSwitchPanel, {
        state: killSwitchState(),
        accounts: [ACCOUNT],
        onStateChange: () => {},
        ...props,
      }),
    );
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
  globalThis.__ksApiCalls = [];
  globalThis.__ksApiState = killSwitchState();
  globalThis.__ksApiResponder = undefined;
  globalThis.__ksToasts = [];
}

function row(scope: string): HTMLElement {
  const el = container.querySelector<HTMLElement>(`[data-kill-switch-scope="${scope}"]`);
  assert.ok(el, `expected a kill-switch row for scope ${scope}`);
  return el;
}

function buttonLabels(scope: string): string[] {
  return Array.from(row(scope).querySelectorAll("button")).map((b) =>
    (b.textContent ?? "").trim(),
  );
}

function findButton(scope: string, label: string): HTMLButtonElement {
  const el = Array.from(row(scope).querySelectorAll("button")).find(
    (b) => (b.textContent ?? "").trim() === label,
  );
  assert.ok(el, `expected a '${label}' button on scope ${scope}`);
  return el as HTMLButtonElement;
}

async function click(el: Element) {
  await act(async () => {
    (el as HTMLElement).click();
    await Promise.resolve();
  });
}

function dialogButton(label: string): HTMLButtonElement {
  const el = Array.from(container.querySelectorAll("button")).find(
    (b) => (b.textContent ?? "").trim() === label,
  );
  assert.ok(el, `expected a '${label}' dialog button`);
  return el as HTMLButtonElement;
}

async function typeReason(text: string) {
  const input = container.querySelector<HTMLInputElement>('input[type="text"]');
  assert.ok(input, "expected the reason input in the dialog");
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    "value",
  )!.set!;
  await act(async () => {
    setter.call(input, text);
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}

beforeEach(cleanup);
after(cleanup);

// ── escalation (blocker: a halted scope must offer stronger modes) ───────────

test("an entries halt offers orders and flatten escalation next to Resume", async () => {
  await renderPanel({
    state: haltedState("acc-1", "entries"),
    accounts: [ACCOUNT],
  });

  assert.deepEqual(buttonLabels("acc-1").sort(), [
    "Halt + flatten",
    "Halt + orders",
    "Resume",
  ]);
});

test("an orders halt offers only flatten escalation", async () => {
  await renderPanel({
    state: haltedState("acc-1", "orders"),
    accounts: [ACCOUNT],
  });

  assert.deepEqual(buttonLabels("acc-1").sort(), ["Halt + flatten", "Resume"]);
});

test("a flatten halt offers Resume and no further halt", async () => {
  await renderPanel({
    state: haltedState("acc-1", "flatten"),
    accounts: [ACCOUNT],
  });

  assert.deepEqual(buttonLabels("acc-1"), ["Resume"]);
});

test("the global row escalates the same way", async () => {
  await renderPanel({
    state: killSwitchState({
      halts: [{ scope: "global", mode: "entries" }],
      global_halted: true,
      halt_details: [
        {
          scope: "global",
          mode: "entries",
          halted_at: "2026-11-23T10:00:00+00:00",
          halted_by: "operator",
          reason: "",
          history_available: true,
        },
      ],
    }),
    accounts: [ACCOUNT],
  });

  assert.deepEqual(buttonLabels("global").sort(), [
    "Halt + flatten",
    "Halt + orders",
    "Resume",
  ]);
});

// ── unreadable state (should-fix: halt controls stay, Resume hides) ──────────

test("an unreadable state still offers halt buttons and hides Resume", async () => {
  await renderPanel({
    state: killSwitchState({ readable: false, unreadable_reason: "db down" }),
    accounts: [ACCOUNT],
  });

  assert.match(container.textContent ?? "", /STATE UNREADABLE - FAIL CLOSED/);
  for (const scope of ["global", "acc-1"]) {
    assert.deepEqual(buttonLabels(scope).sort(), [
      "Halt + flatten",
      "Halt + orders",
      "Halt entries",
    ]);
  }
  assert.doesNotMatch(container.textContent ?? "", /Trading allowed/);
});

test("an unreadable state with partial halts hides Resume but keeps escalation", async () => {
  // The server reports readable:false WITH the halts it could still see
  // (live_runner/kill_switch.py). A halted row must then offer only the
  // stricter escalation modes - Resume would claim a lift the unreadable
  // state cannot confirm.
  await renderPanel({
    state: killSwitchState({
      readable: false,
      unreadable_reason: "db down",
      halts: [{ scope: "acc-1", mode: "entries" }],
      halt_details: [
        {
          scope: "acc-1",
          mode: "entries",
          halted_at: "2026-11-23T10:00:00+00:00",
          halted_by: "operator",
          reason: "",
          history_available: true,
        },
      ],
    }),
    accounts: [ACCOUNT],
  });

  assert.match(container.textContent ?? "", /STATE UNREADABLE - FAIL CLOSED/);
  assert.deepEqual(buttonLabels("acc-1").sort(), [
    "Halt + flatten",
    "Halt + orders",
  ]);
  assert.equal(
    row("acc-1").textContent?.includes("Resume"),
    false,
    "Resume must not render while the state is unreadable, even on a halted row",
  );
});

// ── stale state (should-fix: a failed refresh is not "Trading allowed") ──────

test("a stale state marks rows last-known and disables Resume", async () => {
  await renderPanel({
    state: haltedState("acc-1", "entries"),
    stale: true,
    staleSince: "2026-11-23T09:59:00+00:00",
    accounts: [ACCOUNT],
  });

  assert.match(container.textContent ?? "", /STATE STALE/);
  const resume = findButton("acc-1", "Resume");
  assert.equal(resume.disabled, true);
  // Halt controls stay usable: halting on stale information is the safe direction.
  assert.equal(findButton("acc-1", "Halt + flatten").disabled, false);
});

test("a stale unhalted row reads last known, not current", async () => {
  await renderPanel({
    state: killSwitchState(),
    stale: true,
    staleSince: "2026-11-23T09:59:00+00:00",
    accounts: [ACCOUNT],
  });

  const status = row("acc-1").textContent ?? "";
  assert.match(status, /last known: Trading allowed/);
  assert.doesNotMatch(status, /(?<!last known: )Trading allowed/);
});

// ── unlisted halted scopes (should-fix: never under-report halts) ────────────

test("a halt on a scope missing from the account list still renders", async () => {
  await renderPanel({
    state: haltedState("ghost-account", "flatten"),
    accounts: [ACCOUNT],
  });

  const ghost = row("ghost-account");
  assert.match(ghost.textContent ?? "", /unknown account ghost-account/);
  assert.match(ghost.textContent ?? "", /HALTED · flatten/);
  assert.deepEqual(buttonLabels("ghost-account"), ["Resume"]);
});

// ── folding many accounts ────────────────────────────────────────────────────

const MANY = ["acc-1", "acc-2", "acc-3"].map((id) => ({ ...ACCOUNT, id }));
const shownScopes = () =>
  [...container.querySelectorAll("[data-kill-switch-scope]")].map((el) => el.getAttribute("data-kill-switch-scope"));
const foldButton = () => container.querySelector<HTMLButtonElement>("button[aria-expanded]")!;

test("accounts without a halt fold behind the global row and open on click", async () => {
  await renderPanel({ accounts: MANY });
  assert.equal(shownScopes().length, 1);
  assert.match(foldButton().textContent ?? "", /Show 3 accounts · trading allowed/);

  await act(async () => foldButton().click());
  assert.deepEqual(shownScopes().slice(1), ["acc-1", "acc-2", "acc-3"]);
  assert.equal(buttonLabels("acc-2").length, 3);
});

test("a halted account is never folded away", async () => {
  await renderPanel({ state: haltedState("acc-2", "entries"), accounts: MANY });
  assert.deepEqual(shownScopes().slice(1), ["acc-2"]);
  assert.match(foldButton().textContent ?? "", /Show 2 accounts/);
});

test("the folded line never claims trading is allowed when that is not known", async () => {
  await renderPanel({ state: killSwitchState({ readable: false }), accounts: MANY });
  assert.match(foldButton().textContent ?? "", /halt state unreadable/);
  assert.doesNotMatch(foldButton().textContent ?? "", /allowed/);

  await renderPanel({ state: killSwitchState({ global_halted: true }), accounts: MANY });
  assert.match(foldButton().textContent ?? "", /covered by the global halt/);

  await renderPanel({ stale: true, accounts: MANY });
  assert.match(foldButton().textContent ?? "", /last known: trading allowed/);
});

// ── interactions with the (mocked) API ───────────────────────────────────────

test("every halt mode opens a confirm dialog and sends nothing until confirmed", async () => {
  const expected: Array<[string, RegExp]> = [
    ["Halt entries", /Halt new entries\?/],
    ["Halt + orders", /Halt entries and cancel orders\?/],
    ["Halt + flatten", /Flatten and halt\?/],
  ];
  for (const [label, title] of expected) {
    await renderPanel({ accounts: [ACCOUNT] });
    await click(findButton("acc-1", label));
    assert.match(container.textContent ?? "", title, `${label} must open its dialog`);
    assert.equal(globalThis.__ksApiCalls.length, 0, `${label} must not write before confirming`);
    await click(dialogButton("Cancel"));
    assert.equal(globalThis.__ksApiCalls.length, 0, `cancelling ${label} must not write`);
    await cleanup();
  }
});

test("flatten's dialog says it closes every open position", async () => {
  await renderPanel({ accounts: [ACCOUNT] });
  await click(findButton("acc-1", "Halt + flatten"));
  assert.match(container.textContent ?? "", /closes every open position/);
});

test("confirming an entries halt echoes the scope", async () => {
  await renderPanel({ accounts: [ACCOUNT] });

  await click(findButton("acc-1", "Halt entries"));
  await click(dialogButton("Confirm halt"));

  assert.equal(globalThis.__ksApiCalls.length, 1);
  const call = globalThis.__ksApiCalls[0];
  assert.equal(call.fn, "halt");
  assert.equal(call.scope, "acc-1");
  assert.equal(call.mode, "entries");
  assert.equal((call.options as Record<string, unknown>).confirmedScope, "acc-1");
});

test("flatten goes through the dialog and echoes the scope", async () => {
  await renderPanel({ accounts: [ACCOUNT] });

  await click(findButton("acc-1", "Halt + flatten"));
  assert.match(container.textContent ?? "", /Flatten and halt\?/);
  assert.match(
    container.textContent ?? "",
    /acc-1/,
    "the dialog must name the raw scope id next to the label",
  );

  await click(dialogButton("Flatten and halt"));

  assert.equal(globalThis.__ksApiCalls.length, 1);
  const call = globalThis.__ksApiCalls[0];
  assert.equal(call.mode, "flatten");
  assert.equal(
    (call.options as Record<string, unknown>).confirmedScope,
    "acc-1",
    "the confirmed halt must echo the scope the server demands",
  );
});

test("a cancelled dialog does not leak its reason into a later halt", async () => {
  await renderPanel({ accounts: [ACCOUNT] });

  await click(findButton("acc-1", "Halt + orders"));
  await typeReason("typed then cancelled");
  await click(dialogButton("Cancel"));

  await click(findButton("acc-1", "Halt entries"));
  await click(dialogButton("Confirm halt"));

  const call = globalThis.__ksApiCalls[0];
  assert.equal(call.mode, "entries");
  assert.equal(
    ((call.options as Record<string, unknown>).reason as string).trim(),
    "",
    "a stale reason must not ride along on the next halt",
  );
});

test("the reason typed in an entries dialog is sent with the halt", async () => {
  await renderPanel({ accounts: [ACCOUNT] });

  await click(findButton("acc-1", "Halt entries"));
  await typeReason("incident 42");
  await click(dialogButton("Confirm halt"));

  const call = globalThis.__ksApiCalls[0];
  assert.equal((call.options as Record<string, unknown>).reason, "incident 42");
});

test("escalating an entries halt confirms orders with the scope echoed", async () => {
  await renderPanel({
    state: haltedState("acc-1", "entries"),
    accounts: [ACCOUNT],
  });

  await click(findButton("acc-1", "Halt + orders"));
  await click(dialogButton("Confirm halt"));

  const call = globalThis.__ksApiCalls[0];
  assert.equal(call.fn, "halt");
  assert.equal(call.mode, "orders");
  assert.equal((call.options as Record<string, unknown>).confirmedScope, "acc-1");
});

test("resume confirms through the dialog and echoes the scope", async () => {
  await renderPanel({
    state: haltedState("acc-1", "entries"),
    accounts: [ACCOUNT],
  });

  await click(findButton("acc-1", "Resume"));
  assert.match(container.textContent ?? "", /Resume trading\?/);
  await click(dialogButton("Resume trading"));

  assert.equal(globalThis.__ksApiCalls.length, 1);
  const call = globalThis.__ksApiCalls[0];
  assert.equal(call.fn, "resume");
  assert.equal(call.scope, "acc-1");
  assert.equal(call.confirmedScope, "acc-1");
});


// ── failure surfacing ────────────────────────────────────────────────────────

test("a failed halt surfaces the server's error message", async () => {
  await renderPanel({ accounts: [ACCOUNT] });
  globalThis.__ksApiResponder = () => {
    throw new Error("daemon refused the halt");
  };

  await click(findButton("acc-1", "Halt entries"));
  await click(dialogButton("Confirm halt"));

  const errorToast = (globalThis.__ksToasts ?? []).find(
    (toast) => toast.tone === "error",
  );
  assert.ok(errorToast, "expected an error toast for the failed halt");
  assert.match(errorToast.message, /daemon refused the halt/);
});

test("a failed halt with an empty Error still shows the fallback", async () => {
  await renderPanel({ accounts: [ACCOUNT] });
  globalThis.__ksApiResponder = () => {
    // new Error("") is a real Error with an empty message: describeError must
    // not surface the blank string and fall through to the generic text.
    throw new Error("");
  };

  await click(findButton("acc-1", "Halt entries"));
  await click(dialogButton("Confirm halt"));

  const errorToast = (globalThis.__ksToasts ?? []).find(
    (toast) => toast.tone === "error",
  );
  assert.ok(errorToast, "expected an error toast for the failed halt");
  assert.equal(errorToast.message, "Failed to write the kill switch halt");
});
