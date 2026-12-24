import assert from "node:assert/strict";
import test from "node:test";

import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import type { AccountingVersionInfo, MatrixGridRow } from "../src/api/types.ts";
import { accountingMark, accountingSummary } from "../src/lib/accountingVersion.ts";
import { buildMatrixGrid } from "../src/lib/matrixGrid.ts";
import { bundleComponent } from "./componentBundle.ts";

// #887: a result from an older accounting version stays visible, but no view
// that ranks or compares results may show it as current.

const CURRENT: AccountingVersionInfo = { status: "current", version: 5, current_version: 5 };
const OLDER: AccountingVersionInfo = { status: "older", version: 4, current_version: 5 };
const UNKNOWN: AccountingVersionInfo = { status: "unknown", version: null, current_version: 5 };

const OLDER_TEXT = /older accounting version/;
const UNKNOWN_TEXT = /unknown accounting version/;

const ROUTER_SHIM = {
  match: /^react-router-dom$/,
  contents: `
import { createElement } from "react";
export function Link({ to, children, ...rest }) {
  return createElement("a", { href: to, ...rest }, children);
}
export const useNavigate = () => () => {};
export const useSearchParams = () => [new URLSearchParams(), () => {}];
`,
};

type Props = Record<string, unknown>;
const views = (await bundleComponent(
  "accounting-version-test",
  {
    stdin: {
      sourcefile: "accounting-version-probe.tsx",
      contents: `
export { MatrixGridMatrix } from "./src/features/matrix-grid/MatrixGridMatrix";
export { MatrixGridTable } from "./src/features/matrix-grid/MatrixGridTable";
export { MatrixTopRows } from "./src/features/matrix-grid/MatrixTopRows";
export { MatrixStrategySummary } from "./src/features/matrix-grid/MatrixStrategySummary";
export { AccountingNotice } from "./src/components/AccountingVersion";
export { SideIdentity } from "./src/features/backtests/CompareSideIdentity";
`,
    },
  },
  [ROUTER_SHIM],
)) as Record<string, ComponentType<Props>>;

function render(name: string, props: Props): string {
  const view = views[name];
  assert.ok(view, `${name} is exported`);
  return renderToStaticMarkup(createElement(view, props));
}

function row(accounting: AccountingVersionInfo | null | undefined, overrides: Partial<MatrixGridRow> = {}) {
  return {
    strategy: "demo",
    status: "ok",
    symbol: "EURUSD",
    timeframe: "1h",
    run_id: "run-1",
    backtest_id: "bt-1",
    total_trades: 42,
    sharpe: 1.2,
    cagr: 0.08,
    psr: 0.97,
    accounting,
    ...overrides,
  } as MatrixGridRow;
}

const noop = () => {};

/** Every view of the matrix page that prints a row's numbers. */
const ROW_VIEWS: Record<string, (item: MatrixGridRow) => string> = {
  grid: (item) => render("MatrixGridMatrix", { model: buildMatrixGrid([item]), metric: "sharpe" }),
  table: (item) =>
    render("MatrixGridTable", {
      rows: [item], total: 1, sortKey: "sharpe", sortDir: "desc", onSort: noop, page: 1, pageCount: 1, onPage: noop,
    }),
  "top rows": (item) => render("MatrixTopRows", { rows: [item] }),
  "strategy summary": (item) =>
    render("MatrixStrategySummary", {
      summaries: [{ strategy: "demo", status: "done", ok: 1, requested: 1, total_trades: 42, best_sharpe: 1.2 }],
      rows: [item],
    }),
};

for (const [name, view] of Object.entries(ROW_VIEWS)) {
  test(`${name}: an older or unknown result is marked, a current one is not`, () => {
    assert.match(view(row(OLDER)), OLDER_TEXT);
    assert.match(view(row(UNKNOWN)), UNKNOWN_TEXT);
    assert.match(view(row(undefined)), UNKNOWN_TEXT);
    assert.doesNotMatch(view(row(CURRENT)), /accounting version/);
    // The numbers stay readable: this is a marker, not a refusal.
    assert.match(view(row(OLDER)), /1\.20/);
  });
}

test("a failed cell has no result to mark", () => {
  assert.doesNotMatch(ROW_VIEWS.grid!(row(null, { status: "failed", sharpe: null })), /accounting version/);
});

test("a strategy summary is only marked by its own rows", () => {
  const html = render("MatrixStrategySummary", {
    summaries: [{ strategy: "demo", status: "done", ok: 1, requested: 1, total_trades: 42 }],
    rows: [row(CURRENT), row(OLDER, { strategy: "other" })],
  });
  assert.doesNotMatch(html, /accounting version/);
});

test("a compared backtest carries its own mark", () => {
  const side = { id: "a", name: "a", symbols: ["EURUSD"], timeframe: "1h", engine: "native" };
  const html = (accounting: unknown) => render("SideIdentity", { side: { ...side, accounting }, style: { text: "", border: "" } });

  assert.match(html(OLDER), OLDER_TEXT);
  assert.match(html(UNKNOWN), UNKNOWN_TEXT);
  assert.doesNotMatch(html(CURRENT), /accounting version/);
});

test("the notice counts each kind and is absent when everything is current", () => {
  const html = render("AccountingNotice", { results: [OLDER, OLDER, UNKNOWN, CURRENT, null] });

  assert.match(html, /role="status"/);
  assert.match(html, /2 results from an older accounting version/);
  assert.match(html, /1 result with an unknown accounting version/);
  assert.equal(render("AccountingNotice", { results: [CURRENT, null] }), "");
});

test("only an explicit current status counts as current", () => {
  assert.equal(accountingMark(CURRENT), null);
  assert.equal(accountingMark(null), null);
  for (const value of [undefined, UNKNOWN, { ...CURRENT, status: "later" } as unknown as AccountingVersionInfo]) {
    assert.equal(accountingMark(value)?.label, "unknown accounting version");
  }
  assert.match(accountingMark(OLDER)?.hint ?? "", /version 4; the current one is 5/);
  assert.deepEqual(accountingSummary([CURRENT, null]), []);
});
