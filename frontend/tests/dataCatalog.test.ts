import assert from "node:assert/strict";
import test from "node:test";

import {
  categoryDefaultAssetClass,
  categoryDefaultSource,
  deriveValidation,
  formatSizeMB,
  humanizeSource,
  maxDate,
  mergeWarningMessages,
  minDate,
} from "../src/lib/dataCatalog.ts";

test("formatSizeMB shows zero for unknown sizes and switches to GB at 1024 MB", () => {
  assert.equal(formatSizeMB(Number.NaN), "0.00 MB");
  assert.equal(formatSizeMB(-3), "0.00 MB");
  assert.equal(formatSizeMB(12.5), "12.50 MB");
  assert.equal(formatSizeMB(2048), "2.00 GB");
});

test("humanizeSource uses known labels and title-cases unknown names", () => {
  assert.equal(humanizeSource("yfinance"), "Yahoo Finance");
  assert.equal(humanizeSource("HuggingFace"), "HuggingFace");
  assert.equal(humanizeSource("my_feed"), "My Feed");
  assert.equal(humanizeSource("  "), "Unknown Source");
});

test("every provider id has one display name, including the MT5 audit variants", () => {
  // The defect: "mt5audit_full" fell through to title-casing ("Mt5audit Full").
  const expected: Array<[string, string]> = [
    ["dukascopy", "Dukascopy"],
    ["yfinance", "Yahoo Finance"],
    ["dolthub", "DoltHub"],
    ["huggingface", "HuggingFace"],
    ["alpaca", "Alpaca"],
    ["mt5audit", "MT5 audit"],
    ["mt5audit_full", "MT5 audit (full)"],
  ];
  for (const [id, label] of expected) {
    assert.equal(humanizeSource(id), label);
    assert.equal(humanizeSource(id.toUpperCase()), label);
  }
});

test("category defaults pick the provider and asset class for a category", () => {
  assert.equal(categoryDefaultSource("Dolthub Repos"), "dolthub");
  assert.equal(categoryDefaultSource("Equities"), "yfinance");
  assert.equal(categoryDefaultSource("Forex"), "dukascopy");
  assert.equal(categoryDefaultAssetClass("Precious Metals"), "metals");
  assert.equal(categoryDefaultAssetClass("Crypto"), "crypto");
  assert.equal(categoryDefaultAssetClass("Misc"), "");
});

test("deriveValidation flags missing bounds, errors and non-ok statuses", () => {
  assert.equal(
    deriveValidation({ start: "2020-01-01", end: "2020-02-01", error: null, validation: undefined, repo: false }),
    "OK",
  );
  assert.equal(
    deriveValidation({ start: null, end: "2020-02-01", error: null, validation: undefined, repo: false }),
    "Warning",
  );
  assert.equal(
    deriveValidation({ start: "2020-01-01", end: "2020-02-01", error: "gap", validation: undefined, repo: false }),
    "Warning",
  );
  assert.equal(
    deriveValidation({ start: "2020-01-01", end: "2020-02-01", error: null, validation: { status: "stale" }, repo: false }),
    "Warning",
  );
  assert.equal(
    deriveValidation({ start: null, end: null, error: null, validation: undefined, repo: true }),
    "OK",
  );
});

test("minDate and maxDate ignore missing bounds and return null when none exist", () => {
  assert.equal(minDate(["2021-03-01", null, "2020-07-01", undefined]), "2020-07-01");
  assert.equal(maxDate(["2021-03-01", null, "2020-07-01"]), "2021-03-01");
  assert.equal(minDate([null, undefined]), null);
  assert.equal(maxDate([]), null);
});

test("mergeWarningMessages de-duplicates and drops blanks", () => {
  assert.equal(mergeWarningMessages(["gap", " gap ", "", null, "stale"]), "gap | stale");
  assert.equal(mergeWarningMessages([undefined, "  "]), null);
});
