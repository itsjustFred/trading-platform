# Backtest job spec and `run_job` (#487)

One versioned file describes a backtest — or a *set* of single jobs — and one
entry point runs it, locally and in CI. This is the basis for running the
platform's backtests (single runs, optimization grids, portfolios) on GitHub
Actions (#470, #477).

Implementation: `runner/job.py` (`JobSpec`, `expand_jobs`, `run_job`,
`run_jobs`, `load_spec`, `manifest_sha256`, `verify_manifest_pin`).

Every engine `BacktestConfig` — this entry point's, the legacy callers'
(`runner.cli run`, the grid/matrix/walk-forward/optimizer cell runners) and
the `scripts/` backtest utilities (`engine_equivalence`,
`regenerate_backtests`, `overnight_strategy_discovery`,
`intraday_volatility_breakout_audit/run_native_window`) — is
built through the one shared request→config builder,
`runner/run_request.py` (`EngineRunRequest`, `build_backtest_config`,
`build_engine_run`), so "spec/request → engine config" has a single
definition (#556). The optimizer and walk-forward window runs express each
window as a single-job spec and build their config through the same
spec→request function as `run_job` (`runner/job.py::job_engine_request`) —
see "Optimizer and walk-forward windows" below. Routing the remaining entry
points onto actual job sets (`expand_jobs`) is follow-up work.

## Spec schema (version 1)

```yaml
version: 1
strategy: intraday_volatility_breakout   # registered strategy only (see below)
engine: platform                          # platform | mt5
params: {lookback: 20}                    # mapping, or a LIST of mappings
symbols: [EURUSD, XAUUSD]
# omit symbols_mode or set "expand" → matrix default (one job per symbol);
# "together" → all symbols inside ONE job (portfolio strategies, #556).
# "expand" normalizes to None and stays out of the canonical payload, so
# existing job digests remain stable.
timeframes: [M15, H1]                     # platform, alias or file-token spellings
range: {from: 2022-01-01, to: 2025-12-31} # inclusive bounds, from <= to
data: {source: dukascopy, manifest_sha: <64-hex sha256>}
fills: bid_ask                            # only accepted value
```

Optional execution fields (all default to the `runner.cli run` defaults):

| field | meaning |
| --- | --- |
| `initial_capital` | starting equity (default 100000) |
| `risk_per_trade_pct` | max loss per trade, fraction of equity |
| `max_position_exposure_pct` | per-position notional cap, fraction of equity — one position's notional may reach equity × value (values > 1 are leverage, bounded by `max_leverage`); it is NOT a cap on total open risk — the aggregate open-risk ceiling is the separate `RiskConfig.max_total_exposure` (`docs/sizing-semantics.md`) |
| `max_leverage` | max notional/equity |
| `modeling_resolution` | intrabar modeling (`open_close` default; see `runner.engines.base::VALID_RESOLUTIONS`) |
| `signal_exit_fill` | `next_open` (default on native) or `close` — the #153/#208 signal-exit fill convention; unset resolves to the engine's declared default via the shared builder |
| `allow_fallback_stop` | risk-engine guard passthrough (`true` default when unset) |
| `reject_missing_stop` | risk-engine guard passthrough (`false` default when unset) |
| `require_explicit_column_roles` | column-role guard passthrough (`false` default when unset) |
| `fixed_risk_max_total_exposure` | open-risk ceiling for fixed-risk sizing (fraction of equity); refused on any multi-symbol run |
| `fixed_risk_max_positions` | max concurrent positions for fixed-risk sizing; same multi-symbol refusal |
| `fees` | `"zero"` or `{rate, flat_per_trade}` — the #84 mandatory cost declaration |
| `slippage`, `slippage_bps`, `slippage_default_bps` | the #130 fill-price model params |
| `rules` | optional rule-set section — see "Rule sets" below (#431) |
| `warmup_start` | optional ISO date before `range.from` that extends the loaded data window for indicator warmup; trading is still gated to `range.from`..`range.to` (same contract as `runner.cli --warmup-start`) |

Rules that are enforced at load (`JobSpec` validation, `extra="forbid"`):

- `version` must be `1`; unknown keys are rejected so typos fail loudly.
- `engine` accepts `platform` and `mt5`. `mt5` validates but `run_job`
  raises `NotImplementedError` pointing at #477 — only the platform engine
  (the registry's `native` adapter) runs today.
- `fills` accepts only `bid_ask`, and `run_job` **enforces** it: canonical
  OHLC is the bid series and buys fill at ask / sells at bid (#472), which
  is only true on a two-sided frame. Before the engine runs, `run_job`
  loads the job's frame through the same store path the engine uses and
  refuses loudly (`JobSpecError`) when it carries no usable `ask_*` quote
  columns — a single-price feed can never produce `bid_ask`-labelled
  output. The realized per-symbol `price_basis` is recorded in the result
  meta under `slippage.models` and copied into `stats.json` as
  `price_basis`.
- `range.from`/`range.to` accept either a whole date (`2024-01-01`) or an
  ISO-8601 UTC datetime (`2024-01-01T13:30:00Z` or `+00:00`; a space
  separator is also accepted) for sub-day windows — the shape the
  optimizer/walk-forward train/test slices need
  (#556). Date bounds are exactly `YYYY-MM-DD`: compact (`20240101`),
  ISO-week and padded spellings are refused. Datetimes must carry an
  explicit UTC designator: naive datetimes and non-UTC offsets are refused
  at load. A date bound keeps its exact historical meaning (a date `to`
  covers its whole day, end-of-day inclusive), its serialised form and its
  job hash; a datetime bound is exact — a midnight datetime is an instant,
  not a whole day, so write `YYYY-MM-DD` when the intent is a full day.
  Bars are selected by their open `timestamp` within the inclusive window —
  the same convention dates already use — so a datetime `to` of
  `15:00:00Z` on H1 includes the bar that OPENS at 15:00 (it covers
  15:00–16:00) and excludes the 16:00 bar. When `modeling_resolution`
  loads a finer intrabar frame, that last base bar's sub-bars are loaded
  through the bar's close rather than stopping at the `to` instant. Mixed
  date/datetime bounds are allowed and ordered by instant; a window
  that resolves to a single instant is refused (`attach_daily_equity`
  needs a non-empty span). `warmup_start` stays a whole ISO date.
- `symbols`/`timeframes` are non-empty lists; entries are normalized
  (symbols uppercased, timeframes resolved to the execution vocabulary —
  `M15`→`15m`, `H1`→`1h`; store-only `mn1` is refused) and deduplicated.
  With `symbols_mode: together` the basket is additionally **sorted**, so
  `[B, A]` and `[A, B]` are the same job (same dedupe key and output
  digest).
- `symbols_mode: together` with **more than one symbol refuses**
  `fixed_risk_max_total_exposure`/`fixed_risk_max_positions`: each symbol
  runs its own engine and `RiskEngine`, and the shared-equity replay
  re-scales quantities without re-imposing an aggregate cap, so the
  declared ceiling would apply per symbol rather than to the basket. Use
  expand mode or drop the caps until an account-level cap exists (#556).
  The same refusal is enforced for **every** multi-symbol run at the
  shared request→config builder (`runner.run_request::build_backtest_config`),
  so `runner.cli run --symbols A B` and any other entry point that carries
  the caps refuses them the same way before the engine runs; a single
  symbol keeps accepting them. `max_leverage` and
  `max_position_exposure_pct` are not refused but are
  likewise enforced **per symbol** in a together basket, not across it
  (see `docs/sizing-semantics.md`, "Per symbol, not per account").
- `rules.loss_breaker` with **more than one symbol needs
  `symbols_mode: together`**: an expand-mode spec is refused, because its
  one-symbol jobs would each measure the breaker against the full
  `initial_capital` and under-trip once combined into a portfolio. A
  `together` job gets the account scope on the shared-equity replay (see
  "Account scope on multi-symbol runs" below).
- `strategy` must resolve to a **registered strategy under `strategies/`**:
  a registry slug/alias or the `strategies/<slug>/<slug>.py` folder
  convention. Arbitrary `.py` paths are refused — spec content must never
  name code outside the strategy tree. `mt5`/`reference`/`_template`/
  `original_xlsx` auxiliary dirs are refused, and `signal_processor`
  strategies are refused at run time, same as `runner.cli run`.
- `data.source` + `data.manifest_sha` are **required**: the spec pins the
  exact `manifest.json` content it was written against. `manifest_sha` is
  the sha256 hex digest of the manifest file's bytes — compute it with
  `python -m runner.job manifest-sha --source dukascopy`. The manifest
  records rows, first/last timestamps and columns per file, so the pin
  covers the whole source's declared shape (any dataset addition, removal
  or re-declaration anywhere in the source changes the hash — a refresh of
  an unrelated symbol invalidates every spec pinned to that source) but
  NOT file contents: an in-place rewrite keeping rows, bounds and columns
  identical passes the pin. A mismatch fails loudly
  (`ManifestMismatchError`) before any engine work; there is no
  "unpinned" mode, because an optional hash silently loses the check that
  makes a CI run reproducible. `run_job` additionally refuses when the
  dataset `find_dataset` selects is not under the named source (the
  `data_source` filter also matches asset class/region), so the pin can
  never be sidestepped onto unpinned data.
- `fees`/`slippage*` map onto the same engine params `runner.cli`'s fee and
  slippage flags produce; conflicting declarations (e.g. `slippage: none`
  with `slippage_bps`) are rejected at load. Like the CLI flags, a declared
  cost model is laid over strategy `STRATEGY_META.parameters` defaults, so
  a strategy parameter can never silently override the spec's cost
  declaration (spec wins).

## Rule sets (`rules`)

`rules` is an optional mapping on the spec — and on `EngineRunRequest` /
`BacktestConfig` — that switches on maintainer-decided run rules without
changing the engine's defaults — the shape #431 chose for live-parity and
later prop-firm rules. Every backtest entry point that builds an engine
config carries it (see "Rule sets per entry point" below). The model
is `runner/engines/rules.py::BacktestRuleSet`; unknown rule names and
unknown keys are rejected at load, same as every other spec field.

```yaml
rules:
  broker_volume:
    mode: refuse            # refuse | round_up
    min_volume: 0.01        # optional override (default: instrument spec)
    volume_step: 0.01       # optional override (default: instrument spec)
  loss_breaker:
    enabled: true           # default true; false observes but never refuses
    daily_loss_fraction: 0.05    # live default
    max_drawdown_fraction: 0.20  # live default
    flatten_on_trip: false       # prop-firm extension, no live equivalent
```

`broker_volume` governs how the engine treats
a risk-sized volume against the broker's volume grid:

- `refuse` is **live parity**: the sized volume is floored onto the
  volume step and an entry whose volume is below the minimum is
  **skipped, not traded** — never rounded up. Live floors broker volume
  units with its own `_floor_to_volume_step` inside
  `live_runner/ctrader_adapter.py::_resolve_order_volume`; the parity is
  the floor-then-refuse rule (the *backtest* engine floors the share
  quantity with `shared.lot_grid::floor_qty_to_step`), not the same
  function. Each
  refusal is counted and reported as
  `broker_volume_refusals` in `stats.json` / `result.stats`
  (`runner/engines/contract.py::BROKER_VOLUME_REFUSALS_KEY`, summed
  across symbols by `runner/engines/native_adapter.py`).
- `round_up` reproduces the legacy raise-to-minimum semantics — the
  `max(shares, min_lot)` raise every fixed-risk run applies today (the
  pct path never had that raise; under a rule `round_up` raises there
  too — see `docs/sizing-semantics.md`).

The minimum and step resolve per symbol, in order: the rule's explicit
`min_volume`/`volume_step` overrides → the MT5-verified instrument spec
table in `runner/engines/rules.py::instrument_volume_spec` (exact symbol
match only — today `EURUSD`, `USATECH.IDX`, `USA500.IDX`, values from the
Dukascopy-demo MT5 tester specs) → the strategy's own
`min_lot`/`lot_step` sizing parameters. There is deliberately NO
asset-class fallback: an unverified "typical" grid would fake live
parity, so every other symbol needs explicit overrides or strategy lot
parameters. The spec table is also **lot-denominated only**: its values
are lots under the MT5 tick convention, which the engine's fixed-risk
branch produces only when `fixed_risk_amount` is configured AND the
declared `tick_value`/`tick_size` pair yields
`tick_value / tick_size == units_per_lot` (the symbol's contract size —
`100000` for EURUSD, `1.0` for the index CFDs; see
`runner/engines/rules.py::InstrumentVolumeSpec`). The pct path — and any
run on the quantity-units bridge (`tick_size == tick_value == point`,
`tools/mt5_ci/contract_specs.py`) or the default `1.0/1.0` pair — sizes
in base units, where a 0.01-lot minimum would enforce nothing, so the
table is suppressed and the run must carry explicit overrides or
strategy lot parameters instead. On a lot-denominated run the pct path
still applies the rule with the grid converted to base units by the
same `tick_value / tick_size` factor (published as
`pct_min_volume`/`pct_volume_step` in the result meta alongside the
lot-denominated grid). `mode: "round_up"` additionally requires
`min_volume` to be a whole multiple of `volume_step` — it books the
minimum itself as a quantity, so an off-grid minimum would publish a
volume the broker's grid cannot express (`refuse` only compares
`volume < min` and is exempt).
A rule that resolves only one of the two — or neither — is a
configuration error raised at engine construction: live always has the
pair, and a minimum without a step could book off-grid sizes live
would floor. A ruled request on an engine
that cannot apply rules (anything but `native` today) is refused by the
shared config builder rather than silently ignored. The strategy's
`max_lot` ceiling is still applied, but floored on the rule's grid — a
`max_lot` below `volume_step` floors to 0 and the engine warns at
startup.

Only a real sub-minimum volume is refused and counted — the same
post-cap check runs on both the fixed-risk and pct sizing paths: a
positive post-cap size below the minimum, or a positive
risk-accepted size the broker grid floored to 0. A RiskEngine rejection (`missing_stop`,
`max_positions`, …) returns before the rule runs — `round_up` cannot
resurrect it at the minimum and `refuse` does not count it — and a zero
produced by the leverage/free-margin clamp is a margin rejection, not a
broker-volume refusal. Every order's creation-time size is only an
estimate priced at the signal bar's close — MARKET and pending orders
are all re-sized at the fill price: the rule does not apply to the
estimate, and binds at the fill re-size instead — so an estimate that
would have been refused can no longer skip order creation. A fill-time
refusal on a pending entry is counted **twice by design**: once in
`broker_volume_refusals` and once in `pending_entry_orders.skipped` (the
fill produced no trade); a MARKET fill-time drop is logged but not in
the pending-entry stats. The
resolved grid and its per-field provenance are published on
`result.meta.data["rules"]["broker_volume"][symbol]` so two ruled runs
are comparable from the result alone. When the run is not
lot-denominated (`tick_value / tick_size` absent or equal to 1 — the
quantity-units bridge) on a symbol whose lot differs from one base
unit, the resolved grid applies verbatim in base units on every sizing
path: the engine warns at startup and the meta entry carries
`"unit_ambiguous": true`, because lot-convention values (e.g. a 0.01
minimum) then enforce far less than the broker minimum while still
claiming the broker grid. The warning is expected noise when
base-unit overrides are deliberate — it fires on the unit convention,
not on the values' provenance. Every ruled position also carries
the applied grid on `trade.meta["broker_volume"]` (in the quantity's own
unit): on a multi-symbol run the shared-equity replay re-scales
percent-sized quantities by the running portfolio equity — a raw ratio
that can land off the broker grid. It starts from the size before the
fill-time floor (`trade.meta["unfloored_quantity"]`) and floors the
re-scaled volume onto the stamped grid once. A `refuse`-mode trade that lands below the minimum
after the re-scale is dropped (the broker never would have booked it —
a non-positive re-scale on negative shared equity drops too) and counted
on `meta.data["shared_equity"]["broker_volume_dropped"]` and, for
multi-symbol ruled runs, `stats["broker_volume_dropped"]` — these drops
are NOT in `broker_volume_refusals`, which only counts sizing-time
refusals; `round_up` lifts a sub-minimum re-scaled volume to the minimum
like the sizing path's pre-cap raise.

`loss_breaker` replays the live loss breaker
(`live_runner/loss_breaker.py`, state machine in
`shared/loss_breaker.py`) inside the run. The engine observes its
mark-to-market equity — the same equity the equity curve reports —
twice per bar on the bar-close mark (once after the bar's fills and
fill-bar stop check, before new entries are decided, and once at the
close), and applies live's two breakers:

- `daily_loss_fraction` (default `0.05`): equity down this fraction of
  the start-of-day equity. "Start of day" is the last equity observed
  before the UTC day boundary; the first observation of the new day
  re-bases to it and clears the daily latch.
- `max_drawdown_fraction` (default `0.20`): equity down this fraction
  from the peak equity ever observed. The latch never resets inside a
  run — live clears it only via the operator `reset-drawdown` command,
  which a backtest has no equivalent of.

A breach refuses NEW entries only — exits are never blocked; on a NEW
latch every pending entry order still resting is cancelled — live now
cancels resting pending entries on a breaker trip and on PAUSED — while
positions stay open. Because the
observation runs after the bar's fills, an order that triggered on the
trip bar keeps its fill — live's fills likewise precede the poll that
trips — and only what is still resting afterwards is dropped. Breach
latches,
refusals and the resolved limits are reported as `loss_breaker_trips` /
`loss_breaker_refused_entries` in `stats.json` / `result.stats`
(`runner/engines/contract.py` keys, published only when the rule is
configured) and
`result.meta.data["rules"]["loss_breaker"][symbol]`, published only when
the rule is configured — including `enabled: false`, which observes the
equity series but never refuses (live always observes its account scope
even when the breaker is disabled).

### Account scope on multi-symbol runs (#603)

Live gates an entry when EITHER scope breaches — the account scope
(`account:<id>`, broker account equity including unrealized) or the
deployment scope (one strategy's P&L across all its symbols). A
multi-symbol backtest is ONE deployment on one account, so both scopes
measure the same portfolio curve. A multi-symbol `BacktestConfig` run
through `NativeAdapter` therefore gates on that curve only: the adapter
evaluates the account scope on the shared-equity replay, and each
symbol's engine does NOT gate on its own per-symbol series — one
symbol's loss that another symbol offsets trips neither live scope
(#634 B1). The account curve is the same portfolio mark-to-market
curve the run's reporting equity uses, replayed through the same
`shared/loss_breaker.py` state machine
(`runner/engines/account_loss_breaker.py::build_account_loss_breaker_schedule`).

The account equity only exists once every symbol's trades are known, so
the adapter iterates engine passes: a probe pass runs ungated, the
shared-equity replay builds the account schedule, and the engines re-run
with that gate injected until the gate's decisions on the run's own bar
timelines reproduce themselves (a fixed point). The iteration is causal,
so consecutive passes agree for strictly longer each pass
(`runner/engines/account_loss_breaker.py::first_gating_divergence`) —
nothing a gate decision at bar T causes is observed at T: an allowed
entry fills at T+1 at the earliest, and a `flatten_on_trip` close runs
at the END of bar T — after the bar's own signal/level exits, so it never
replaces one — judged on the pre-flatten mark, its costs (like the
end-of-data close's) observed just after T
(`runner/engines/account_loss_breaker.py::_post_flatten_exit_legs`) and
credited to shared equity only after every entry filled at T's open
(`runner/engines/_shared.py::POST_OBSERVATION_EXIT_REASONS`), so it
cannot re-size them; the
pass count grows with the number of latches that move later trades (a
month of frequent daily latches can take six or more passes). A pass
whose divergence from the previous one does not move later is a hard
error, not a last-pass fallback: there is no self-consistent result to
report. A probe whose schedule never refuses and never latches is
already the fixed point and costs no second pass. On each bar an engine maps to the
freshest account observation at or before it — live's gate reads the
latest equity, never a future one — and a new account latch cancels that
symbol's resting pending entries and, under `flatten_on_trip`, closes
its positions at the end of that symbol's first bar at/after the latch
(after the bar's own exits). The entry gate on that bar already refuses.

The account scope publishes under the same rule name at
`result.meta.data["rules"]["loss_breaker"]["account"]` (resolved limits,
`flatten_on_trip`, `trips`) next to the per-symbol entries, which carry
`scope: "account"` (their limits are evaluated on the account curve
only). `loss_breaker_trips` in `result.stats` is the account scope's
latch count, counted ONCE — the scope is account-wide, so counting it
per engine would multiply by the symbol count.
`loss_breaker_refused_entries` sums the account gate's refused entry
attempts across all symbols. Single-symbol runs keep the per-engine path
only: there the engine's own curve IS the account curve.

On a `JobSpec`, `symbols_mode: together` keeps the basket in ONE
multi-symbol run, so a ruled `together` job gets the account scope above.
An expand-mode spec with more than one symbol and `rules.loss_breaker` is
refused (`runner/job.py::JobSpec._loss_breaker_needs_one_account`, message
`runner/engines/contract.py::LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE`):
its one-symbol jobs would each measure the breaker against the full
`initial_capital`, and a portfolio built from them
(`runner/portfolio_optimizer.py::optimize_portfolio_job_specs`) would
never see the account trip. That function refuses the rule for the same
reason when its specs add up to more than one job, for example one
single-symbol spec per symbol (message
`runner/engines/contract.py::LOSS_BREAKER_PORTFOLIO_JOB_SET_MESSAGE`).
A bare multi-symbol `TradeEngine`
constructed without the adapter is refused too
(`runner/engine_pkg/trading_engine.py::TradeEngine._resolve_loss_breaker_rule`,
message `runner/engines/contract.py::LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE`)
— one engine cannot see the account curve, so it must not pretend to.

Documented approximations vs live:

- **Bar granularity.** Live's entry gate observes the freshest broker
  equity; the backtest observes the current bar's mark-to-market after
  the bar's fills and fill-bar stop check but before new entries are
  decided, so the gate sees equity through the entry bar's own close —
  at least as strict as live at bar close for entries decided on that
  bar. What remains approximate is INTRABAR: live polls balance
  continuously inside the bar, so a loss that develops and recovers
  within one bar — or a trough below the limit that the close does not
  show — is never observed, and this approximation can be **lenient**
  there even though the bar-close gate itself is conservative. Each bar
  is observed twice on the same timestamp (post-fill and end-of-bar);
  on the first bar of a new UTC day the start-of-day re-base uses the
  last bar-close mark before the boundary (the previous bar's end-of-bar
  equity) — live would use its last intraday poll before midnight,
  which differs only by the move between that bar's close and the poll.
- **Scope.** Live gates per account AND per deployment; a backtest run
  is one deployment on one account, so both are the same curve — on a
  multi-symbol run the shared-equity replay's mark-to-market curve (one
  observation per bar timestamp, built from the run's own replayed
  trades). What stays approximate is the BASIS: the
  account curve values positions at bar closes through
  `runner/engines/mtm_equity.py::build_mark_to_market_curve` (unthinned —
  the reporting thinning would drop flat-at-peak points whose timestamps
  carry the UTC-day boundaries the daily breaker re-bases on), where
  live's account equity is the broker's own balance-plus-unrealized.
- **Unusable equity.** Live skips the observation on non-positive or
  non-finite equity and the entry gate fails closed; the backtest does
  the same per bar — entries are refused while the latest mark is
  unusable, and a later usable bar clears it.

`flatten_on_trip` (default `false`) is the prop-firm extension live does
not have: on a NEW breach latch every open position — including one a
MARKET order opened at this bar's open, before the latch was observed —
is closed at that bar's close (`exit_reason="loss_breaker"`) and every
entry order still resting is dropped. `false` keeps live semantics
exactly: entries blocked, everything else untouched.

**Default is unchanged**: with no `rules` section the engine behaves
exactly as before this field existed — no grid floor, no minimum raise
beyond the strategy's `min_lot`, no refusals, and no loss-breaker
observation at all (results stay byte-identical, stats keys included).

### Rule sets per entry point (#431)

All of them build the engine config through
`runner/run_request.py::build_backtest_config`, which refuses a configured
rule the engine cannot apply
(`runner/run_request.py::check_engine_applies_rules`). The CLI flag takes
the same mapping as JSON, e.g. `--rules '{"broker_volume": {"mode":
"refuse"}}'` (`runner/engines/rules.py::parse_rules_arg`). An empty
section (`{}`) is the rule-free run (`runner/engines/rules.py::normalize_rule_set`).

| entry point | how `rules` gets in |
| --- | --- |
| `run_job` / `run_jobs` / `python -m runner.job run` | the spec's `rules` section |
| `python -m runner.cli run` | `--rules JSON` → `EngineRunRequest.rules` |
| grid: `runner/backtest_grid.py::run_backtest_grid`, `python -m runner.cli grid`, `python -m runner.backtest_grid` | `rules=` / `--rules JSON`, applied on all three cell routes: the job-spec route (`runner/job_grid.py::probe_cell_job_spec` puts it on the cell spec), the legacy direct route, and `--subprocess` (forwarded to the `runner.cli run` child as the canonical JSON, `runner/engines/rules.py::canonical_rule_set`) |
| matrix: `runner/backtest_matrix.py::run_backtest_matrix`, `python -m runner.cli matrix`, `python -m runner.backtest_matrix` | `rules=` / `--rules JSON`, handed to every strategy's grid |
| walk-forward: `runner/walkforward.py::run_walkforward`, `python -m runner.cli walkforward` | `rules=` / `--rules JSON`, applied to every IS and OOS fold through `runner/job_trials.py::route_window_config` |
| viewer: `POST /api/backtests/run` (`viewer/routers/backtests.py::run_backtest`) | the request's `rules` field, validated as `runner/engines/rules.py::BacktestRuleSet` (422 on an unknown rule or field), then the spec's `rules` section on the `runner.job_viewer` route (`runner/job_viewer.py::ViewerJobSpecRequest`) or `--rules JSON` on the legacy `runner.cli run` route; kept in the task's recovery spec. The Create Backtest form sets it in its collapsed "Additional settings" section (`frontend/src/lib/backtestRules.ts::buildBacktestRules`; a rule left switched off is not sent, so an untouched section sends no rules) |
| optimizer (`runner/optimizer.py`) | taken from the base backtest's `meta.data["rules_config"]` and applied to every trial, validation and holdout window (#595) |

Refused, not ignored:

- an engine that cannot apply a configured rule. The grid, matrix and
  walk-forward runners check this for every engine **before any cell or
  fold runs**, so a ruled request never produces rule-free rows.
- portfolio walk-forward (`run_walkforward(backtest_ids=...)`). It
  re-weights stored backtests and runs no engine, so it refuses a rule set.
  Apply the rules to the underlying backtests instead.

Not wired, because there is no knob that could carry a rule set: the quick
single-strategy grids (`runner/grid_tester.py::run_strategy_grid`,
`runner/backtest_matrix.py::run_strategy_grid`) take no strategy
parameters at all, and the viewer's `BacktestRunRequest`
(`POST /api/backtests/run`) has no `rules` field yet. Adding one is a
public API change (OpenAPI snapshot, frontend form, task recovery) and is
still open on #431.

**Grid `--resume` and rules.** A ruled grid cell's identity
(`runner/grid_identity.py::cell_identity`) carries the canonical rule set in
its config half, so a ruled and a rule-free run of the same cell never share
a fingerprint. `--resume` recomputes instead of reusing a result computed
under different rules (or none). Equivalent spellings (`{"broker_volume":
{}}` and `{"broker_volume": {"mode": "refuse"}}`) canonicalise to the same
identity. A rule-free cell has no `rules` key in its identity, so its
fingerprint is byte-identical to the one written before #431, and existing
artifacts keep matching. A ruled grid/matrix summary and a ruled
walk-forward report's `config` also record the canonical `rules`; a
rule-free one has no such key.

## Optimizer and walk-forward windows (#556)

The optimizer (`runner/optimizer.py`: train trials, validation runs, the
test-holdout run and the risk-parity holdout run) and the walk-forward runner
(`runner/walkforward.py::_run_fold_backtest`: every IS and OOS fold) run
hundreds of *window runs* per study. They go through the job spec in
`runner/job_trials.py::route_window_config`:

1. the window (symbol, timeframe, `range`, sizing, parameters) is expressed as a
   single-job `JobSpec`, with sub-day train/validation/test/fold boundaries in
   the datetime `range` form (#637);
2. the engine config is built by `runner/job.py::job_engine_request` +
   `runner/run_request.py::build_backtest_config` — the exact function pair
   `run_job` builds from (`tests/test_job_spec_window_routing.py` spies both
   callers);
3. the caller then runs the engine and its **own** stats pipeline on that
   config, exactly as before.

A window run deliberately does **not** call `run_job`: it needs the result in
memory, not a result directory, and `run_job`'s `attach_daily_equity` +
canonical-stats pipeline publishes a superset of the stats the optimizer and
walk-forward store (extra `daily_returns`, `daily_return_count`, `price_basis`
keys) — routing trials through it would change every persisted trial table
and add ~12 % wall time per run (0.62 s vs 0.56 s per window on a synthetic
hourly benchmark). Results are byte-identical to the pre-routing construction:
`tests/test_job_spec_window_routing.py` runs an optimizer study and a
walk-forward run with sub-day boundaries both ways
(`runner.job_trials.ROUTING_ENABLED` on/off) and compares trades, equity
curves and stats exactly.

The data pin of a window spec (`data.source`, `data.manifest_sha`) is derived
from the store the run reads (hash cached on the manifest's mtime/size), not
supplied from outside, so it documents the run rather than gating it.

**Fallback, never silent.** A window the spec cannot express keeps the legacy
`EngineRunRequest` build, is counted in the result payload's `job_routing`
block (`{"job_spec": n, "legacy": m, "fallback_reasons": {reason: count}}`,
on the optimizer result and the walk-forward report) and logged once per
reason at WARNING; a fallback caused by a routing or builder bug logs at
ERROR with its traceback every time it happens. A window whose legacy build
the builder then refuses is counted before the refusal propagates to the
caller with its `__cause__` intact, and both the routing error that sent it
there and the builder's refusal are logged. Reasons (`runner/job_trials.py`):

| reason | when |
| --- | --- |
| `routing_disabled` | `ROUTING_ENABLED` is off (differential tests, escape hatch) |
| `engine_not_expressible` | anything but the native adapter |
| `symbols_not_single` | a multi-symbol window (a spec expands to one-symbol jobs; the shared-account `symbols_mode: together` form is #608) |
| `engine_knob_not_in_spec` | a knob the spec cannot express: a caller-chosen `data_source` (the spec pins the source itself) or a `signal_exit_fill` outside the spec's two values. `allow_fallback_stop`, `reject_missing_stop`, `require_explicit_column_roles` and `fixed_risk_*` are carried in the window spec payload (`runner/job_trials.py::_route`), not gated |
| `strategy_unresolvable` | the strategy file is not a registered strategy under `strategies/` (or its slug resolves to another file) |
| `data_shape` | a timeframe outside the store's `STORE_TIMEFRAMES`, no dataset, datasets under several sources, the pinned source selecting a different file than the unfiltered lookup (base or intrabar timeframe), or a single-price frame (`fills: bid_ask` cannot be honoured) |
| `store_fault` | a store/manifest/frame read raised (`OSError`/`ValueError`); the legacy path reports its own error. Any other exception type is a routing bug: still marked, but logged at ERROR with its traceback |
| `spec_invalid` | the assembled spec failed validation (e.g. a naive or non-UTC window bound, a `modeling_resolution` the spec refuses). A valid spec the shared builder then refuses, or an engine-config build the spec's own request fails, is a routing bug: the window keeps the legacy build and the error is logged at ERROR with its traceback |
| `request_not_canonical` | the spec cannot reproduce the request's own spelling of a carried field (`eurusd` symbol, a `...Z` window bound, a `strategy_name` that is not the registry slug), or drops one — `runner/job_trials.py::_not_echoed` compares every `EngineRunRequest` field the spec carries, so the routed config can never differ from the legacy one by spelling or by a dropped field |

`tests/test_job_spec_window_routing.py::test_every_engine_run_request_field_is_carried_or_falls_back`
walks every `EngineRunRequest` field and fails until a newly added field is
classified as carried by the spec or as a fallback knob;
`...::test_routed_config_equals_legacy_with_every_knob_non_default` compares the
routed and legacy configs field by field with every spec-carried knob off its
default. `active_routing_payload()` raises outside a
`runner/job_trials.py::routing_ledger` block instead of publishing zero counts.

A request the legacy builder refuses (unknown engine, `signal_exit_fill:
open`, a timeframe outside the vocabulary) still fails with the legacy
builder's error — routing never rescues a malformed request.

## Expansion: spec → single jobs

`expand_jobs(spec)` (`runner/job.py::expand_jobs`) produces the job list:
params sets (outermost) × symbols × timeframes, deduplicated on
`(symbol(s), timeframe, params)`. Each returned spec has exactly one
symbol group, one timeframe and one params mapping.

- By default every symbol becomes its own single-symbol job. A portfolio
  strategy that trades a basket in ONE engine run (e.g. the risk-parity
  strategies) sets `symbols_mode: together`: the whole `symbols` list
  stays inside each expanded job and `run_job` passes it to the engine
  as one multi-symbol `BacktestConfig`. `params` and `timeframes` still
  expand; only the symbol axis collapses. Unset/`expand` keeps the
  historical matrix semantics, and old specs' output-dir digests are
  unchanged because unset optional fields stay out of the canonical
  payload.
- `params` as a **list of mappings** is how optimization grids are
  expressed: every param set becomes its own job through the same
  `run_job` entry point — no optimizer rewiring needed (#487 notes this as
  the job-set mechanism; the portfolio side is wired — see
  `runner/portfolio_optimizer.py::optimize_portfolio_job_specs`).
- A portfolio run is a *set of specs*: pass several spec files to the CLI
  (or a list to `run_jobs`); each expands and runs independently.
  `optimize_portfolio_job_specs` runs that set through `run_jobs` and
  feeds each job's persisted `result.json` equity curve into the weight
  search, so a portfolio can be authored entirely as job specs (#556).
- An explicit `runs:` list (per-pair symbol/timeframe combos like
  `parity.yaml`) is a planned non-breaking extension — the matrix shape
  does not preclude it, but it is not built yet.

## `run_job(spec, out_dir)`

`runner/job.py::run_job` accepts any `JobSpec` but requires it to expand to
exactly one job (use `run_jobs`/`expand_jobs` for sets). It:

1. Rejects `engine: mt5` (`NotImplementedError`, #477).
2. Verifies `data.manifest_sha` against
   `<data_root>/ohlcv/<source>/manifest.json` and checks the pinned source
   actually declares the dataset for every symbol in the job (a
   `symbols_mode: together` basket probes each member).
3. Resolves `strategy` (registry slug/alias or
   `strategies/<slug>/<slug>.py` folder convention only — arbitrary `.py`
   paths are refused; `mt5`/`reference`/`_template`/`original_xlsx`
   auxiliary dirs are refused) and refuses `signal_processor` strategies,
   same as `runner.cli run`. Before that, `fills: bid_ask` is enforced: the
   job's frame is loaded through `shared.ohlcv_store` and a frame without
   usable `ask_*` quote columns fails loudly instead of degrading to
   single-price fills.
4. Runs the native engine through `runner.engines.registry::get_engine`
   with the same `BacktestConfig` fields and post-run meta contract as
   `runner.cli cmd_run` (`pnl_basis`, `slippage`, `risk_config`,
   `execution_context`, universe provenance, daily equity, canonical
   stats), then writes the output contract below.

`run_jobs(specs, out_dir)` expands every spec and runs each job;
`summary.json` at `out_dir` indexes the set. `max_workers` jobs run at the same
time; the files are the same. See `docs/backtest_grid.md` "Several backtests at
the same time".

## Output contract

Each job writes into `out_dir/<strategy>__<SYMBOL[_SYMBOL...]>__<TF_TOKEN>__<digest16>/`
(``symbols_mode: together`` joins the basket with ``_``, or writes
``<FIRST>_and_<N>_more`` once the joined token passes 120 characters so the
name stays under NAME_MAX; digest covers the
full single-job spec, so different params/ranges never collide). The four outputs are written into
a hidden sibling staging directory and swapped onto the job directory as a whole
(`shared.atomic_io::replace_directory_atomically`), so new files never mix with an
older run's: a rerun replaces the directory wholesale, and a failed write leaves
the previous generation untouched. A process killed between parking the previous
generation and swapping the new one in leaves no job directory and both
generations as hidden `.swap-<digest>-<pid>-…` siblings; the next write of that
job directory removes siblings whose pid is dead, and
`scripts/ci/sanitize_backtest_results.py::sanitize_tree` refuses to ship them.
Concurrent writers of one job directory are last-writer-wins, each landing a
complete generation. Each file inside the staging directory is written with
`shared.atomic_io::write_parquet_atomically` / `write_text_atomically`
(`result.json` through `shared.models::BacktestResult.save`, which uses the
latter).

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
  `undefined_metrics` naming anything unmeasurable. `price_basis` records
  the realized per-symbol fill basis (`{"<SYMBOL>": "bid_ask"}`) copied from
  the engine's slippage-model record — with `fills: bid_ask` enforced it is
  always `bid_ask`, and it is written so the claim is verifiable.
- `result.json` — the full `BacktestResult` (`shared.models::BacktestResult`),
  including the mark-to-market equity curve, meta and `job_spec` echo.
- `job.json` — the resolved single-job spec that produced the directory.
- `summary.json` (output root only) — `run_status` (`completed`/`failed`),
  per-job directory, symbol (the first), `symbols` (the whole list, one
  entry in expand mode), timeframe, engine, fills, realized
  `price_basis`, trade count and stats for the whole set. Jobs that
  succeeded before a failure are listed under `jobs`; the job that raised
  is listed under `failed_jobs` with its error — the file is written even
  when the set aborts, so a partial result tree is never left unindexed.
  After a failure no further job starts. With several jobs at the same time,
  those already running are finished and listed under `jobs` too.
  `run_jobs` deduplicates jobs on their full canonical payload across all
  input specs: two specs expanding to an identical single job run once.

Grid/matrix cell artifacts are a special case: a cell routed through
`run_job` persists this same `result.json` shape, so its `meta.data`
carries strictly MORE provenance keys than a legacy-path cell artifact —
`pnl_basis`, `risk_config`, `execution_context`, `job_spec` (with the
`manifest_sha_scope` note) and universe provenance. Cell consumers must
not assume key-set equality across routed and legacy cells in one grid.
Their stats do share one convention: every cell — routed, legacy or
`--subprocess` — publishes the canonical stats annualised with the
manifest asset class (see "Grid stats convention" in
`docs/backtest_matrix.md`).

Routing provenance is what lets a grid summary count its unpinned
cells: `pin_fallback`, `spec_inexpressible` (with the reason the spec
refused — `store_fault`, `data_shape`, `engine_not_expressible`,
`strategy_unresolvable`, `window_unparseable` or `spec_invalid` — on
`spec_inexpressible_reason`) and `subprocess_unpinned` are stamped on
the cell row AND the artifact. A `--resume`d artifact carrying none of
them and no `job_spec` predates routing: it ran with no manifest pin
and no `fills: bid_ask` enforcement, so the reused row is stamped
`reused_unpinned` (and the artifact re-stamped) and the grid summary
counts it under `reused_unpinned_cells` rather than reporting the
cell as pinned.

## Viewer dispatch (#556)

`POST /api/backtests/run` (`viewer/routers/backtests.py::run_backtest`) still spawns a
child process per request — task bookkeeping, the stdout watchdog and the
`PROGRESS:`/`Saved to:` contract are unchanged — but the child command is
now chosen per request:

- `runner/job_viewer.py::viewer_job_spec` is the expressibility gate. When
  the request maps onto a spec without changing semantics — native engine,
  exactly one symbol, explicit `start`/`end`, a registry strategy, and an
  OHLCV source whose two-sided frame the pinned manifest covers — the
  viewer writes the spec to a temp file and runs
  `python -m runner.job_viewer run --spec <file> --name <slug> --data-dir
  <dir> --backtests-dir <dir> --strategies-dir <dir> --progress-stdout`.
  The child calls `runner.job.run_job` (with a `progress_callback` added
  for this path) and then persists the same artifact contract
  `runner.cli run` produces: `<name>_<ts>.trades.json` under
  `BACKTESTS_DIR`, a best-effort SQLite row, and the `Saved to:` log line
  the viewer parses for `backtest_id`.
- The request's `equity_resolution` (`"daily"` default, or `"full"`) and
  `keep_indicators` (default `false`) reach either child as
  `--equity-resolution`/`--keep-indicators` and are kept in the recovery spec.
  They only change what is saved, so they are not part of the job spec.
- Everything else keeps `python -m runner.cli run`. The gate declines
  *closed*: multi-symbol requests (a spec expands symbols into separate
  single-capital jobs — not the shared-capital run requested), non-native
  engines, empty/auto-detected dates, a range the spec range refuses (naive
  or non-UTC datetimes, compact dates; `YYYY-MM-DD` dates and UTC datetimes
  are accepted, #650), single-price feeds (`fills: bid_ask` is enforced,
  never degraded), non-registry strategy paths, signal processors, and any
  value `JobSpec` validation rejects. A non-empty `data_source` never
  reaches the gate: `POST /api/backtests/run` refuses it with a 400 (the
  `run` subcommand has no such flag), in
  `viewer/routers/backtests.py::run_backtest`.
- Costs (#635): `BacktestRunRequest` carries optional `fees`, `slippage`,
  `slippage_bps` and `slippage_default_bps` — the spec's own cost fields
  with the same names, shapes and units (`fees` is `"zero"` or
  `{rate, flat_per_trade}`; `slippage` is one of `none`/`zero`/`spread`/
  `bps`/`auto`; the bps fields are basis points per fill side). On the spec
  path they become the spec's cost fields; on the legacy path they are laid
  into `--params` as the engine cost keys (`fee_rate`,
  `fee_flat_per_trade`, `fees`, `slippage*`) by
  `runner/job_viewer.py::legacy_cost_parameters` via the same
  `runner/job.py::cost_engine_params` mapping `run_job` uses, so both paths
  hand the engine identical parameters. The request is refused with 422 for
  a negative or non-finite value, an unknown `slippage` model or `fees`
  shape, a contradictory pair (`slippage: none`/`zero`/`auto` with
  `slippage_bps`; `slippage: none`/`zero` with `slippage_default_bps`;
  `slippage_bps` with `slippage_default_bps`, whose fallback the fixed bps
  makes dead — the same declarations the engine refuses at run time, and
  `JobSpec` refuses them too; a slippage field is also checked together with
  the slippage keys in `parameters` through the engine's own
  `runner/slippage.py::resolve_slippage_model`), or a cost also declared in
  `parameters` (fee keys
  conflict as a group; every other key only with itself; refused even when
  the values are equal — neither side silently wins). Omitting every cost
  field leaves the spec and the legacy command byte-identical to before,
  and a cost placed in `parameters` keeps riding there verbatim.

## CLI

```bash
python -m runner.job run --spec job.yaml --out DIR [--data-dir DIR]
                          [--strategies-dir DIR] [--spec job2.yaml ...]
                          [--max-workers N|auto]
python -m runner.job expand --spec job.yaml   # JSON list of single jobs
python -m runner.job manifest-sha --source dukascopy [--data-dir DIR]
```

`--spec` is repeatable: several specs form one job set (the portfolio
shape). `--max-workers` is the number of jobs at the same time (default: 1;
`auto`: as many as the machine has room for). `--data-dir` overrides the OHLCV root (default `DATA_DIR`); data is
read only through `shared.ohlcv_store` — nothing downloads.

## Running on GitHub Actions

`.github/workflows/backtest-job.yml` runs a spec through the same
`runner.job run` entry point on a GitHub runner (#556). It is
`workflow_dispatch`-only: the `spec` input takes **inline YAML/JSON** or a
**path to a spec file committed on the dispatched ref**
(`scripts/ci/backtest_job_inputs.py::materialize_spec_input` resolves both —
the path must stay inside the checkout, and an inline spec is written to
`job-spec.yaml`). The workflow then:

1. Validates the spec through `runner.job` and derives the fetch plan —
   the spec's own `symbols`, `timeframes` and `data.source`, plus the
   intrabar timeframe `modeling_resolution` selects. A missing intrabar slice
   fails the sync: the engine would run without it and fill differently.
2. Syncs exactly those `(symbol, timeframe)` slices plus `manifest.json`
   from the `tp-ohlcv` R2 mirror via `.github/actions/fetch-ohlcv`, read-only,
   with the same `cloudflare_r2` environment secrets as the parity
   workflows. Because the full source manifest is downloaded, the spec's
   `data.manifest_sha` pin verifies exactly as it does locally — a partial
   sync cannot weaken it. The sync itself fails when files and manifest are
   from different uploads (`docs/DATA_SOURCES.md` "R2 sync in CI").
3. Runs `python -m runner.job run --spec <spec> --out backtest-results
   --data-dir <synced root>`.
4. Rebuilds every artifact to the public allow-list
   (`scripts/ci/sanitize_backtest_results.py`) — the artifact is public,
   so nothing per-bar or strategy-controlled may ship.
5. Uploads `backtest-results` as the `backtest-job-results` artifact,
   `if: always() && steps.sanitize.outcome == 'success'` so a failed job
   set still yields its `failed_jobs` summary but a failed sanitize
   never ships the unsanitized tree. OHLCV data, secrets and env are
   never uploaded — the repository is public.

**Artifact contents.** Each job directory carries `trades.parquet`,
`stats.json`, `job.json` and a rebuilt `result.json`; the output root
carries `summary.json`. The sanitizer is an allow-list — files are
constructed, not filtered — so a `BacktestResult` field added later is
dropped by default until reviewed. Exactly what ships:

- `job.json` and `trades.parquet` are untouched (the resolved spec echo
  and the trades list).
- `result.json` keeps only `trades`, scalar `stats` (plus the bounded
  provenance keys `undefined_metrics`/`price_basis`), and — for intraday
  spec timeframes only — `daily_equity_curve`, the DAILY series promoted
  from `meta.data.daily_equity_curve`. The per-bar `equity_curve`,
  `drawings`, `indicators`, `meta`, `equity_evidence_status` and every
  unknown key are dropped. On a `1d`/`1w` spec "daily" IS per-bar, so
  `daily_returns`/`daily_equity_curve` are dropped there too — the
  timeframe comes from the sibling `job.json` and anything unrecognised
  fails closed.
- `stats.json` and each `summary.json` `jobs[]` entry's `stats` get the
  same stats filter (`daily_returns` only for intraday specs).

**Runner selection** follows the maintainer decision on #556: hosted
runners for now, self-hosted later. The job runs on
`${{ inputs.runner || vars.BACKTEST_RUNNER || 'ubuntu-latest' }}` — the
`runner` workflow_dispatch input (same shape as `backtest-platform.yml`)
overrides everything for a single dispatch, the repository variable
`BACKTEST_RUNNER`
(Settings → Secrets and variables → Actions → Variables) moves every run
to a self-hosted runner with no workflow edit, and `ubuntu-latest` stays
the default until then. `scripts/dispatch_backtest_job.py --runner
<label>` sends the input through `gh workflow run`; the value is
validated as a runner label before dispatch (`scripts/dispatch_backtest_job.py::_RUNNER_LABEL_RE`:
1–128 characters, letters, digits, `.`, `_` or `-`; a rejected value is
never echoed) and the input is omitted entirely when the flag is unset.
The resolved label is part of the run's `run-name`
(`backtest-job [<correlation id>] on <label>`), so every run shows which
runner it used. A label no runner carries leaves the run queued until
GitHub cancels it; the script keeps watching until then.

**Dispatching from a checkout** — `scripts/dispatch_backtest_job.py`
validates the spec locally first (a spec that would fail on the runner
fails here for free), then runs `gh workflow run` with a random
`correlation_id`, waits for the run whose `run-name` carries that id as
its bracketed `[<id>]` field — never "the newest unseen run", so a
concurrent dispatch of the same workflow cannot be mistaken for ours, and
never a bare substring of the title, which also holds the runner label —
watches it and downloads the
artifact into the same layout `run_job` writes locally
(`<DATA_DIR>/backtest_jobs/<spec-name>` by default — inline specs get an
`inline-spec-<hash>` name so different specs never share a directory — or
`--out DIR`). `--out` must be empty or absent: a non-empty directory is
refused before anything is dispatched, so stale job directories can never
merge with a fresh download. A
failed run still uploads the jobs that finished before the failure (the
upload is gated on the sanitize step succeeding), so the script downloads
them, prints the `failed_jobs` summary and exits non-zero (also when the
run itself concluded success but `summary.json` reports `run_status: failed`); a job directory
the run was still writing when it died fails verification, and then
nothing is kept. A `run_status` other than `completed` or `failed` (or
none) is refused. Unless `summary.json` reports `run_status: failed`, the
artifact must hold every job the dispatched spec expands to (a run at
`--ref` that expands or deduplicates the spec differently is refused). The
artifact is an allowlist — `summary.json` at the root and the four
`run_job` output names one level down, nothing else — and every result
directory must carry all four outputs (with `result.json` a JSON object), match the `summary.json` jobs
index exactly (a truncated upload that dropped a whole directory is
refused), and have its `job.json` verified against the dispatched spec.
Each directory is then cross-checked against its own `summary.json` entry
(`scripts/dispatch_backtest_job.py::_verify_job_contents`): the entry's
`strategy`/`symbol`/`timeframe` must equal the directory's `job.json`, its
`stats` must equal `stats.json` (compared as canonical JSON, so identical
`NaN`s match) and its `trade_count` must equal the row count of the fully read
`trades.parquet`, and `result.json` must repeat those stats and that number of
trades; a missing, mistyped or differing field — or a directory
listed twice — is refused, naming the directory and the field. Whole-dict
equality on `stats` is sound because the sanitizer filters both copies
through the same `_sanitize_stats` (keyed on the same timeframe once the
identity check has passed), so no key subset is needed. All of this runs
inside the download temp dir — before anything is copied into
`--out` — and a mismatch fails loudly leaving the destination untouched.

```bash
python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml
python -m scripts.dispatch_backtest_job --spec '{"version": 1, ...}' --ref my-branch
python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml --runner self-hosted-linux
```

A `--spec` file is read and dispatched *inline*, so it does not need to be
committed; a committed path can also be typed into the workflow_dispatch
`spec` box directly. `workflow_dispatch` requires the workflow file on the
default branch, so the workflow is dispatchable only after this lands on
`main`; `--ref` selects which ref's workflow file and code run.

**Everything dispatched is public.** The repository is public, so anyone can read
the log and the artifact of every run: the strategy, its parameters, every trade and
the stats. An optimization grid shows more than a single run, namely which parameters
were searched and how each of them performed. Run a set locally if that must stay
private.

**Only strategies that use nothing but their bars.** The runner has the synced bars
of the spec, not this machine's `DATA_DIR`. A strategy that reads other data would
find none and could report success with other trades. So every dispatch script, and
the workflow before it fetches data, refuses a strategy whose `STRATEGY_META`
declares `data_requirements`, or whose source imports or calls something that can
read data (`scripts/ci/backtest_job_inputs.py::require_only_bars`). The source check
is an allow-list of imports: a new helper that reads nothing must be added there.
Today only `post_vix_dip_buy` is refused, because it reads VIX. A matrix that includes
it is refused as a whole; name the other strategies with `--strategy`.

### Grids and the strategy matrix (#651)

`scripts/dispatch_backtest_grid.py` runs a whole grid or matrix on this
workflow. It takes the flags of the local runner plus its own:

```bash
python -m scripts.dispatch_backtest_grid grid --strategy strategies/example_sma/example_sma.py \
    --symbols XAUUSD,EURUSD --timeframes 1h,4h --start 2020-01-01 --end 2024-12-31
python -m scripts.dispatch_backtest_grid matrix --strategy example_sma --end 2024-12-31 \
    --batch-size 5 --runner self-hosted-linux
```

1. **Plan.** The local grid or matrix runner builds each cell's job spec
   (`runner/job_grid.py::probe_cell_job_spec`). If one cell has no job spec
   (missing or single-price data, an engine other than native), nothing is
   dispatched. Data is not downloaded; the local manifest must be the one in R2.
2. **Dispatch.** `--batch-size` (default 10) is the most cells per workflow
   run. A run has 120 minutes for all its cells, so use a smaller number for 1m
   data. Cells share a run only when everything except symbol and timeframe is
   equal. Without `--end` every dataset ends on its own date, which gives many
   small runs; pass `--end`. `--dry-run` prints the runs and dispatches nothing.
3. **Collect.** Every download goes through
   `scripts/dispatch_backtest_job.py::_verify_downloaded_jobs`. The local runner
   then writes its usual files, with each cell's result taken from the verified
   job. A cell without one is a `failed` row, and the exit code is 1.

`--resume` continues in the same `--output-dir`. It keeps verified jobs, waits
for runs that are still going and dispatches only the cells left over. State and
verified trees are in `<output-dir>/actions_dispatch/`. A job that raises stops
the rest of its run; `--resume --batch-size 1` isolates it. Artifacts expire
after 14 days. If a run was not downloaded by then, `--resume` dispatches its cells
again.

**Same code.** The engine (`runner/`, `shared/`, `risk/`, `data_tools/`, `uv.lock`),
the strategy's folder, the modules it imports from other strategies and the workflow
code that fetches the data and rewrites the artifact must be equal on `--ref` and in this checkout, without untracked files.
Otherwise the dispatch is refused. Push your branch and pass it as `--ref` to test
local changes. `state.json` keeps the commit of every run, and the same check runs
against that commit each time a verified job is reused and again when its cell is
written. Jobs of other code are not used; their cells are dispatched again.

**Differences from a local run.** They follow from the public allow-list above.
Every collected result says so itself: `meta.data["collected_from_actions"]`
holds the `run_id`, the `commit` and a `missing` list
(`runner/job_grid.py::load_collected_result`). Its row in the summary JSON is
marked `collected_from_actions` too, and `grid_matrix.csv` or `matrix_matrix.csv`
gets a column of that name. Local runs do not have the column.

- The artifact's `equity_curve` is the daily one, `pending_entry_orders` is
  missing from its stats, and the slippage record is empty. All stats are the
  ones the run computed from its bar-level curve, so they do not follow from the
  daily one; `scripts/recalculate_backtest_stats.py` skips them. A collected
  cell is daily whatever `--equity-resolution` asks for.
- `meta.data["source"]` names the job's OHLCV source; a local native run writes
  the literal `ohlcv`.
- The configured rules are kept as `rules_config`. The limits the engine resolved
  from them are missing.
- `1d`/`1w` cells have no daily series, so `matrix_daily_equity.csv` leaves them
  out. Their rows carry `daily_returns_withheld`, and the script prints a warning.
- A local `--resume` recomputes a collected cell, because its stats cannot be
  recomputed from the daily curve.

### Job sets: optimization grids and portfolio runs (#651)

The `jobs` kind of the same script runs whole job specs. An optimization grid is
one spec whose `params` is a list. The component runs of a portfolio are several
specs. It takes `--spec` (repeatable) and `--out` like `runner.job run`:

```bash
python -m scripts.dispatch_backtest_grid jobs --spec specs/my_optimization.yaml \
    --out data/job_runs/my_optimization --dry-run
python -m scripts.dispatch_backtest_grid jobs --spec specs/a.yaml --spec specs/b.yaml \
    --out data/job_runs/my_portfolio --batch-size 5
```

Batches, `--resume`, the verification of every download and the "same code" rule
are those of the grids above. Jobs that differ only in `params`, symbol or
timeframe share a run. A `symbols_mode: together` basket is one job, and baskets
with different symbols get separate runs. `scripts/dispatch_backtest_job.py` sends a spec as one run
instead, without `--resume`.

**Refused before the dispatch:** `engine: mt5`, a strategy outside the registry or
one that reads more than its bars, a
`data.root` (a directory of this machine), and `params` values that change on the
way to the runner, such as an unquoted YAML date. `--out` must be empty, or hold an
earlier dispatch that `--resume` continues. The spec's `manifest_sha` is checked on
the runner against the data in R2, so this machine does not need the data.

**Output.** The job directories have the names and the files of a local
`runner.job run` after `scripts/ci/sanitize_backtest_results.py`, byte for byte
(`tests/test_dispatch_job_sets.py` compares them). So `trades.parquet` and
`job.json` equal the local files, while `result.json` has no `meta` and no
bar-level curve. `summary.json` lists the jobs in the local order, with two
differences: `collected_from_actions` names the run and commit of each directory,
and `failed_jobs` lists every job without a result, not only the first. The exit
code is 1 while a job is missing. `summary.json` is written last: without it the
collection was interrupted, and `--resume` repeats it.

**Still local.** These read the bar-level equity curve, which the public artifact
does not contain, or depend on an unseeded search:

- `runner/optimizer.py::run_optimization` picks each trial from the results of the
  earlier ones.
- `runner/walkforward.py::run_walkforward` computes its fold statistics itself.
- `runner/portfolio_optimizer.py::optimize_portfolio_job_specs` runs its specs
  locally. It cannot search weights on collected directories.

The R2 sync in CI is described in `docs/DATA_SOURCES.md` "R2 sync in CI".
