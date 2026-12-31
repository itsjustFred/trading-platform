# DATA SOURCES

This document describes the data sources that currently exist in the repository,
how they are ingested, and where they land inside `$TRADING_DATA_DIR`.

## Canonical storage layout

All normalized OHLCV data is stored as parquet under the manifest-driven
store (`shared/ohlcv_store.py`, #471):

```text
$TRADING_DATA_DIR/ohlcv/<source>/manifest.json
$TRADING_DATA_DIR/ohlcv/<source>/<SYMBOL>/<SYMBOL>_<TF>.parquet
$TRADING_DATA_DIR/ohlcv/<source>/<SYMBOL>/<SYMBOL>_<TF>_<segment>.parquet
```

`<TF>` is the store's file token (`1h` → `H1`, `1d` → `D1`, `tick` → `TICK`).
`asset_class`, `region`, and `source_symbol` are NOT path components — they
live in the source's `manifest.json` entry for each symbol, next to the
per-file `rows`/`first`/`last` statistics every reader resolves through
`ohlcv_store.list_datasets` / `find_dataset` / `find_datasets` /
`load_dataset` / `entry_for_path`. The store
normalizes `asset_class` and `region` to lowercase on both read and write,
so every consumer sees one spelling. `load_dataset` is the single
select+read seam (`find_dataset` + `read_frame` in one call) and
`parquet_timestamp_bounds` / `timestamp_bounds_from_parquet` are the single
row-group-statistics boundary readers behind `timestamp_bounds`
(`stats_only`: statistics only, `None` when any row group lacks them) and
the catalog/resume readers.

Examples:

```text
~/data/ohlcv/dukascopy/manifest.json
~/data/ohlcv/dukascopy/EURUSD/EURUSD_H1.parquet
~/data/ohlcv/yfinance/AAPL/AAPL_D1.parquet
~/data/ohlcv/dolthub/MSFT/MSFT_D1.parquet
~/data/ohlcv/huggingface/BTCUSD/BTCUSD_H1.parquet
```

Parquet files the manifest does not declare are ignored by every reader.
A missing `manifest.json` reads as an empty store, but a corrupt or
non-object one fails loudly, as does a manifest-declared parquet file
that is absent from disk — silent gaps would produce wrong backtests.
Trees written in the pre-#471
`ohlcv/{source}/{asset_class}/[{region}/]{symbol}/{timeframe}.parquet` layout
are converted once with `scripts/migrate_ohlcv_layout.py`.

The catalog builder reads the manifest store and writes `catalog.json`:

```bash
python -m data_tools.catalog_builder -o "$TRADING_DATA_DIR/catalog.json"
```

### Operations notes

- **Rebuild the catalog after store changes.** The viewer's Data page peeks
  `catalog.json` first and only falls back to a live manifest scan when the
  catalog is absent or its fingerprint check fails. After bulk downloads or
  layout migrations, rerun the builder above or the listing shows stale
  ranges/rows. A stray `catalog.json` once landed in the host DATA_DIR from
  a test run (#514); the pytest sandbox now refuses writes into the real
  DATA_DIR, but if the Data page ever disagrees with `ohlcv/*/manifest.json`,
  check the catalog's mtime first.
- **The frontend is a built bundle.** `trading-frontend.service`
  (`scripts/setup_services.sh`) serves `frontend/dist` statically via
  `npx serve`. Pulling frontend changes is not enough — rebuild on deploy
  (`cd frontend && npm ci && npm run build`) or the UI keeps serving the
  stale bundle until the service restarts on new files.

## Universe provenance (point-in-time / survivorship bias)

A symbol list resolved at run time says nothing about *when* its membership was
determined. A backtest over "the S&P 500 constituents" built from today's list
omits every name removed from (or delisted out of) the index before the run, and
the omission is invisible: those tickers cannot be downloaded from a current
list, so the artifact looks complete.

Every `runner.cli run` therefore persists `universe_provenance` in `meta.data`
(next to `execution_context`) with the provider, the as-of date, the symbol
count and a digest of the list, the membership basis, and a plain-language
`disclosure`. The operator can declare what the list actually is:

```bash
python -m runner.cli run ... \
  --universe-source sp500-constituents.csv \
  --universe-as-of 2026-09-01 \
  --universe-membership current
```

* `membership_basis` is `undeclared` (the default), `current`, or
  `point_in_time`. Undeclared stays unknown — it is never promoted to
  point-in-time, because nothing in this platform can re-derive a past
  membership (`PLATFORM_MEMBERSHIP_SOURCES` is empty).
* Declaring `point_in_time` requires `--universe-as-of`, and an as-of date after
  the backtest window end is rejected: membership known only *after* the
  history it is applied to is look-ahead, which is a worse failure than
  survivorship bias because it is silent.

Optimizations carry the base artifact's record onto their own payload and add
two diagnostics (`diagnostics.survivorship` and
`diagnostics.subperiod_stability`, see `runner/universe_provenance.py` and
`runner/optimization_diagnostics.py`):

* **survivorship** counts what the stored OHLCV supports — symbols with no data
  covering the window start (with the size of their first-bar gap), symbols that
  only appear later, symbols whose data stops before the window closes — and
  states the bias *direction* from the declared membership basis. The
  *magnitude* is always `None`: the symbols carrying the bias are the ones
  missing from the universe, so nothing over the present universe can bound it.
  `undefined_metrics` names every quantity that stays unknown.
* **subperiod_stability** reports whether the parameter value the study chose
  also wins in each walk-forward sub-period of the window it was scored on.
  Index-membership drift shows up here as a winner that changes over time.

Both are reported diagnostics, not gates: a run is never blocked for having an
unknown membership, it is only labelled.

Only `runner.cli run` records the provenance today; the grid/matrix runners
produce cell artifacts without it. Such an artifact is not treated as
point-in-time — `read_universe_provenance` returns the explicit "not recorded"
shape and the optimizer's `survivorship` view reports `bias_direction:
"unknown"`.

## Holiday closures in the data checks

A CFD that trades around the clock on weekdays has no bars while its exchange
is closed for a holiday. Three checks leave these closures out, and all three
take them from the same list (`shared/venue_calendar.py::closure_group`,
`shared/venue_calendar.py::fx_week_closure_dates`):

| Check | Beside the closure it still allows |
|---|---|
| Coverage gate before a backtest (`data_tools/auto_download.py::analyze_ohlcv_coverage`) | 12 open hours; no missing day on daily bars |
| Optimizer, per train/validation/test segment (`data_tools/auto_download.py::has_sufficient_segment_coverage`) | nothing extra: 95% of the bars and no gap over 3 bars, as on any other day |
| File report (`data_tools/validate.py::validate_parquet`) | the gap length it leaves unreported on any other day |

The optimizer is stricter on purpose, so it can refuse a range the coverage gate
accepts. The usual case is an early close on 24 December: that is a trading day,
and its missing hours count. A symbol without a closure list gets no exception,
and an index or metal without a cached broker schedule is refused by the
optimizer because its trading hours are unknown, unless the base backtest has an
explicit session window.

## Source overview

| Source | Primary entrypoint | Current role | Typical asset classes |
| --- | --- | --- | --- |
| Dukascopy | `python -m data_tools.dukascopy update` (manual downloads run it without `--upload`) | Sole writer of `ohlcv/dukascopy`: two-sided bid/ask M1 plus M5–W1 rebuilt from M1 | `forex`, `metals`, `indices`, `energy` |
| Dolthub | `python -m data_tools.dolthub_manager update` and `python -m data_tools.downloaders.dolthub_dl` | Repo sync plus targeted SQL exports | `equity`, `options`, fundamentals |
| HuggingFace | `python -m data_tools.downloaders.huggingface_dl` | Direct parquet / dataset ingestion | `equity`, `crypto`, dataset-dependent |
| HistData | `python -m data_tools.downloaders.histdata_dl` | Free historical FX import | `forex` |
| cTrader | `python -m data_tools.downloaders.ctrader_dl` | CSV import path for cTrader exports | `forex`, `index` |
| yfinance | `python -m data_tools.migrate_csv --execute` | Legacy import path into canonical storage | `equity` |

## Dukascopy

On-demand Dukascopy downloads (viewer Data page, missing-data auto-download)
run the in-repo pipeline described under
[Dukascopy dataset pipeline](#dukascopy-dataset-pipeline-r2-mirror) —
`python -m data_tools.dukascopy update` **without** `--upload`; only the
weekly cron mirrors the dataset to R2. The pipeline is the only writer of
`ohlcv/dukascopy`. A manual download may be scoped with `--symbols` and
`--timeframes` (or the equivalent request fields): the pipeline then fetches
only the requested instruments and only the bi5 data those timeframes need —
hourly tick files for `tick`/`s1`, daily candles for everything else — and
publishes just the requested outputs, leaving data outside the scope
untouched. With no scope the run is the weekly behaviour: every candle
timeframe for the requested (or all manifest) symbols.

`data_tools/dukascopy/native.py` remains only as a library for auxiliary
tooling — `download_minute_candles`/`download_bi5_files` for
`scripts/fetch_differential_slice.py` and tick harvesting. Both accept an
opt-in `raw_cache_dir` for that slice fetch only: valid stored raw days are
read before the network and successful, non-empty, parseable responses are
written atomically; every other caller keeps the unchanged plain download
path. Its
`DukascopyDownloader` store-writing class is no longer called by any
module: `data_tools/download_grid_market_data.py` routes its fetches
through `pipeline.update_dataset` like every other Dukascopy download,
and derives only the store datasets the pipeline does not publish (30m
resamples and requested-name alias copies). The retired JForex/JPype path
(`data_tools/downloaders/jforex_dl.py`) and the viewer's native fallback have
been removed (#488); `jforex` is still accepted as a request alias that
routes to the same pipeline command.

### What the pipeline serves

- Every instrument in the feed registry
  (`data_tools/config/dukascopy_instruments.json`, ~1600 entries — forex
  majors and crosses, metals, energies, indices, equities/ETFs and crypto
  CFDs) resolved by `data_tools/dukascopy/instruments.py`. Each entry
  carries the canonical symbol, Dukascopy feed code, asset class, decimal
  factor and first tick-history date; a manual download of a symbol the
  weekly job never maintained creates its manifest entry with the right
  `asset_class`. The legacy weekly-16 spellings in `CANONICAL_ALIASES`
  (`US100`, `USTEC`, `US500`, `USOIL`, `UKOIL`) still resolve. Pairs the
  feed does not list (e.g. `EURRUB`) are rejected with a 400 and fall
  through to the generic vendors in auto-download routing.
- Every timeframe the feed provides, in genesis spelling: `tick`, `s1`,
  `m1`, `m5`, `m15`, `m30`, `h1`, `h4`, `d1`, `w1`, `mn1` (monthly). `tick`
  and `s1` are built from the hourly `{HH}h_ticks.bi5` feed — tick keeps
  the two-sided bid/ask prints with volumes, `s1` resamples them into
  two-sided one-second bars — and publish as monthly segment files
  (`<SYM>_TICK_YYYY_MM.parquet`, `<SYM>_S1_YYYY_MM.parquet`). `m30` and
  `mn1` are resampled from M1 like the other higher timeframes (`MN1` is a
  new store token in `shared/ohlcv_store.py`). A scoped run publishes only
  the requested outputs; an unscoped run keeps the weekly candle set
  (M1, M5, M15, H1, H4, D1, W1) and never touches tick data.
- Dukascopy coverage is still exposed per timeframe in the API response
  (`coverage.<timeframe>.available/start`) so the UI can show explicit
  availability rows; the genesis file lists historical first-availability
  dates for the three instruments it covers and is used only to warn when
  a requested start precedes known coverage.

### Holiday closures in the coverage gate

A backtest stops when an OHLCV series has an internal gap over the threshold
(`data_tools/auto_download.py::analyze_ohlcv_coverage`). For a CFD that trades
around the clock on weekdays, a gap is accepted (and logged) only if the closure
list of its group explains it (`shared/venue_calendar.py::closure_group`,
`shared/venue_calendar.py::fx_week_closure_dates`):

| Group | Symbols | Closed on |
|---|---|---|
| `fx` | forex | 25 December, 1 January |
| `us_holidays` | metals, US indices, CRUDE (WTI) | 25 December, 1 January, Good Friday; a Sunday holiday moves to Monday, and Christmas on a Saturday moves to Friday 24 December |
| `ice_brent` | BRENT | the same, but Friday 24 December stays a trading day |
| `xetra` | DAX | 25 December, 1 January, Good Friday, plus the listed dates of the Xetra calendar |
| `lse` | FTSE100 | the same three, plus the listed bank holidays of England and Wales |
| `eurex` | EURO50 | the same three, plus the listed dates of the Eurex calendar |
| `eu_index` | other European indices | 25 December, 1 January, Good Friday |

At most 12 hours of trading time may be missing beside the closure; daily bars
may miss no trading day at all. Early closes (24 December unless listed above,
31 December, Thanksgiving) are trading days and excuse nothing, except the
listed London half days below. Every other symbol, gas and
diesel included, has no list and its gaps are refused. A list needs both the
exchange's holiday rule and the published bars behind it.

The European CFDs trade through many exchange holidays, and differently each
year. `shared/venue_calendar.py::_EXCHANGE_CLOSURES` therefore lists their extra
closures per exchange and year (2015 to 2026). A date is on it only if the
exchange was closed **and** the published H1 bars hold no bar for that New York
trading date. A year that is not listed gets only the three common days.

Half days are listed in `shared/venue_calendar.py::_EARLY_CLOSES`, for FTSE100
only: 24 and 31 December 2015, 23 December 2016, 24 and 31 December 2020. The
coverage gate then leaves out the hours from the early close to 17:00 New York,
but only if the last bar before the gap is the one that reaches the early close.
Missing bars before it are never excused, and neither is a series that trades
after it. The optimizer and the file report do not use this
list. The time is the later of the exchange's early close (12:30 London time)
and the end of the published 1m bars, because only from then on do both sides
name the market closed.

**Yearly upkeep**, once the bars of a new year are stored:

1. Run `data_tools/auto_download.py::analyze_ohlcv_coverage` over the full range
   of DAX, FTSE100 and EURO50 and look at the refused gaps.
2. Holidays: compare the days without H1 bars with the exchange's calendar and
   add the dates both name to `_EXCHANGE_CLOSURES`.
3. Half days: only if a gap that starts with one is still refused, look up the
   exchange's early close and the end of the last 1m bar, and add the later of
   the two to `_EARLY_CLOSES` in UTC.
4. Extend the evidence in `tests/test_venue_calendar.py`. If the calendar and
   the bars disagree, leave the date out.

Not covered for these symbols:

- EURO50 on 19 July 2024 has no bars although the exchange was open: refused.
  The same holds for FTSE100 on 2 January 2025, but that hole is shorter than
  the 3-day threshold, so it is not refused.
- EURO50 on 24 December 2020: Eurex was closed all day, but the CFD traded until
  18:15 UTC. The two sides disagree, so the gap is refused on 1m to 1h bars.
- FTSE100 on 24 and 31 December 2015 on 1m, 5m and 15m: the bars stop at 12:00,
  half an hour before the exchange closed, so bars are missing and the gaps are
  refused. On 1h and 4h no bar is missing and they pass.
- DAX on `1d` is refused, because its files mix an equity source with the CFD
  source.

## Dolthub

Files:

- `data_tools/dolthub_manager.py`
- `data_tools/downloaders/dolthub_dl.py`

### Two distinct workflows

1. **Repo sync/export path** (`dolthub_manager.py`)
   - Used by the viewer for source `dolthub`
   - Clones or updates repos under `$TRADING_DATA_DIR/dolthub/`
   - Exports canonical parquet files under the manifest store:
     - `ohlcv/dolthub/{SYMBOL}/{SYMBOL}_D1.parquet`
     - `fundamentals/dolthub/earnings/*.parquet`
     - `fundamentals/dolthub/rates/*.parquet`

2. **Targeted REST query exporter** (`dolthub_dl.py`)
   - Uses the Dolthub HTTP API for narrow symbol/table exports
   - Best for scripted one-off extracts

### Repositories currently encoded in the repo

- `post-no-preference/stocks`
- `post-no-preference/earnings`
- `post-no-preference/options`
- `post-no-preference/rates`

### Example

```bash
python -m data_tools.dolthub_manager update
```

```bash
python -m data_tools.downloaders.dolthub_dl \
  --repo post-no-preference/stocks \
  --symbol AAPL \
  --start 2024-01-01 \
  --end 2024-12-31
```

## HuggingFace

File: `data_tools/downloaders/huggingface_dl.py`

### What it uses

- HuggingFace dataset parquet endpoints
- Optional `datasets` library fallback
- Optional `HF_TOKEN`

### Current behavior

- Downloads parquet-backed datasets or streams rows via the hub fallback.
- Writes normalized parquet under `ohlcv/huggingface/...`.
- Ships with a short allowlist of known finance datasets, but also accepts a
  dataset argument.

### Example

```bash
python -m data_tools.downloaders.huggingface_dl \
  --dataset edarchimbaud/timeseries-1d-sp500 \
  --symbol AAPL \
  --timeframe 1d
```

## HistData

File: `data_tools/downloaders/histdata_dl.py`

### Current role

- Imports free FX minute data from histdata.com
- Resamples `1m` to higher frames locally after download
- Writes into the manifest store as `ohlcv/histdata/{SYMBOL}/{SYMBOL}_<TF>.parquet`

### Example

```bash
python -m data_tools.downloaders.histdata_dl --symbol EURUSD --years 2020-2025
```

## cTrader

File: `data_tools/downloaders/ctrader_dl.py`

### Current role

- Primarily a CSV import bridge
- Reads local cTrader exports and normalizes them into parquet
- There is no fully implemented authenticated live cTrader download path in
  this repo today

### Example

```bash
python -m data_tools.downloaders.ctrader_dl \
  --symbol EURUSD \
  --timeframe 1h \
  --csv-file /path/to/export.csv
```

## yfinance

Files: `data_tools/downloaders/yfinance_dl.py` (live downloader), `data_tools/migrate_csv.py` (legacy CSV import)

### Current truth

The live downloader module is `data_tools/downloaders/yfinance_dl.py`
(`YFinanceDownloader`). The `yfinance` source name also appears in data paths
and in some UI labels because the platform stores equity datasets under:

```text
$TRADING_DATA_DIR/ohlcv/yfinance/{SYMBOL}/{SYMBOL}_<TF>.parquet
```

Existing CSV archives are additionally populated through
`data_tools/migrate_csv.py`.

### 4h bucket convention (DV-B20)

yfinance only provides 60m bars for the `4h` output timeframe. The downloader
resamples those onto the canonical UTC-aligned 4h grid (00:00 UTC origin;
labels 00/04/08/12/16/20 UTC) and keeps the provider's native bucket size in
the `source_bucket_timeframe` column. Cross-source comparisons must resample
all sources onto the same bucket convention first.

### Offer-side semantics (Dukascopy)

The Dukascopy pipeline always fetches both offer sides and stores them as
`bid_*`/`ask_*` columns on every timeframe, so `offer_side`/`price_type`,
`merge_tick`/`merge_s1`, `batch_size` and `pause_ms` no longer affect
Dukascopy downloads (#488). They remain accepted request fields for
backwards compatibility but are ignored when building the pipeline command.

### What gets migrated

- Legacy LEAN equity CSVs into `1h`, `15m`, and `1d`
- Stockkit CSVs into `5m`
- Shared universe files into `$TRADING_DATA_DIR/universes/`

### Example

```bash
python -m data_tools.migrate_csv --execute \
  --lean-data /path/to/custom_lean_integration/data \
  --stockkit-data /path/to/stockkit_ai_bot/data \
  --lean-universe /path/to/universe_sp500.txt
```

Without a flag the importer looks under `~/Desktop/`, warns when that source is
missing or holds no importable file, and skips it. A path given on the command
line must exist: the first two are folders with at least one importable CSV, the
third is a single file. A run without any source is refused.

## Dukascopy dataset pipeline (R2 mirror)

Separate from the on-demand downloader above, `data_tools/dukascopy/` contains
the incremental pipeline that maintains the canonical two-sided OHLCV dataset
mirrored to the `tp-ohlcv` R2 bucket. The dataset is the `dukascopy` source of
the shared OHLCV store (`shared/ohlcv_store.py`), so on disk it lives at
`$DATA_DIR/ohlcv/dukascopy/`:

```
<data_root>/ohlcv/dukascopy/manifest.json
<data_root>/ohlcv/dukascopy/<SYM>/<SYM>_<TF>.parquet     TF in TICK S1 M1 M5 M15 M30 H1 H4 D1 W1 MN1
<data_root>/ohlcv/dukascopy/<SYM>/<SYM>_<TF>_YYYY_MM.parquet   TICK/S1 monthly segments
```

Each symbol entry in `manifest.json` records `asset_class`, `region`,
`source_symbol`, `dukascopy_symbol`, `decimal_factor`, per-file
`rows`/`first`/`last` under `files`, and `missing_days_bid` /
`missing_days_ask`.

### Layout

- `data_tools/dukascopy/fetch.py` — daily `m1` `.bi5` candle download
  (`BID`/`ASK`) into `<raw_dir>/<SYM>/<SIDE>/<YYYY>/<MM>/<DD>.bi5` over HTTPS;
  every day in the fetch window is re-requested (the raw cache is scratch,
  not final), and an empty body is only cached after a confirmation retry.
  `fetch_tick_range` does the same for the hourly tick feed into
  `<raw_dir>/<SYM>/ticks/<Y>/<M>/<D>/<HH>.bi5`.
- `data_tools/dukascopy/instruments.py` — the full feed registry loaded from
  `data_tools/config/dukascopy_instruments.json`: canonical symbol, feed
  code, asset class, decimal factor and tick-history start per instrument,
  plus alias/code/name resolution.
- `data_tools/dukascopy/convert.py` — bi5 decode (candles and ticks),
  flat-minute dropping, M1 → higher-timeframe resampling (W1 bins run
  Sunday 00:00 UTC → Sunday, left-labelled; MN1 buckets calendar months),
  tick → TICK/S1 frame building, and the outer bid/ask join into
  `bid_*`/`ask_*` columns.
- `data_tools/dukascopy/validate.py` — dataset contract enforced before
  anything is published: UTC `timestamp`, strictly increasing unique bars,
  no NaN in a fully-required column, `ask >= bid`, and
  `low <= open, close <= high` on both sides. Minutes where exactly one side
  traded (NaN on the other) are counted per symbol and reported, not failed.
- `data_tools/dukascopy/calendar.py` — empirical market-closed calendar used
  by gap validation: days inside the fetch window with no bars on either
  side (or only one side) fail the run unless the market is closed
  (weekend, holiday recurrence, year-end, …).
- `data_tools/dukascopy/pipeline.py` — `update_dataset(data_root)`: reads
  `last` from the source manifest via `shared.ohlcv_store`, fetches through
  the last complete UTC day, appends M1 without seam duplicates, re-resamples
  higher timeframes from the first affected bin, validates, then publishes
  staged files atomically with `manifest.json` written last under the
  per-source manifest lock. Stored M1 is normalised and re-validated before
  it is split into sides, so minutes written by other store writers that
  leave plain `open`..`volume` columns survive as one-sided bid rows instead
  of being dropped; content that cannot be represented fails the run loudly.
  `files` keys the pipeline does not own are kept in the published manifest. Leftover `*.tmp` publish files and
  manifest/file drift are detected and repaired or fail loudly. `--full`
  rebuilds every symbol from 2015-01-01, bypassing the stored M1 and raw
  cache.
- `data_tools/dukascopy/upload.py` — SigV4-signed S3 client for R2;
  manifest-driven and idempotent: every listed object is HEAD-compared by
  size and single-part ETag (MD5), missing/drifted objects are PUT and
  re-verified, and `manifest.json` is always uploaded last. Keys start with
  `dukascopy/` (see [Bucket layout](#bucket-layout)).

### CLI and scheduling

```bash
python -m data_tools.dukascopy update --data-dir /path/to/data [--upload] [--bootstrap]
```

`--symbols`, `--timeframes`, `--full`, `--start`, `--end`, `--raw-dir`,
`--concurrency` are also supported. `--timeframes` takes genesis spellings
(`tick,s1,m1,m5,m15,m30,h1,h4,d1,w1,mn1`); `tick`/`s1` scope the run to the
hourly tick feed and the other candle timeframes to the daily bi5 feed, and
either scope may be requested alone. `tick`/`s1` scopes require an explicit
`--start`: without one the run would fetch every hourly tick file since the
instrument's first tick. Tick/S1 monthly segment files are independent, so
non-adjacent windows (e.g. January, then June) are allowed and leave the
gap unfilled; for candle timeframes a `--start` after the last published
bar extends the fetch back to the stored end, and an `--end` at or before
the first published bar extends it forward through the first stored day,
so the gap is covered in both directions and no timeframe publishes
across a hole. The
pipeline is intentionally **not** a scheduler job — it is run standalone (weekly, Sunday night UTC) so its
multi-GB peak memory never lands in the live-trading daemon:

```cron
# /etc/cron.d/dukascopy — weekly Sunday 22:00 UTC
0 22 * * 0  deploy  cd /opt/trading-platform && .venv/bin/python -m data_tools.dukascopy update --data-dir /mnt/block-volume-data --upload >> /var/log/dukascopy-update.log 2>&1
```

Failures and incomplete fetches emit `data.alert` records that reach the
Discord ops webhook (`OPS_ALERT_WEBHOOK_URL`) when the alert sink is
installed; `.env` is loaded via `shared.constants` before the sink is
configured. Known limitation: an OOM-kill or SIGKILL sends **no** alert —
the process dies before the alert path runs and there is no heartbeat.
Check `/var/log/dukascopy-update.log` and the manifest's freshness if the
weekly update seems to have stopped.

### Cutover (one-time)

The pipeline expects the canonical R2-format dataset — the tree mirrored to
the `tp-ohlcv` bucket, with its own `manifest.json` — at
`$DATA_DIR/ohlcv/dukascopy/`. On the production host that tree currently
lives at `/mnt/block-volume-data/dukascopy/`, while
`/mnt/block-volume-data/ohlcv/dukascopy/` still holds the old JForex
layout (`forex/`, `indices/`, `metals/`, `energy/` — no manifest;
`scripts/migrate_ohlcv_layout.py` does **not** convert this source). Before
the first scheduled run:

1. Move the old-layout directories out of `$DATA_DIR/ohlcv/dukascopy/`
   (e.g. to `$DATA_DIR/ohlcv-legacy/dukascopy/`), or delete them once their
   contents are confirmed superseded by the canonical tree. Then remove the
   now-empty directory (`rmdir $DATA_DIR/ohlcv/dukascopy`); otherwise the
   `mv` in step 2 nests the dataset as `ohlcv/dukascopy/dukascopy/`.
2. Move the canonical dataset into place, e.g.
   `mv /mnt/block-volume-data/dukascopy /mnt/block-volume-data/ohlcv/dukascopy`
   (adjust for the actual `$DATA_DIR`).
3. Run once **without** `--upload` and confirm the run reports `ok` and the
   manifest verifies before enabling the cron above.
4. Enable the weekly cron.

As a guard, the pipeline refuses to run when the source dir already
contains parquet files but `manifest.json` is missing or empty — that state
means the cutover move has not happened, and a run would otherwise refetch
the full history since 2015-01-01. `--bootstrap` is the explicit override
for a deliberate full download; it is not part of the cron line.

### R2 upload environment

`R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`
(`tp-ohlcv`), optional `R2_REGION` (default `auto`). Upload is only attempted
with `--upload`. `R2_BUCKET` is the bare bucket name: the upload adds the
`dukascopy/` prefix itself.

### Bucket layout

The bucket mirrors `<data_root>/ohlcv/`, so each file keeps its path below
that directory:

```
s3://tp-ohlcv/dukascopy/manifest.json
s3://tp-ohlcv/dukascopy/<SYM>/<SYM>_<TF>.parquet
```

`shared/ohlcv_store.py::mirror_prefix` is the one definition of the
`dukascopy/` prefix. The upload
(`data_tools/dukascopy/upload.py::upload_dataset`) and the CI sync
(`scripts/ci/fetch_ohlcv.py::fetch_plan`) both use it, and
`tests/test_ohlcv_mirror_roundtrip.py` runs one against the other.

**One-time maintainer step after #861.** Before that fix the weekly job wrote
to the bucket root, so the copy below `dukascopy/` was never refreshed.

1. Before the upload, check the pinned windows against the dataset that is
   about to be uploaded. This only reads the store:

   ```bash
   TP_TEST_OHLCV_DIR=$DATA_DIR/ohlcv FAIL_ON_MISSING_DATA=1 python -m pytest \
     tests/strategies/test_ohlcv_slice_pins.py tests/strategies/test_native_goldens.py
   ```

   A failure here is what `ohlcv-data-tests` would report on every PR after
   the upload.
2. Update the production checkout and run one upload: the weekly command with
   `--upload`, or wait for the next cron run. The first run sends every file
   that differs from the old copy, so it takes longer than usual.
3. The objects at the bucket root (`manifest.json` and `<SYM>/`, without
   `dukascopy/`) are leftovers that nothing reads or writes. They may be
   deleted once step 2 has succeeded.

### R2 sync in CI (#474)

CI never reads R2 directly from the platform code — the engines only see
local parquet. The composite action `.github/actions/fetch-ohlcv` syncs
*only the requested* `(symbol, timeframe)` files plus `manifest.json` from
`s3://tp-ohlcv/dukascopy/` into `<dest>/ohlcv/dukascopy/` via
`scripts/ci/fetch_ohlcv.py` (AWS CLI, `AWS_REQUEST_CHECKSUM_CALCULATION=
when_required` / `AWS_RESPONSE_CHECKSUM_VALIDATION=when_required` for R2).
Every weekly upload overwrites the CI copy in place, so a job spec pinned to
an earlier `manifest.json` is refused with `ManifestMismatchError`.

A sync ends with files and manifest of **one upload**, or it fails
(`scripts/ci/fetch_ohlcv.py::fetch`, #864). The upload replaces objects in
place and always sends the manifest last, so:

- The manifest is read before and after the files. If it changed (content or
  upload time), an upload finished in between and the sync starts over, at
  most three times.
- Each requested file listed in the manifest must exist, match the entry's
  `rows`, `first` and `last`
  (`shared/ohlcv_store.py::declared_stat_problems`), and must not have been
  uploaded more than six hours after the manifest. A difference means that an
  upload is running or failed partway. **To fix it, wait for the upload or run
  it again**, then repeat the job. Until then every sync of an affected file
  fails.
- A file without a manifest entry is named in the log and not checked. No
  reader uses it.

The manifest holds no content hash. The upload time already separates two
uploads that agree in rows and bounds, such as the running month in `MN1`.
Not detected: a file with equal rows and bounds that was uploaded less than
six hours after the manifest, or replaced between the sync's listing and its
download, by an upload that has not finished when the sync ends.

The MT5 parity jobs sync separately. Each records the sha256 of its
`manifest.json` as `ohlcv_manifest_sha` in its artifact, and
`scripts/parity_compare.py` reports breakage instead of a comparison when the
two differ or one is missing.
Not detected: an upload between the two syncs that only corrects prices and
leaves rows and bounds of every file as they were, because the manifest is then
the same. The weekly upload extends the bounds and is detected.

Because composite actions cannot select a GitHub environment, the **calling
job** must declare `environment: cloudflare_r2`, which holds the
`R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` / `R2_ENDPOINT` secrets; the
secrets are passed in as action inputs. The bucket is public-repo
adjacent data, so OHLCV is never uploaded as a workflow artifact — every
job that needs it syncs it itself.

`.github/workflows/ohlcv-data-tests.yml` uses it to run the
`TP_TEST_OHLCV_DIR`-gated strategy tests plus the real-data engine smoke
test under `FAIL_ON_MISSING_DATA=1` — a dataset-gated test fails loudly in
CI rather than skipping silently (#563). It runs on every pull request and
every night; a push to main skips it only if a pull request run already passed
on exactly the same files (`scripts/ci/find_tested_tree.py`). The fetch list is the union of the
native goldens' pairs, the `ohlcv_slice_pins.json` window pins, and every
`tests/strategies/test_*.py` module's
`TEST_SYMBOL`/`TEST_TIMEFRAME` declaration (a string literal — a computed
declaration fails the requirements run rather than silently dropping the
module), emitted as explicit
`(symbol, timeframe)` pairs by `scripts/ci/ohlcv_test_requirements.py`
(`scripts/ci/native_golden_requirements.py` covers the golden half alone).
Module pairs the weekly mirror cannot serve — anything outside the
pipeline's `CANONICAL_SYMBOLS` at the weekly candle timeframes, e.g. the
US500/SPY/AAPL-gated modules — are named in the job summary and excluded
from the strict pytest run by `--ignore`, since `fetch_ohlcv` would abort
on a pair with no remote files. `TP_TEST_OHLCV_DIR` there names the *store
root* (`<dest>/ohlcv`).

`.github/workflows/backtest-job.yml` uses it to run a dispatched
`runner.job` spec (#556): the fetch list comes from the spec's own
`symbols`/`timeframes`/`data.source` via
`scripts/ci/backtest_job_inputs.py`, and the synced `manifest.json` is what
lets the spec's `data.manifest_sha` pin verify on a partial sync.

Integrated strategies also carry a native golden at
`strategies/<name>/reference/native_golden.json` (#479): the `runner.job`
spec (with `data.manifest_sha` injected at run time, never pinned in the
file), the `shared/ohlcv_slice.py` hash of the consumed window, and the
expected `trades`/`stats` produced by `run_job`. Regenerate with
`python -m scripts.generate_native_goldens --data-dir <ohlcv-data-root>
--reason "<why>"` (`--check` verifies without writing and needs no reason);
a regeneration is a deliberate re-baseline, the `--reason` text plus the
`trades_before`/`trades_after` counts are recorded in the golden under
`regenerated`, and the PR must state why the trades moved.

`tests/strategies/test_native_golden_entrypoints.py` (#556) reuses the same
golden slices as a differential: `runner.cli run` and a `runner.backtest_grid`
cell must produce exactly `run_job`'s trades and engine-stat values on every
golden. It runs in its own strict step of `ohlcv-data-tests` next to the golden
step and is covered by the same `--also-money-path` skip-report pattern; the
comparison logic lives in `tests/helpers/entrypoint_differential.py` and is
proven offline on a synthetic store by `tests/test_native_golden_entrypoints.py`.

Dataset correctness is pinned by *window*, not by file: the weekly pipeline
appends to the parquet files, so
`tests/strategies/ohlcv_slice_pins.json` stores a SHA-256 per exact
`(source, symbol, timeframe, start, end)` slice, computed by
`shared/ohlcv_slice.py::window_slice_hash`. The canonical form is the
`shared/ohlcv_store.py::read_frame` output (lowercase columns, UTC
timestamps, bid-side canonical OHLCV filled, inclusive date bounds) sorted
by timestamp with columns in lexicographic order, serialized to a canonical
byte string (`shared/ohlcv_slice.py` — fixed column order, temporal columns
as UTC int64 ns, numerics as canonical-NaN float64, strings length-prefixed;
no parquet/Arrow writer involved, so pandas/pyarrow version bumps cannot
move the hash) and hashed. Rows appended outside
the window cannot move the hash; any in-window change fails
`tests/strategies/test_ohlcv_slice_pins.py` with the pinned vs actual
hashes. Re-pin deliberately with `shared/ohlcv_slice.py::window_slice_hash`
and re-baseline the
affected test expectations in the same commit.

## Viewer integration

The FastAPI viewer uses these source names in `/api/data/download`:

- `dukascopy` -> `python -m data_tools.dukascopy update` against `DATA_DIR`
  without `--upload` (the in-repo pipeline; #488)
- `jforex` -> same pipeline command; the retired spelling is normalised to
  `dukascopy` at request time
- `dolthub` -> `python -m data_tools.dolthub_manager update`
- `yfinance` -> `python -m data_tools.downloaders.yfinance_dl`
  (`YFinanceDownloader`; CSV archives are additionally migrated via
  `data_tools/migrate_csv.py`)

The data pages and strategy/backtest runners ultimately consume normalized
parquet files plus `catalog.json`, not the raw source-specific formats.
