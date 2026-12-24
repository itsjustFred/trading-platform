import assert from "node:assert/strict";
import test from "node:test";

import { createLiveHubRefresher } from "../src/lib/liveHubRefresh.ts";

type Account = { id: string };

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const flush = () => new Promise((done) => setTimeout(done, 0));

test("deployments are published without waiting for any account's stats", async () => {
  // Stats over a six-figure balance history took 108 s; Pause and Stop, and the
  // status they set, must not wait for them.
  const seen: string[] = [];
  const refresh = createLiveHubRefresher<Account, string, number>({
    loadHub: async () => ({ accounts: [{ id: "slow" }], deployments: ["d1"] }),
    loadStats: () => new Promise<number>(() => {}),
    onHub: (hub) => seen.push(hub.deployments.join()),
    onStats: () => seen.push("stats"),
  });

  await refresh();

  assert.deepEqual(seen, ["d1"]);
});

test("stats are read one account at a time, so controls keep a free connection", async () => {
  // A browser opens at most six HTTP/1.1 connections per host. Reading every
  // account at once took them all, and a Stop waited behind the stats.
  const reads = new Map([["a", deferred<number>()], ["b", deferred<number>()], ["c", deferred<number>()]]);
  const asked: string[] = [];
  const seen: Array<[string, number]> = [];
  const refresh = createLiveHubRefresher<Account, string, number>({
    loadHub: async () => ({ accounts: [{ id: "a" }, { id: "b" }, { id: "c" }], deployments: [] }),
    loadStats: (account) => {
      asked.push(account.id);
      return reads.get(account.id)!.promise;
    },
    onHub: () => {},
    onStats: (id, stats) => seen.push([id, stats]),
  });

  await refresh();
  await flush();
  assert.deepEqual(asked, ["a"]);

  reads.get("a")!.resolve(1);
  await flush();
  assert.deepEqual(asked, ["a", "b"]);
  assert.deepEqual(seen, [["a", 1]]);

  // A refresh while the queue runs must not queue the waiting accounts twice.
  await refresh();
  reads.get("b")!.resolve(2);
  await flush();
  reads.get("c")!.resolve(3);
  await flush();
  assert.deepEqual(asked.slice(0, 3), ["a", "b", "c"]);
  assert.equal(asked.filter((id) => id === "b").length, 1);
  assert.equal(asked.filter((id) => id === "c").length, 1);
});

test("a failed stats read does not stop the accounts after it", async () => {
  const seen: string[] = [];
  const refresh = createLiveHubRefresher<Account, string, number>({
    loadHub: async () => ({ accounts: [{ id: "bad" }, { id: "good" }], deployments: [] }),
    loadStats: (account) => (account.id === "bad" ? Promise.reject(new Error("down")) : Promise.resolve(1)),
    onHub: () => {},
    onStats: (id) => seen.push(id),
  });

  await refresh();
  await flush();

  assert.deepEqual(seen, ["good"]);
});

test("a refresh during a running stats read does not start a second one", async () => {
  const first = deferred<number>();
  let reads = 0;
  let hubs = 0;
  const refresh = createLiveHubRefresher<Account, string, number>({
    loadHub: async () => ({ accounts: [{ id: "a" }], deployments: [] }),
    loadStats: () => {
      reads += 1;
      return first.promise;
    },
    onHub: () => {
      hubs += 1;
    },
    onStats: () => {},
  });

  await refresh();
  await refresh();
  assert.equal(hubs, 2);
  assert.equal(reads, 1);

  first.resolve(1);
  await flush();
  await refresh();
  assert.equal(reads, 2);
});

test("an older hub answer never overwrites a newer one", async () => {
  const older = deferred<{ accounts: Account[]; deployments: string[] }>();
  const answers = [older.promise, Promise.resolve({ accounts: [], deployments: ["PAUSED"] })];
  const seen: string[] = [];
  const refresh = createLiveHubRefresher<Account, string, number>({
    loadHub: () => answers.shift()!,
    loadStats: async () => 0,
    onHub: (hub) => seen.push(hub.deployments.join()),
    onStats: () => {},
  });

  const slow = refresh();
  await refresh();
  older.resolve({ accounts: [], deployments: ["ACTIVE"] });
  await slow;

  assert.deepEqual(seen, ["PAUSED"]);
});

test("a failed hub read rejects, a failed stats read leaves the account unknown", async () => {
  const failing = createLiveHubRefresher<Account, string, number>({
    loadHub: () => Promise.reject(new Error("down")),
    loadStats: async () => 0,
    onHub: () => {},
    onStats: () => {},
  });
  await assert.rejects(failing(), /down/);

  const seen: string[] = [];
  const refresh = createLiveHubRefresher<Account, string, number>({
    loadHub: async () => ({ accounts: [{ id: "a" }], deployments: [] }),
    loadStats: () => Promise.reject(new Error("stats down")),
    onHub: () => seen.push("hub"),
    onStats: () => seen.push("stats"),
  });
  await refresh();
  await flush();
  assert.deepEqual(seen, ["hub"]);
});
