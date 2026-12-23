import assert from "node:assert/strict";
import test from "node:test";

import { startPolling } from "../src/lib/poll.ts";

const wait = (ms: number) => new Promise((done) => setTimeout(done, ms));

test("a slow request is not joined by a second one", async () => {
  // The task list took 20 s on a busy server while the sidebar asked every 3 s;
  // the pile-up held all six browser connections and delayed Stop and Delete.
  let running = 0;
  let most = 0;
  let calls = 0;
  const stop = startPolling(async () => {
    calls += 1;
    running += 1;
    most = Math.max(most, running);
    await wait(40);
    running -= 1;
  }, 5);

  await wait(150);
  stop();

  assert.equal(most, 1);
  assert.ok(calls >= 2, `polled ${calls} times`);
});

test("polling starts at once, survives a failure and ends on stop", async () => {
  let calls = 0;
  const stop = startPolling(() => {
    calls += 1;
    return Promise.reject(new Error("down"));
  }, 5);
  assert.equal(calls, 1);

  await wait(40);
  assert.ok(calls > 1);
  stop();
  const atStop = calls;
  await wait(30);
  assert.equal(calls, atStop);
});
