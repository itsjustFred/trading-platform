import assert from "node:assert/strict";
import { mkdirSync } from "node:fs";
import path from "node:path";
import test, { after, beforeEach } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import { build } from "esbuild";
import { act, createElement, type ComponentType } from "react";

import { installJsdom } from "./killSwitchTestEnv.ts";

// Behavioural tests for the shared ConfirmDialog: the real component (and the
// Modal it is built on) is bundled with esbuild and rendered into jsdom, so
// the confirm/cancel/Escape contract is exercised the way a click exercises
// it - a source-text assertion cannot tell a wired onConfirm from a dead one.

const here = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(here, "..");

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const outDir = path.join(frontendRoot, "node_modules", ".cache", "confirm-dialog-test");
mkdirSync(outDir, { recursive: true });
const outfile = path.join(outDir, "dialog.mjs");
await build({
  entryPoints: [path.join(frontendRoot, "src", "components", "ConfirmDialog.tsx")],
  bundle: true,
  format: "esm",
  platform: "node",
  jsx: "automatic",
  mainFields: ["module", "main"],
  outfile,
  external: ["react", "react/jsx-runtime"],
  logLevel: "silent",
});

const { ConfirmDialog } = (await import(pathToFileURL(outfile).href)) as {
  ConfirmDialog: ComponentType<Record<string, unknown>>;
};

const window = installJsdom();

const { createRoot } = await import("react-dom/client");

let container: HTMLElement;
let root: ReturnType<typeof createRoot> | null = null;
let confirmCalls = 0;
let closeCalls = 0;

async function renderDialog(props: Record<string, unknown> = {}) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(
      createElement(ConfirmDialog, {
        open: true,
        onClose: () => {
          closeCalls += 1;
        },
        onConfirm: () => {
          confirmCalls += 1;
        },
        title: "Delete this portfolio?",
        message: "This cannot be undone.",
        confirmLabel: "Delete",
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
  confirmCalls = 0;
  closeCalls = 0;
}

function dialogButton(label: string): HTMLButtonElement {
  const el = Array.from(document.body.querySelectorAll("button")).find(
    (b) => (b.textContent ?? "").trim() === label,
  );
  assert.ok(el, `expected a '${label}' button`);
  return el as HTMLButtonElement;
}

async function click(el: Element) {
  await act(async () => {
    (el as HTMLElement).click();
    await Promise.resolve();
  });
}

async function pressEscape() {
  await act(async () => {
    window.dispatchEvent(
      new window.KeyboardEvent("keydown", { key: "Escape" }),
    );
    await Promise.resolve();
  });
}

beforeEach(cleanup);
after(cleanup);

test("a closed dialog renders nothing", async () => {
  await renderDialog({ open: false });
  assert.equal(document.body.querySelectorAll("button").length, 0);
});

test("an open dialog shows its title and message", async () => {
  await renderDialog();
  assert.match(document.body.textContent ?? "", /Delete this portfolio\?/);
  assert.match(document.body.textContent ?? "", /This cannot be undone\./);
});

test("confirm runs onConfirm and does not close", async () => {
  await renderDialog();
  await click(dialogButton("Delete"));
  assert.equal(confirmCalls, 1);
  assert.equal(closeCalls, 0);
});

test("cancel runs onClose and does not confirm", async () => {
  await renderDialog();
  await click(dialogButton("Cancel"));
  assert.equal(closeCalls, 1);
  assert.equal(confirmCalls, 0);
});

test("Escape closes the dialog without confirming", async () => {
  await renderDialog();
  await pressEscape();
  assert.equal(closeCalls, 1);
  assert.equal(confirmCalls, 0);
});

test("a busy dialog disables both buttons and ignores Escape", async () => {
  await renderDialog({ busy: true, busyLabel: "Deleting..." });
  assert.equal(dialogButton("Cancel").disabled, true);
  assert.equal(dialogButton("Deleting...").disabled, true);
  await pressEscape();
  assert.equal(closeCalls, 0);
});
