import assert from "node:assert/strict";
import test from "node:test";

import { countNoun } from "../src/lib/countNoun.ts";

test("a count of one uses the singular noun", () => {
  assert.equal(countNoun(1, "active strategy", "active strategies"), "1 active strategy");
});

test("zero and counts above one use the plural noun", () => {
  // The defect: "strategy" + "s" rendered "2 active strategys".
  assert.equal(countNoun(0, "active strategy", "active strategies"), "0 active strategies");
  assert.equal(countNoun(2, "active strategy", "active strategies"), "2 active strategies");
});

test("the plural defaults to adding an s", () => {
  assert.equal(countNoun(3, "account"), "3 accounts");
  assert.equal(countNoun(1, "account"), "1 account");
});
