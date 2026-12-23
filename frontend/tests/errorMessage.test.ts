import assert from "node:assert/strict";
import test from "node:test";

import { describeError, describeRequestError } from "../src/lib/errorMessage.ts";

test("a real message is preferred over the fallback", () => {
  assert.equal(
    describeError(new Error("HTTP 500 from the broker"), "Could not load"),
    "HTTP 500 from the broker",
  );
});

test("an empty Error message falls back instead of rendering nothing", () => {
  // The defect: `new Error("")` is an Error, so the naive ternary returned "".
  // Callers branch on truthiness, so the error never rendered and the UI showed
  // its loading state forever.
  assert.equal(describeError(new Error(""), "Could not load"), "Could not load");
});

test("a whitespace-only message is treated as empty", () => {
  // Truthy, so `&& error.message` guards let this through, but it renders as
  // nothing. The reason the rule is trim-based rather than truthiness-based.
  assert.equal(describeError(new Error("   "), "Could not load"), "Could not load");
});

test("a non-Error value falls back", () => {
  assert.equal(describeError("boom", "Could not load"), "Could not load");
  assert.equal(describeError(null, "Could not load"), "Could not load");
  assert.equal(describeError(undefined, "Could not load"), "Could not load");
  assert.equal(describeError({ message: "hi" }, "Could not load"), "Could not load");
});

test("a real message is never lost, even when padded", () => {
  // Padding is the operator's; only an all-whitespace message is discarded.
  assert.equal(describeError(new Error("  429  "), "Could not load"), "  429  ");
});

test("describeRequestError surfaces FastAPI validation detail from an API error", () => {
  // ApiError.message is only the HTTP status text for a 422 detail list; the
  // backend's reason (a cost conflict, a parameter error) lives in `detail`.
  class FakeApiError extends Error {
    detail: unknown;
    constructor(message: string, detail: unknown) {
      super(message);
      this.detail = detail;
    }
  }
  const validation = {
    detail: [
      {
        loc: ["body", "fees"],
        msg: "fees conflicts with strategy parameters (fee_rate)",
      },
    ],
  };
  assert.equal(
    describeRequestError(new FakeApiError("Unprocessable Entity", validation.detail), "Failed"),
    "fees: fees conflicts with strategy parameters (fee_rate)",
  );
  assert.equal(
    describeRequestError(
      new FakeApiError("Unprocessable Entity", "OHLCV coverage has internal gaps"),
      "Failed",
    ),
    "OHLCV coverage has internal gaps",
  );
  assert.equal(
    describeRequestError(new FakeApiError("Unprocessable Entity", []), "Failed to start backtest"),
    "Unprocessable Entity",
  );
  assert.equal(describeRequestError(new Error("boom"), "Failed"), "boom");
  assert.equal(describeRequestError("nope", "Failed"), "Failed");
});
