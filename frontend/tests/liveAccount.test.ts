import assert from "node:assert/strict";
import test from "node:test";

import type { LiveAccount } from "../src/api/types.ts";
import {
  accountReportsOpenPositions,
  unpricedPnlReason,
  isAccountNotFoundError,
  liveAccountLabel,
  liveAccountOptionLabel,
} from "../src/lib/liveAccount.ts";

// The label helpers are shared by LiveHub and LiveKillSwitchPanel; the
// kill-switch scope list and the deployment cards must never disagree about
// what an account is called.

const NAMED: LiveAccount = {
  id: "acc-1",
  name: "Main",
  broker: "alpaca",
  balance: 100_000,
  is_demo: true,
};

const UNNAMED_DEMO: LiveAccount = {
  id: "acc-2",
  name: "  ",
  broker: "mt5",
  balance: 0,
  is_demo: true,
};

const UNNAMED_LIVE: LiveAccount = {
  id: "acc-3",
  name: "",
  broker: "ctrader",
  balance: 0,
  is_demo: false,
};

test("a configured name wins over the broker descriptor", () => {
  assert.equal(liveAccountLabel(NAMED), "Main");
});

test("a blank name falls back to broker plus environment", () => {
  assert.equal(liveAccountLabel(UNNAMED_DEMO), "mt5 Demo");
  assert.equal(liveAccountLabel(UNNAMED_LIVE), "ctrader Live");
});

test("the option label adds broker and environment for selects", () => {
  assert.equal(liveAccountOptionLabel(NAMED), "Main · alpaca · Demo");
  assert.equal(liveAccountOptionLabel(UNNAMED_LIVE), "ctrader Live · ctrader · Live");
});

test("isAccountNotFoundError is true only for a 404 status", () => {
  assert.equal(isAccountNotFoundError(Object.assign(new Error("x"), { status: 404 })), true);
  assert.equal(isAccountNotFoundError(Object.assign(new Error("x"), { status: 500 })), false);
  assert.equal(isAccountNotFoundError(new Error("x")), false);
  assert.equal(isAccountNotFoundError(null), false);
});

test("only Alpaca accounts report open positions to the Live Hub", () => {
  // GET /api/live/positions answers 400 for every other broker; asking for a
  // cTrader account's positions only filled the console with failed requests.
  const account = (broker: string) =>
    ({ id: "a", name: "", broker, is_demo: true }) as unknown as LiveAccount;

  assert.equal(accountReportsOpenPositions(account("alpaca")), true);
  assert.equal(accountReportsOpenPositions(account("ALPACA")), true);
  assert.equal(accountReportsOpenPositions(account("ctrader")), false);
  assert.equal(accountReportsOpenPositions(account("")), false);
});

test("a realized P&L is shown only where the backend prices the fill quantity", () => {
  // A cTrader account read -170,303 while its balance had fallen by 1,774 (#784).
  const account = (broker: string) =>
    ({ id: "a", name: "", broker, is_demo: true }) as unknown as LiveAccount;

  assert.equal(unpricedPnlReason(account("Alpaca")), null);
  assert.match(unpricedPnlReason(account("ctrader")) ?? "", /contract size/);
  assert.match(unpricedPnlReason(null) ?? "", /not known/);
});
