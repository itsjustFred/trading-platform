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

`--max-workers N` runs N cells at the same time. By default they are threads, which take
turns on one processor core, so a grid gets no faster. Add `--processes` to run the cells
in N worker processes instead (`runner/backtest_grid.py::_run_cells_in_processes`): rows
and artifacts are the same, each process needs about 5 seconds to start, and a cell whose
process dies runs again in the grid's own process. `--processes` cannot be combined with
`--subprocess`, which starts a new interpreter for every cell and leaves the data unpinned.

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
