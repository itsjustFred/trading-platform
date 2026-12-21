import assert from "node:assert/strict";
import test from "node:test";

import { chartLocale } from "../src/ui/charts/chartTheme.ts";

function withLanguage(language: string | undefined, run: () => void) {
  const original = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", { value: { language }, configurable: true });
  try {
    run();
  } finally {
    if (original) Object.defineProperty(globalThis, "navigator", original);
    else Reflect.deleteProperty(globalThis, "navigator");
  }
}

test("a POSIX-style locale tag Intl rejects falls back to en-US", () => {
  withLanguage("en-US@posix", () => assert.equal(chartLocale(), "en-US"));
});

test("a missing or empty browser language falls back to en-US", () => {
  withLanguage(undefined, () => assert.equal(chartLocale(), "en-US"));
  withLanguage("", () => assert.equal(chartLocale(), "en-US"));
});

test("a valid browser locale is kept", () => {
  withLanguage("de-DE", () => assert.equal(chartLocale(), "de-DE"));
});
