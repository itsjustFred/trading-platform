import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { stripComments } from "./sourceRegion.ts";

const read = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

test("data page lists manifest sources, asset class, rows and two-sided columns", async () => {
  const page = stripComments(await read("../src/pages/DataManagementPage.tsx"));
  const types = stripComments(await read("../src/api/types.ts"));

  // The grouped entries carry every manifest source, not just the synthetic
  // "mixed" label, plus the asset class and parquet columns the backend now
  // emits for manifest-driven datasets (#488).
  for (const field of [
    "sources",
    "asset_class",
    "asset_classes",
    "columns",
    "row_count",
  ]) {
    assert.ok(
      types.includes(field),
      `DataSymbolEntry must type ${field} for the manifest-driven listing`,
    );
  }
  assert.match(page, /entry\.sources/);
  assert.match(page, /entry\.asset_classes|entry\.asset_class/);
  assert.match(page, /entry\.columns/);
  assert.match(page, /entry\.row_count/);
  // Two-sided Dukascopy files are flagged from their bid_/ask_ columns.
  assert.match(page, /bid_open/);
  assert.match(page, /ask_open/);
});

test("download modal offers the full Dukascopy pipeline timeframe set", async () => {
  const modal = stripComments(await read("../src/components/DownloadModal.tsx"));

  // The retired JForex source is gone from the picker; the backend still
  // accepts "jforex" as an alias for old callers.
  assert.doesNotMatch(modal, /value="jforex"/);
  // The pipeline serves every feed timeframe: tick/s1 from the hourly tick
  // feed, the rest resampled from M1 (#488 scope extension).
  const dukascopyOptions = modal.match(
    /DUKASCOPY_TIMEFRAME_OPTIONS = \[([^\]]*)\]/,
  );
  assert.ok(dukascopyOptions, "DUKASCOPY_TIMEFRAME_OPTIONS must exist");
  for (const required of [
    "tick",
    "s1",
    "m1",
    "m5",
    "m15",
    "m30",
    "h1",
    "h4",
    "d1",
    "w1",
    "mn1",
  ]) {
    assert.ok(
      dukascopyOptions[1].includes(`"${required}"`),
      `Dukascopy timeframe options must include ${required}`,
    );
  }
  // Offer side, merge flags, batch size and pause belonged to the retired
  // downloader; the pipeline has no such knobs, so the form must not send
  // or render them.
  const submit = modal.match(/downloadData\(\{[\s\S]*?\}\)/);
  assert.ok(submit, "downloadData call not found");
  for (const field of [
    "offer_side",
    "price_type",
    "merge_tick",
    "merge_s1",
    "batch_size",
    "pause_ms",
  ]) {
    assert.ok(
      !submit[0].includes(field),
      `downloadData must not send ${field} for the pipeline download`,
    );
  }
});

test("download modal defaults and requires a start date for tick/s1 scopes", async () => {
  const modal = stripComments(await read("../src/components/DownloadModal.tsx"));

  // The pipeline refuses tick/s1 requests without an explicit start, so
  // the dialog fills one in (7 days before the end) and still validates it
  // client-side (#488 review).
  assert.match(modal, /TICK_SCOPE_TIMEFRAMES/);
  assert.match(modal, /defaultTickStartDate/);
  assert.match(modal, /Tick and 1-second downloads require an explicit start date/);
});

test("data page has a top-level download action for unlisted instruments", async () => {
  const page = stripComments(await read("../src/pages/DataManagementPage.tsx"));

  // Instruments with no stored data have no tree row, so the download
  // dialog must also be reachable from a page-level action that opens it
  // with an empty, searchable instrument field (#489).
  assert.match(page, /openBlankDownload/);
  assert.match(page, />\s*Download data\s*</);
  const blank = page.match(/openBlankDownload = \(\) => \{([\s\S]*?)\};/);
  assert.ok(blank, "openBlankDownload handler not found");
  assert.match(blank[1], /symbols:\s*""/);
  assert.match(blank[1], /setDownloadModalOpen\(true\)/);
});

test("download modal stays open on the started task's live log", async () => {
  const modal = stripComments(await read("../src/components/DownloadModal.tsx"));

  // The form promises inline logs: submitting must keep the dialog open on
  // the LiveTerminal stream instead of closing it (#489).
  const submit = modal.match(/handleSubmit = async \(\) => \{([\s\S]*?)\n {2}\};/);
  assert.ok(submit, "handleSubmit not found");
  assert.match(submit[1], /setJobId\(res\.task_id\)/);
  assert.doesNotMatch(submit[1], /onClose\(\)/);
});

test("dukascopy registry failure surfaces a fallback hint, not a silent shortlist", async () => {
  const modal = stripComments(await read("../src/components/DownloadModal.tsx"));

  // The datalist falls back to ~34 common instruments when
  // /api/data/dukascopy/instruments fails; without a visible hint the
  // shortlist reads as the whole ~1600-entry registry (#489 review).
  assert.match(modal, /dukascopyRegistryFailed/);
  assert.match(modal, /Instrument suggestions unavailable/);
  assert.match(modal, /setDukascopyRegistryFailed\(true\)/);
});

test("/logs redirects to the canonical /logging route", async () => {
  const app = stripComments(await read("../src/App.tsx"));

  // "/logs" is the backend API prefix; the page route is /logging. The
  // obvious guess must redirect instead of rendering an empty shell (#489).
  assert.match(app, /path="\/logs"[^>]*element=\{<Navigate to="\/logging"/);
});
