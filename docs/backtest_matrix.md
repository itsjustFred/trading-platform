# Backtest Matrix Runner

Run the symbol/timeframe backtest grid across every strategy in `strategies/`.

The matrix runner wraps the normal grid runner, so each strategy/cell uses the same validation, statistics, risk sizing, output JSON, and optional SQLite persistence as `runner.cli run` and `runner.cli grid`.

## Default universe

```text
Strategies: all importable market-data strategies under strategies/
Symbols:    XAUUSD, SP500, NAS100, EURUSD, USDJPY, OIL
Timeframes: 1m, 5m, 15m, 1h, 4h, 1d
Start:      2020-01-01
```

Strategies that cannot be imported because an optional dependency is missing are recorded in `skipped_strategies` instead of aborting the whole matrix.

## Download data

```bash
python -m data_tools.download_grid_market_data \
  --symbols XAUUSD,SP500,NAS100,EURUSD,USDJPY,OIL \
  --timeframes 1m,5m,15m,1h,4h,1d \
  --start 2020-01-01 \
  --workers 6
```

## Run the full strategy matrix

```bash
python -m runner.cli matrix \
  --engine native \
  --timeout-seconds 3600 \
  --skip-sqlite
```

Useful options:

- `--strategy STRATEGY` repeatable to limit the matrix to one or more strategy slugs/names/paths.
- `--symbols` and `--timeframes` override the default universe.
- `--start` / `--end` cap the backtest period.
- `--resume` rehydrates an existing cell JSON file, attaches daily equity/returns, recomputes stats, and skips rerunning the cell — but only when the cell's recorded **grid identity** still holds (see below). A cell that fails the check is recomputed, never reused.
- `--max-workers N` runs N cells of the whole matrix at the same time, in processes all strategies share. Default: 1, off; `auto`: as many as the machine has room for. See `docs/backtest_grid.md` "Several backtests at the same time".
- `--subprocess` runs each grid cell through `runner.cli run` for isolation.
- `--rules JSON` applies a #431 rule set (the job spec's `rules` mapping) to every strategy's cells; a strategy whose engine cannot apply it refuses the matrix before any cell runs. See `docs/backtest_job_spec.md` "Rule sets per entry point".
- `--equity-resolution {daily,full}` (default `daily`) sets how much of each cell's equity curve is saved; the stats are the same either way. `--keep-indicators` saves indicator series. `--resume` with `full` recomputes a cell whose curve was saved daily. See `docs/cross-engine-backtest-contract.md` "Reporting equity curve".
- `--skip-sqlite` is recommended for large matrices to avoid SQLite write contention.

To run the matrix on GitHub Actions, see `docs/backtest_job_spec.md` "Grids and
the strategy matrix".

## Queue runner

`scripts/matrix_queue_runner.py` works through the same strategy × symbol × timeframe grid one cell at a time and writes resumable state to `data/backtests/matrix_runner_v2/` (status JSON for a status page). `MATRIX_MAX_WORKERS` is its `--max-workers` (default 1). Its engine comes from `MATRIX_ENGINE` (default `native`). No shipped strategy is currently excluded: `entry_stop` stop-entry fills are honoured by the native engine since #525, so the dead-key set is empty; the exclusion machinery stays for future engine-unsupported signal keys. `atr*` sizing keys are not excluded: the native engine sizes risk from them exactly like the removed vectorbt adapter did.

## Grid stats convention

Every grid and matrix cell reports the full canonical stats
(`runner/stats.py::compute_stats_for_result`), whether it ran through
`run_job`, the legacy direct path or `--subprocess`. The asset class the OHLCV
manifest declares for the symbol (`runner/stats.py::book_asset_class`) sets the
calendar: Sharpe and Sortino annualise with 365 days for `crypto` and 252
otherwise (a broker schedule cached for a `crypto` symbol does not change
that), and the p-value is the one-sided t-test on the daily returns of that
calendar (not annualised). The symbol's name shape decides only when no
manifest class exists.

A single run follows the same convention. The native engine
records source and class of the dataset it reads in `meta.data.datasets`
(`runner/stats.py::datasets_meta`), so a `runner.cli run` that names no source
reports the numbers of the matching grid cell. Optimizer trials, walk-forward
folds and `scripts/regenerate_backtests.py` follow it too, including a broker
schedule cached for the symbol (`runner/stats.py::record_data_dir`). In a book of several symbols each
one keeps the calendar of its own dataset, and a day counts when any of them
trades. Older single-run artifacts without that record keep the old lookup until
they are run again.

- `.trades.json` cells carry the stats in `stats`.
- The single-strategy quick grids (`runner/grid_tester.py::run_strategy_grid`,
  `runner/backtest_matrix.py::run_strategy_grid`) carry them in each cell's
  `stats` key, next to the flat headline keys.

The convention is versioned (`runner/stats.py::STATS_CONVENTION_VERSION`) and
part of the grid identity below. Version 2 changed published Sharpe/Sortino/
p-value in two cases: symbols whose manifest class disagrees with their name
shape, and US equities from `shared/venue_calendar.py::US_EQUITY_SOURCES`, whose
returns are now counted on NYSE sessions instead of Monday to Friday. Grid results SQLite rows written before it keep their old numbers.

## Grid identity: when a cached cell may be reused

Every finished cell stamps its `.trades.json` with
`meta.data["grid_identity"]` (`runner/grid_identity.py`): the config it was
produced from (engine, strategy file bytes, imported repository modules, symbol, timeframe, resolved window,
capital, every risk/modelling knob, strategy parameters, data root) and the
`(mtime, size)` fingerprint of every parquet the cell could have read. Both
halves are hashed into one `fingerprint`.

`--resume` reuses a cell only when that recorded identity equals the identity
of the request as it stands now. It refuses — and recomputes — when:

- the artifact carries no identity, or one from another identity version
  (a legacy artifact promises nothing about what it was computed from);
- any config field differs, including a strategy file edited after the run and
  a risk knob the artifact schema cannot express;
- the strategy source could not be read. `runner.cli matrix` always passes the
  strategy's file; `runner.cli grid` takes `--strategy` as given, so pass the
  file path there, not the bare name;
- the rule set differs (#431): a ruled cell's config half carries its
  canonical `rules`, so a ruled and a rule-free run of the same cell never
  share a fingerprint. A rule-free cell carries no `rules` key, so its
  fingerprint is unchanged from before rules joined the identity;
- the underlying frame was re-downloaded or rewritten, even though not one
  artifact field changed;
- either data half could not be resolved (missing = unknown, and unknown is a
  refusal, never "unchanged");
- the cell was computed under another **accounting version**
  (`ACCOUNTING_VERSION` in `runner/grid_identity.py`, part of the config half):
  the same request, strategy and data can publish different PnL, equity and
  ratios after an accounting change. Cells written before the field existed
  carry no version and are therefore recomputed once on the next `--resume`.
  Bump the constant in any change that moves published numbers;
- the cell was computed under another **stats convention**
  (`STATS_CONVENTION_VERSION`, see above). The viewer refuses such artifacts
  too.

The identity also covers the repository modules the strategy imports, directly or
through another module (`runner/grid_identity.py::strategy_imports`, #848): path
relative to the repository and SHA256 of each. A change to `shared/bar_timing.py`
therefore recomputes the cells of every strategy that imports it, and the log names
the module. Three details:

- A strategy that imports no repository module has no such entry, so its older
  artifacts stay valid. Artifacts of importing strategies from before #848 carry no
  entry either and are recomputed once on the next `--resume`.
- When the imports cannot be resolved (a syntax error in a module, a relative import
  above the repository, a file beside the strategy imported by its bare name), the
  cell is always recomputed. The same holds for a cell during whose run the strategy
  file (#911) or an imported module changed: it is stored, but the next `--resume`
  recomputes it.
- Only `import` statements are seen. A module loaded with `importlib`, or a file the
  strategy finds through `__file__`, is not covered. Engine code is covered by the
  two versions above, not by its content. Use a fresh output directory after
  changing something the identity does not cover.

A cell whose identity could not be stamped is reported as **failed**, not
`ok`: an unstamped artifact is one the next `--resume` is obliged to throw away.

The viewer applies the same rule to what it serves.
`/api/backtests/matrix/summary` and `/api/grid/{id}` re-stat the data files each
served row names and answer **409** with the stale rows and the reason, instead
of presenting a ranking computed from data that no longer exists.

An older **accounting version** is not a refusal: the result stays open and is
marked (#887). Every row of `/api/backtests/matrix/summary` (`runs`) and
`/api/grid/{id}` (`rows`), and each side of `/api/backtests/compare` and
`/api/compare`, carries `accounting` with `status`, `version` and
`current_version`
(`runner/grid_identity.py::accounting_version_state`). `status` is

- `current` - the recorded version is exactly `ACCOUNTING_VERSION`;
- `older` - it is lower: shown as "older accounting version";
- `unknown` - no readable version is recorded, or one newer than this viewer
  knows: shown as "unknown accounting version". Single runs
  (`runner.cli run`) record no version, so a comparison shows them as unknown.

`accounting` is null for a row without a result (a failed cell). Such a row takes
no PSR, trade sample or rejected-signal count from the artifact an earlier run
left behind; for an overview file written before this rule, the viewer drops them,
and the strategy's PSR summary with them. The CSV
downloads carry no such column.

## Outputs

Outputs are written to `data/backtests/matrix_runner/` by default:

- `matrix_summary.json` — full run metadata, per-cell statuses, skipped strategies, and aggregate counts.
- `matrix_matrix.csv` — one row per strategy × symbol × timeframe cell with trades, PnL, return, Sharpe, CAGR, drawdown, win rate, and `daily_return_count`.
- `matrix_daily_equity.csv` — daily `equity` and `daily_return` for every successful cell, including cells a resumed run reused, intended for downstream portfolio allocation / BayesOpt.
- `*/grid_summary.json` and `*/grid_<strategy>_<symbol>_<timeframe>.trades.json` — per-strategy grid outputs in the same format as `runner.cli grid`.

A cell that `--resume` reuses has the status `skipped_existing`. Its stats enter
the bests and the trade total of the per-strategy overview like those of a new
cell (`runner/backtest_matrix.py::build_strategy_overview`); `ok_cells` and
`skipped_existing_cells` stay separate counts.

The Matrix page reads `frontend/public/matrix-grid-overview.json`. Build it from
a matrix output directory; without a `matrix_run_report.json` in it, every
strategy directory with a `grid_summary.json` counts as finished:

```bash
python scripts/generate_matrix_grid_overview.py --base <output dir> --out <file>
```

Without `--out` it writes into the checkout the script lives in.

The PSR column is the one stored in the cell's artifact. A cell whose artifact has
none shows "—"; it is not estimated from the trades (#282).

## Normal single backtests

`runner.cli run` and `runner.cli grid` now attach daily equity points and daily returns to every saved backtest JSON before computing stats. This means the same files can be consumed by the portfolio optimizer or external allocation code without reconstructing a daily series from sparse trade timestamps.
