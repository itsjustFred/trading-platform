# Architecture

Map of the top-level packages. Detail lives in the linked docs; decisions in
`docs/adr/`.

## Packages

- `runner/` — backtesting. `runner/engine.py` + `runner/engine_pkg/` is the
  native event-based engine (`TradeEngine`); `runner/engines/` holds the
  engine adapters (`native_adapter.py` is the single strategy engine going
  per the native-single-strategy-engine ADR / #318 and #484; `pynecore`, `lean` and
  `signal_replay` adapters are frozen). Also the CLI (`cli.py`), grid/matrix
  runners, optimizer, walk-forward and `stats.py`. Contracts:
  `docs/cross-engine-backtest-contract.md`, `docs/sizing-semantics.md`,
  `docs/cleanup-16d1-money-path-semantics.md`.
- `shared/` — canonical models (`models.py`), SQLite persistence split by
  owner: engine/session/migrations and the store ORM tables in `db/`
  (`db/core.py`, `db/models.py`), backtest/portfolio/grid storage in
  `backtest_store.py`, background-task/evidence storage in `tasks_store.py`,
  live/service ORM tables in `db/live_models.py`, service storage in
  `services_store.py`; constants (`DATA_DIR`, timeframes), money/fill-key/
  lot-grid helpers, logging, Sentry, indicators. The live ledger, control
  state, deployments and accounts live under `live_runner/`
  (`ledger/store.py`, `control_state.py`, `deployments_store.py`,
  `accounts_store.py`).
  Largest and most depended-on package.
- `data_tools/` — OHLCV data: `catalog_builder.py`, `validate.py`,
  `resample.py`, `auto_download.py`, `dolthub_manager.py`,
  `session_model.py`, `downloaders/`. Layout: `docs/DATA_SOURCES.md`.
- `risk/` — position sizing and risk gating (`engine.py`, `live.py`,
  `models.py`, `config.py`) shared by backtest and live paths.
- `live_runner/` — live trading: `daemon.py`, the shutdown/supervision
  lifecycle in `daemon_supervisor.py`, broker adapters
  (`alpaca_adapter.py`, `ctrader_adapter.py`, `base_adapter.py`), the
  per-broker adapter factories (`brokers/`; the static facts live in
  `shared/broker_facts.py`),
  reconciliation/kill-switch/loss-breaker, `signal_sources/`, preflight.
  Semantics: `docs/live-risk-consistency.md`; ops:
  `docs/live-deploy-runbook.md`, `docs/live-go-live-checklist.md`.
- `viewer/` — FastAPI backend (`main.py` app/bootstrap + `core.py`, with
  `routers/` APIRouter modules per URL area, shared helpers in
  `http_helpers.py`, and focused modules such as `live_stats.py`,
  `live_control.py`, `state.py`, `utils.py` and `tasks/`) serving the API,
  WebSocket task/live streams, and the built frontend.
- `frontend/` — React + TypeScript + Vite SPA (`src/`).
- `validation/` — imports external backtest reports (MT5 HTML,
  QuantConnect) into `ValidationReference` and compares them against
  `BacktestResult` (`importers/`, `comparison/`, `risk/`, `stats/`,
  `readiness/`). Schemas: `docs/mt5_html_report.md`.
- `signal_bots/` — Discord signal processors (`ramjet/`, `rocketfuel/`,
  `nitro/`). See `docs/signal_bots.md`.
- `scheduler/` — APScheduler jobs (`scheduler.py`, `jobs/`).
- `strategies/` — strategy implementations; data for the runner, discovered
  via `shared/strategy_registry.py` (see "Strategy layout" below).
- `scripts/` — ops one-offs (no package). `tests/` — pytest suite.
  `docs/` — this documentation.

## End-to-end flow

```text
strategy source -> runner/cli.py -> engine adapter -> shared.models.BacktestResult
    -> $DATA_DIR/backtests.db -> viewer/routers/ + viewer/http_helpers.py -> frontend/src/api/client.ts -> React pages
```

Live signals flow the other direction: `signal_bots/`/`live_runner/signal_sources/`
-> `live_runner/daemon.py` -> broker adapter -> ledger in `live_runner/ledger/store.py`.

## Strategy layout

```text
strategies/<slug>/<slug>.py   (+ optional README.md, helper context files)
```

The folder name is the stable slug; backtests store it in `meta.strategies`.
Helper context files beside the main module may only import a fixed whitelist
(`pandas`, `numpy`, `math`, `statistics`, `decimal`, `datetime`, `typing`,
`collections`, `itertools`, `functools`, `dataclasses`, `__future__`) and
define `build_trade_context` / `build_drawings` — they are compiled inside the
runner process, so the whitelist in
`runner/engines/pynecore_adapter.py` (`HELPER_ALLOWED_IMPORT_ROOTS`) is a
security gate, not a style rule.
LLM-generated strategy code is untrusted until a human approves it: drafts are
statically screened (`runner/codegen_safety.py`), marked, and only runnable
after a SHA256-bound approval (`runner/approval_gate.py`,
`POST /api/strategies/{file}/approve`) — any change to the file after approval
invalidates it. Loaders go through
`runner/approval_gate.py::execute_strategy_module`: the file is read once, that
snapshot is screened and hashed, and the same bytes are compiled in memory, so
neither a swap after the check nor a `__pycache__` entry can change the code that
runs. The native engine and the live runner take the `STRATEGY_META` parameter
defaults from that snapshot too. Parameters a caller resolved earlier (CLI, job
spec) are inputs of the run: they are recorded with it, the approval does not
cover them.
The module is registered in `sys.modules` under a name that is unique per file.
(The external `lean` CLI reads the path itself and is not covered; the `pyne`
CLI gets a copy written from the checked bytes.) Any new execution route for generated
strategy files MUST call `runner.approval_gate.require_generated_strategy_approval`
(or `runner.auto_agent.run_validated_backtest`) before importing or executing
the module. Engine adapters and grid entry points re-check the approval as a
second layer (`require_generated_strategy_approval` in each adapter and
`runner/backtest_grid.py`), which also re-runs the `codegen_safety` source
screening — defence in depth; the auto-agent validation route runs the approved
backtest in a subprocess with an allowlisted environment
(`runner/agent_process.build_backtest_child_env` — no API keys) and a
wall-clock timeout.

## Conventions worth knowing

- Sizing semantics (`max_position_exposure_pct`, `risk_per_trade_pct`,
  `max_total_exposure`): `docs/sizing-semantics.md`.
- Money-path decision records: `docs/cleanup-16d1-money-path-semantics.md`.
- Reference-parity fixtures spec: `docs/reports/parity-reference-libraries.md`.
- Grid/matrix backtest docs: `docs/backtest_grid.md`, `docs/backtest_matrix.md`.
- Versioned backtest job specs and the shared `run_job` entry point:
  `docs/backtest_job_spec.md` (`runner/job.py`). Every backtest-path engine
  `BacktestConfig` is built through the one request→config builder,
  `runner/run_request.py` (`EngineRunRequest`), shared by `run_job`, the
  CLI/grid/matrix/walk-forward/optimizer runners, the `scripts/`
  backtest utilities and the live runner's signal-evaluation config in
  `live_runner/internal_strategy_runner.py` (#556) — the last configures the
  live `TradeEngine` rather than a backtest run, but resolves through the same
  builder. Optimizer and walk-forward window runs also express each window as
  a single-job spec and build their config through the same
  `runner/job.py::job_engine_request` (`runner/job_trials.py`), falling back
  to the legacy request with a recorded reason.
- Frontend↔backend contract: `frontend/src/api/client.ts` and `types.ts` mirror
  `viewer/routers/` + `viewer/http_helpers.py`/`viewer/core.py` — keep them
  in sync when fields change.
- `trading-frontend.service` serves the built `frontend/dist` bundle, not the
  source tree: rebuild (`npm run build` in `frontend/`) on every deploy that
  touches `frontend/` (#514).
- Test sandbox and OHLCV-gated strategy tests: see `AGENTS.md`.

## Optimization and walk-forward invariants

- Portfolio optimization normalizes each equity curve to its first observation
  before correlation, weighting and OOS metrics (`_normalize_equity_matrix` in
  `runner/portfolio_optimizer.py`); persisted portfolio artifacts carry a UUID
  suffix so same-second runs cannot collide.
- Walk-forward steps default to the test-window length; custom step, purge or
  embargo windows require explicit `start`/`end` boundaries so OOS folds
  cannot overlap silently (`runner/walkforward.py` raises otherwise).
- The optimizer's three-way split, embargo and result-payload contract:
  `docs/walk_forward.md`. Its `diagnostics` block (plateau, selection-bias,
  survivorship) never changes which trial wins — it reports how much the
  selection should be trusted.

## Metrics and chart semantics

- `runner/stats.py` keeps max drawdown as a decimal fraction;
  `/api/backtest/<id>/stats` converts it to percentage points for the UI.
- p-value is a one-sided t-test on daily returns against zero.
- The backtest equity endpoint normalizes timestamps, sorts points and
  collapses duplicate timestamps before charting.
