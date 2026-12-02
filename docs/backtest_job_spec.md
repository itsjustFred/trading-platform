# Backtest job spec and `run_job` (#487)

One versioned file describes a backtest — or a *set* of single jobs — and one
entry point runs it, locally and in CI. This is the basis for running the
platform's backtests (single runs, optimization grids, portfolios) on GitHub
Actions (#470, #477).

Implementation: `runner/job.py` (`JobSpec`, `expand_jobs`, `run_job`,
`run_jobs`, `load_spec`, `manifest_sha256`, `verify_manifest_pin`).

## Spec schema (version 1)

```yaml
version: 1
strategy: intraday_volatility_breakout   # registry slug, folder convention, or .py path
engine: platform                          # platform | mt5
params: {lookback: 20}                    # mapping, or a LIST of mappings
symbols: [EURUSD, XAUUSD]
timeframes: [M15, H1]                     # platform, alias or file-token spellings
range: {from: 2022-01-01, to: 2025-12-31} # inclusive dates, from <= to
data: {source: dukascopy, manifest_sha: <64-hex sha256>}
fills: bid_ask                            # only accepted value
```

Optional execution fields (all default to the `runner.cli run` defaults):

| field | meaning |
| --- | --- |
| `initial_capital` | starting equity (default 100000) |
| `risk_per_trade_pct` | max loss per trade, fraction of equity |
| `max_position_exposure_pct` | per-position notional cap, fraction of equity |
| `max_leverage` | max notional/equity |
| `modeling_resolution` | intrabar modeling (`open_close` default; see `runner.engines.base::VALID_RESOLUTIONS`) |
| `fees` | `"zero"` or `{rate, flat_per_trade}` — the #84 mandatory cost declaration |
| `slippage`, `slippage_bps`, `slippage_default_bps` | the #130 fill-price model params |

Rules that are enforced at load (`JobSpec` validation, `extra="forbid"`):

- `version` must be `1`; unknown keys are rejected so typos fail loudly.
- `engine` accepts `platform` and `mt5`. `mt5` validates but `run_job`
  raises `NotImplementedError` pointing at #477 — only the platform engine
  (the registry's `native` adapter) runs today.
- `fills` accepts only `bid_ask`: canonical OHLC is the bid series and, on
  frames carrying usable `ask_*` columns, buys fill at ask and sells at bid
  (#472). The realized per-symbol `price_basis` is recorded in the result
  meta under `slippage.models`.
- `symbols`/`timeframes` are non-empty lists; entries are normalized
  (symbols uppercased, timeframes resolved to the execution vocabulary —
  `M15`→`15m`, `H1`→`1h`; store-only `mn1` is refused) and deduplicated.
- `data.source` + `data.manifest_sha` are **required**: the spec pins the
  exact `manifest.json` content it was written against. `manifest_sha` is
  the sha256 hex digest of the manifest file's bytes — compute it with
  `python -m runner.job manifest-sha --source dukascopy`. A mismatch fails
  loudly (`ManifestMismatchError`) before any engine work; there is no
  "unpinned" mode, because an optional hash silently loses the check that
  makes a CI run reproducible.
- `fees`/`slippage*` map onto the same engine params `runner.cli`'s fee and
  slippage flags produce; conflicting declarations (e.g. `slippage: none`
  with `slippage_bps`) are rejected at load.

## Expansion: spec → single jobs

`expand_jobs(spec)` (`runner/job.py::expand_jobs`) produces the job list:
params sets (outermost) × symbols × timeframes, deduplicated on
`(symbol, timeframe, params)`. Each returned spec has exactly one symbol,
one timeframe and one params mapping.

- `params` as a **list of mappings** is how optimization grids are
  expressed: every param set becomes its own job through the same
  `run_job` entry point — no optimizer rewiring needed (#487 notes this as
  the job-set mechanism; wiring the backend optimizer/portfolio to emit
  specs is follow-up work).
- A portfolio run is a *set of specs*: pass several spec files to the CLI
  (or a list to `run_jobs`); each expands and runs independently and the
  existing portfolio code consumes the per-job outputs later.
- An explicit `runs:` list (per-pair symbol/timeframe combos like
  `parity.yaml`) is a planned non-breaking extension — the matrix shape
  does not preclude it, but it is not built yet.

## `run_job(spec, out_dir)`

`runner/job.py::run_job` accepts any `JobSpec` but requires it to expand to
exactly one job (use `run_jobs`/`expand_jobs` for sets). It:

1. Rejects `engine: mt5` (`NotImplementedError`, #477).
2. Verifies `data.manifest_sha` against
   `<data_root>/ohlcv/<source>/manifest.json` and checks the pinned source
   actually declares the symbol/timeframe dataset.
3. Resolves `strategy` (registry slug → `strategies/<slug>/<slug>.py` →
   explicit `.py` path; `mt5`/`reference`/`_template`/`original_xlsx`
   auxiliary dirs are refused) and refuses `signal_processor` strategies,
   same as `runner.cli run`.
4. Runs the native engine through `runner.engines.registry::get_engine`
   with the same `BacktestConfig` fields and post-run meta contract as
   `runner.cli cmd_run` (`pnl_basis`, `slippage`, `risk_config`,
   `execution_context`, universe provenance, daily equity, canonical
   stats), then writes the output contract below.

`run_jobs(specs, out_dir)` expands every spec and runs each job;
`summary.json` at `out_dir` indexes the set.

## Output contract

Each job writes into `out_dir/<strategy>__<SYMBOL>__<TF_TOKEN>__<digest8>/`
(digest covers the full single-job spec, so different params/ranges never
collide):

- `trades.parquet` — one row per trade: `trade_id`, `symbol`, `direction`
  (`LONG`/`SHORT`), `entry_time`, `entry_price`, `quantity`, `exit_time`,
  `exit_price` (quantity-weighted mean of exit legs), `exit_count`, `pnl`
  (gross), `net_pnl`, `fees`, `exit_reason`, `holding_bars`. Timestamps are
  UTC. Partial exits collapse into the aggregate row; per-leg detail stays
  in `result.json`.
- `stats.json` — the canonical stats dict (`runner.stats::compute_stats`
  output merged over engine stats): `total_trades`, `winners`, `losers`,
  `win_rate`, `profit_factor`, `total_pnl` (net of fees), `avg_winner`,
  `avg_loser`, `max_drawdown_pct`, `sharpe_ratio`, `sortino_ratio`,
  `calmar_ratio`, `cagr`, `total_return`, `psr`, `p_value`, plus
  `undefined_metrics` naming anything unmeasurable.
- `result.json` — the full `BacktestResult` (`shared.models::BacktestResult`),
  including the mark-to-market equity curve, meta and `job_spec` echo.
- `job.json` — the resolved single-job spec that produced the directory.
- `summary.json` (output root only) — per-job directory, symbol, timeframe,
  engine, fills, trade count and stats for the whole set.

## CLI

```bash
python -m runner.job run --spec job.yaml --out DIR [--data-dir DIR]
                          [--strategies-dir DIR] [--spec job2.yaml ...]
python -m runner.job expand --spec job.yaml   # JSON list of single jobs
python -m runner.job manifest-sha --source dukascopy [--data-dir DIR]
```

`--spec` is repeatable: several specs form one job set (the portfolio
shape). `--data-dir` overrides the OHLCV root (default `DATA_DIR`); data is
read only through `shared.ohlcv_store` — nothing downloads.
