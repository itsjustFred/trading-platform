# Backtest Grid Runner

## Überblick

Der Grid-Runner führt automatisierte Backtest-Matrizen für Strategien aus.

**Zwei Ebenen:**

- `runner/backtest_grid.py` — kanonische Grid-Execution-Engine: läuft eine Strategie über ein
  Symbol × Timeframe-Grid. Jede Zelle läuft über denselben Validierungs-, Statistik-, Risk-Sizing-
  und SQLite-Persistence-Pfad wie ein manueller Backtest.
- `runner/backtest_matrix.py` — Multi-Strategy-Orchestrierung/Aggregation über `backtest_grid`
  (alle Strategien, Matrix-CSVs, Daily-Equity-Export für Portfolio-Allocation).
  Hostet zusätzlich das Legacy-Schnell-Grid `run_strategy_grid` (einzelne Strategie,
  Ergebnis-Persistenz in SQLite via `GridRecord`).

## CLI Usage

```bash
# Grid-Run für eine Strategie (kanonische Engine)
# --strategy takes a file path; --symbols/--timeframes are comma-separated lists
python -m runner.backtest_grid --strategy strategies/example_sma/example_sma.py --symbols EURUSD,GBPUSD,USDJPY --timeframes 1h,4h,1d --start 2023-01-01 --end 2024-12-31

# Mit anderem Engine-Backend
python -m runner.backtest_grid --strategy strategies/my_strategy/my_strategy.py --symbols BTCUSDT,ETHUSDT --timeframes 1h,1d --start 2023-01-01 --end 2024-12-31 --engine native

# Alle Strategien über das Grid (Matrix-Runner)
python -m runner.backtest_matrix --symbols EURUSD,GBPUSD --timeframes 1h,4h

# With a rule set (#431): every cell applies it, and it is part of the cell identity
python -m runner.backtest_grid --strategy strategies/example_sma/example_sma.py --symbols EURUSD --timeframes 1h --rules '{"broker_volume": {"mode": "refuse"}}'
```

`--rules` takes the job spec's `rules` mapping as JSON. It applies on every
cell route (job spec, legacy, `--subprocess`), and an engine that cannot
apply it refuses the whole grid before any cell runs. See
`docs/backtest_job_spec.md` "Rule sets per entry point".
A ruled and a rule-free run into the same `--output-dir` write the same
artifact path per cell (`--resume` still recomputes correctly, because the
rules are part of the cell identity), so use a separate `--output-dir` per
rule set if you want to keep both results.

`python -m runner.cli grid` and `matrix` save one equity point per UTC day and
no indicator series; `--equity-resolution full` and `--keep-indicators` override
that. The stats are the same either way: the curve is reduced after they are
computed. `full` cannot restore bars that were gone before: when
`runner/daily_equity.py::attach_daily_equity` rejects the per-bar curve (for
example because it has a gap of more than four days), the run has a daily curve
only, and its stats come from that. `python -m runner.backtest_grid` has neither
flag and uses the defaults.
`--resume` leaves a reused artifact at the resolution it was saved with, except
that `full` reruns a cell that was saved daily.

### Several backtests at the same time

An advanced setting, off by default: it is faster, but leaves less of the machine to the live
daemon. With it, everything that runs several backtests spreads them over processes: the grid,
the matrix, job sets (`docs/backtest_job_spec.md`), a portfolio of job specs
(`docs/portfolio_optimizer.md`) and walk-forward folds (`docs/walk_forward.md`). They share
`runner/window_workers.py::RunPool`. A parameter search does it too (`docs/walk_forward.md`
"Worker processes").

- `--max-workers N` runs N backtests at the same time. The default 1 is off.
- `--max-workers auto` is one per processor core, and no more than the free memory has room
  for (2.5 GB each, `runner/window_workers.py::room_for_runs`).
- Results and files are the same for every N. Only the order of `strategy_summaries` in a
  matrix summary follows which strategy was finished first.
- N counts the process you started, which runs backtests too. The other N - 1 need about
  5 seconds to start, so a short grid loses nothing. They run with low priority (`nice 10`).
- A backtest whose process dies runs again in the process you started. When memory runs
  out, Linux ends the other N - 1 before the live daemon.
- The other processes write their service log lines (`shared/logging.py::get_logger`) to the
  terminal and the usual log files themselves. Everything else they log, the process you
  started logs for them.
- If platform code on disk changed since that process started, a warning is logged and it
  runs everything itself. This is checked when the other processes start. An edit during the
  run has no effect: every process keeps the code it has loaded.

Called from Python, `run_backtest_grid` and the others stay in one process unless told
otherwise (`max_workers`; the grid and the matrix also need `use_processes=True`, without it
they use threads). Cells that run in a `--subprocess` or are loaded from GitHub Actions use
threads, one at a time by default.

To run a grid or the matrix on GitHub Actions instead of this machine, see
`docs/backtest_job_spec.md` "Grids and the strategy matrix". For a grid over
parameter sets, see "Job sets" there.

## Output

- **SQLite Storage:** Ergebnisse werden in `backtests.db` (Tabelle `grid_results`) gespeichert
- **Heatmap-Daten:** Sharpe, CAGR, MaxDD, Win-Rate pro Kombination
- **Stats-Konvention:** Jede Zelle meldet die vollständigen kanonischen Stats,
  annualisiert mit der Asset-Klasse aus dem OHLCV-Manifest — siehe
  "Grid stats convention" in `docs/backtest_matrix.md`
- **CSV:** `grid_matrix.csv` pro Grid-Run; `matrix_matrix.csv` / `matrix_daily_equity.csv` im Matrix-Runner

## GridRecord Model

```python
class GridRecord(SQLModel, table=True):
    id: str  # Unique grid run ID
    strategy: str  # Strategy name
    created_at: str  # ISO timestamp
    symbols_json: list[str]  # Tested symbols
    timeframes_json: list[str]  # Tested timeframes
    results_json: dict[str, Any]  # {symbol: {timeframe: {metrics}}}
    engine: str  # Backtest engine used
```

## Tests

- `tests/test_backtest_grid.py` - Grid-Execution-Engine (Zellen, CLI-Kommandos, Risk-Konsistenz)
- `tests/test_backtest_matrix.py` - Matrix-Orchestrierung über mehrere Strategien
- `tests/test_grid_tester_sqlite.py` - SQLite-Persistenz der Grid-Ergebnisse
