import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { functionSource } from "./sourceRegion.ts";

const read = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

// The server refuses arming, re-pointing and deleting unless the request
// carries a confirmation, so the client has to send one. If it stops doing so,
// every control in the UI breaks at runtime with a 428 - and a source-level
// check is the only thing that catches it before someone clicks a button.
//
// Reading the source rather than mocking fetch is deliberate: the failure mode
// being guarded is the client and the server disagreeing, which a mock would
// faithfully reproduce.
test("the live client sends a confirmation on every state-changing control", async () => {
  const client = await read("../src/api/client.ts");

  // Status changes (arm / pause / stop). Scoped to the function body, not the file.
  assert.match(
    functionSource(client, "updateLiveDeploymentStatus"),
    /confirmation:\s*\{\s*confirmed_deployment_id:\s*deploymentId\s*\}/,
    "updateLiveDeploymentStatus must send confirmation.confirmed_deployment_id",
  );

  // Delete travels as a query param, because DELETE carries no body.
  assert.match(
    functionSource(client, "deleteLiveDeployment"),
    /confirm_deployment_id=\$\{encodeURIComponent\(deploymentId\)\}/,
    "deleteLiveDeployment must send confirm_deployment_id",
  );

  // The scope is real, rather than a slice that happens to contain the text: neither
  // body may mention the other function. Without this, an extractor that returned the
  // whole file would satisfy both assertions above and this file would look correct.
  // Verified by degrading the extractor to whole-file scope, which must fail here.
  assert.doesNotMatch(
    functionSource(client, "updateLiveDeploymentStatus"),
    /deleteLiveDeployment/,
    "the extractor is returning more than updateLiveDeploymentStatus",
  );
  assert.doesNotMatch(
    functionSource(client, "deleteLiveDeployment"),
    /updateLiveDeploymentStatus/,
    "the extractor is returning more than deleteLiveDeployment",
  );
});

test("the confirmation echoes the deployment rather than a fixed phrase", async () => {
  const client = await read("../src/api/client.ts");

  // A hardcoded phrase would satisfy a server that only checked presence. The
  // server checks the echoed id precisely so the wrong row cannot be confirmed.
  assert.doesNotMatch(
    client,
    /confirmed_deployment_id:\s*["'][^"']+["']/,
    "the confirmation must be the deployment id, not a literal string",
  );
});

test("deleting a live deployment asks the operator first", async () => {
  const hub = await read("../src/pages/LiveHub.tsx");

  const deleteStart = hub.indexOf("const handleDelete");
  const deleteHandler = hub.slice(
    deleteStart,
    hub.indexOf("const performDeleteDeployment", deleteStart),
  );

  // The click only opens the shared ConfirmDialog; the API call lives in
  // performDeleteDeployment, which the dialog's onConfirm invokes. A delete
  // that reached the API straight from handleDelete would skip the operator.
  assert.match(
    deleteHandler,
    /setDeleteTarget\(card\)/,
    "handleDelete must open the confirmation dialog, not delete directly",
  );
  assert.doesNotMatch(
    deleteHandler,
    /deleteLiveDeployment\(/,
    "handleDelete must not call the delete API before confirmation",
  );
  assert.match(
    hub,
    /<ConfirmDialog[\s\S]*?onConfirm=\{\(\) => \{[\s\S]*?performDeleteDeployment\(deleteTarget\)/,
    "the ConfirmDialog must run performDeleteDeployment on confirm",
  );
});

test("new deployment on a real-money account asks for confirmation before creating it", async () => {
  const source = await read("../src/features/live/NewDeploymentForm.tsx");
  const submitStart = source.indexOf("const handleSubmit");
  const submitEnd = source.indexOf("const submitRequest");
  assert.ok(submitStart >= 0 && submitEnd > submitStart, "submit handler and request helper exist");
  const handler = source.slice(submitStart, submitEnd);
  // The real-money branch must return before anything is sent.
  const guard = handler.indexOf("if (realMoney)");
  assert.ok(guard >= 0, "submit handler checks for a real-money account");
  assert.ok(
    handler.indexOf("setPendingRealMoney(built.request)", guard) > guard,
    "real-money submit parks the request for confirmation",
  );
  assert.equal(handler.includes("createLiveDeployment("), false, "submit handler never creates directly");
  assert.match(source, /<ConfirmDialog[\s\S]*open=\{pendingRealMoney !== null\}/);
});

test("stopping (cancel + flatten) and resuming a deployment ask the operator first; pausing does not", async () => {
  const source = await read("../src/pages/LiveHub.tsx");
  // The handler body runs from its declaration up to the next `}, [` deps list.
  const handler = (name: string) => {
    const start = source.indexOf(`const ${name} = useCallback(`);
    assert.notEqual(start, -1, `${name} is missing`);
    return source.slice(start, source.indexOf("}, [", start));
  };
  const stop = handler("handleStopControl");
  const play = handler("handlePlayControl");
  const pause = handler("handlePauseControl");
  // Stop flattens every open position of the deployment and Resume re-arms
  // entries: both go through a dialog instead of acting on the click.
  assert.match(stop, /setPendingControl\(\{\s*action: "stop"/);
  assert.equal(stop.includes("handleControl("), false, "stop must not act directly");
  assert.match(play, /setPendingControl\(\{\s*action: "play"/);
  assert.equal(play.includes("handleControl("), false, "resume must not act directly");
  // Pause only blocks new entries, so it stays one click.
  assert.match(pause, /handleControl\("pause"/);
  assert.match(source, /<ConfirmDialog[\s\S]*open=\{pendingControl !== null\}/);
});
