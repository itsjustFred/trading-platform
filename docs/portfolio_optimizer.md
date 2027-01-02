# Portfolio Optimizer

## Überblick

Der Portfolio-Optimizer kombiniert mehrere Strategien zu einem Portfolio mit optimaler Gewichtung basierend auf Risk-Adjusted Returns.

**Ziel:** Maximierung des Sharpe Ratio unter Diversifikations- und Drawdown-Penalties.

## CLI Usage

```bash
# Portfolio-Optimierung mit bestimmten Backtest-IDs
python -m runner.portfolio_optimizer --backtest-ids bt_001 bt_002 bt_003

# Mit OOS-Split für Validierung
python -m runner.portfolio_optimizer --backtest-ids bt_001 bt_002 --train-months 12 --test-months 3
```

Hinweis: `--backtest-ids` nimmt eine oder mehrere IDs als getrennte Argumente entgegen.

## Job-Spec-Portfolio (#556)

Statt gespeicherter Backtest-IDs kann ein Portfolio auch als Job-Spec-Set
laufen — jeder Spec wird über `runner.job::run_jobs` ausgeführt und die
equity-Kurve aus dem persistierten `result.json` gelesen
(`runner/portfolio_optimizer.py::optimize_portfolio_job_specs`):

```bash
python -m runner.portfolio_optimizer \
  --spec portfolio_a.yaml --spec portfolio_b.yaml \
  --job-out data/job_runs/portfolio --data-dir data
```

`--spec` ist wiederholbar und mit `--backtest-ids` inkompatibel;
`--job-out` ist Pflicht. Für Strategien, die einen Basket in EINEM
Engine-Lauf handeln (z. B. Risk-Parity), setzt der Spec
`symbols_mode: together` — siehe `docs/backtest_job_spec.md`. Die
Gewichtung wird nach dem Job-Verzeichnisnamen
(`<strategy>__<SYMBOLS>__<TF>__<digest>`) gekennzeichnet; `job_out_dir`
und `job_directories` landen im Result-JSON. `--max-workers N` lässt N Jobs
gleichzeitig laufen (Standard: 1, also aus; `auto`: so viele, wie der Rechner verkraftet), siehe
`docs/backtest_grid.md` "Several backtests at the same time". Das Result-JSON trägt außerdem
`equity_window` mit den tatsächlich verwendeten `fit_*`/`oos_*`
Zeitstempeln — `train_months`/`test_months` teilen die gemeinsame Spanne
aller Curves (globaler erster/letzter Zeitstempel), nicht absolute
Datenfenster.

`rules.loss_breaker` wird abgelehnt, sobald das Set mehr als einen Job ergibt:
Jeder Job misst die Verlustgrenze an seiner eigenen Kurve gegen das volle
Startkapital, die Verluste mehrerer Jobs zusammen lösen sie nie aus. Ein
einzelner Job, auch ein `symbols_mode: together`-Basket, bleibt erlaubt.
Gespeicherte Backtests (`--backtest-ids`, Portfolio-Walk-Forward) werden aus
demselben Grund abgelehnt, wenn sie mit dieser Regel gelaufen sind
(`runner/portfolio_optimizer.py::_load_strategy_equity`). Dasselbe gilt für
Portfolios aus dem Viewer mit mehr als einer Komponente
(`viewer/routers/portfolios.py::create_portfolio`); bestehende bleiben
unverändert. Ein Lauf mit `enabled: false` zählt nicht. Sind die gespeicherten
Regeln unlesbar, wird der Lauf ebenfalls abgelehnt
(`shared/loss_breaker.py::run_used_loss_breaker`).

Die Einzelläufe der Specs können auch auf GitHub Actions laufen, die
Gewichtssuche nicht: Sie braucht die Equity-Kurve pro Bar, die im öffentlichen
Artefakt fehlt. Siehe `docs/backtest_job_spec.md` "Job sets".

## Datenquellen

- Der Optimizer liest Equity-Curves zuerst aus SQLite (`BacktestRecord.equity_curve`).
- Fallback: Legacy-JSON-Dateien unter `data/backtests/{backtest_id}.trades.json`.
- `--from-sqlite` ist aktuell kein separater CLI-Parameter; SQLite wird automatisch bevorzugt.

## Output

- **JSON Output:** Ergebnisse werden nach `DATA_DIR/optimizations/portfolio_*.json` geschrieben (default: `data/optimizations/`).
- **Metrics:** In-Sample Sharpe, OOS Sharpe bei `--test-months`, PSR-ready Korrelationsmatrix, Max Drawdown.
- **Sharpe-Definition (#282):** `sharpe`, `oos_sharpe` und das Optimierungsziel sind der Sharpe, den ein
  einzelner Backtest mit dieser Equity-Kurve hätte (`runner/stats.py::portfolio_return_convention`):
  Tagesrenditen, Stichproben-Standardabweichung, 365 Perioden pro Jahr, wenn alle Komponenten rund um
  die Uhr handeln, sonst 252. Intraday-Kurven werden zuerst auf Tage reduziert. In einem gemischten Buch
  zählt ein Tag, sobald eine Komponente handelt; die Kurve enthält aber nur die gemeinsamen Zeitpunkte,
  das Wochenende von Krypto + Aktien zählt also als zwei Tage ohne Bewegung.
  `null` bedeutet: nicht definiert (konstante Renditen).
- **Alte Ergebnisse:** Eine Datei ohne `stats_convention_version` wurde mit der gemessenen Punktdichte
  annualisiert (#353). Ihr Sharpe ist mit neuen nicht vergleichbar und wird nicht umgerechnet.
- **API:** Viewer-Endpunkte können die JSON-Dateien bzw. persistierte Backtest/Grid-Daten weiterverarbeiten.

## OOS Validation

Der Optimizer unterstützt Out-of-Sample Validierung:

- `test_months`: Anzahl der Monate für den Test/OOS-Bereich vom Ende der Equity-Curve aus.
- `train_months`: Für zukünftige Walk-Forward-Implementierung vorgesehen; die aktuelle Split-Funktion nutzt primär `test_months`.

Die Funktion `_split_equity_curves_by_time` splittet Equity-Kurven für OOS-Berechnung.

## Constraints

- Drawdown wird über eine Penalty-Funktion im Optuna-Ziel berücksichtigt.
- Min-Sharpe-/Max-Weight-Constraints können im Optimierungsziel ergänzt werden; die aktuelle CLI bietet noch keine harten Constraint-Flags.

## Tests

- `tests/test_portfolio_optimizer_oos.py` - 20 Tests für OOS-Validierungs-Workflow
- Enthält Tests für: Equity-Point-Erstellung, Zeitfenster-Split, Korrelationsmatrix, Portfolio-Sharpe-Berechnung