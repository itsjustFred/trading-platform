# Sizing Semantics Contract

Status: contract for the sizing knobs of the backtest runner (`runner/`),
established by the parent Cleanup 16 Decision Record (2026-08-31) and
implemented in Cleanup 16-E (#41). Pinned by `tests/test_sizing_semantics.py`.

## Sizing basis

Every fraction below is taken of **realized cash**: `initial_capital` plus the
net PnL of *closed* trades. The mark-to-market equity that feeds the equity
curve is never a sizing input — an open position's paper profit is not
spendable, and an unrealized drawdown is not a realized loss. The one
exception is the #347 free-margin leverage check, which reads
mark-to-market equity and used margin by design (MT5-style margin) — it is
a clamp on the sized quantity, not a sizing basis (decision record
D2 in `docs/cleanup-16d1-money-path-semantics.md`, which also records why MT5
is *consistent* with this basis without being able to decide it). `signal replay` is the documented exception: it marks open
positions to market for sizing (decision record D9).

## The three knobs — one documented meaning each

All exposure fractions are validated as finite values greater than 0. The
aggregate caps (`max_risk_per_trade`, `max_total_exposure`,
`RiskConfig.max_total_exposure`) stay bounded to `<= 1`; the per-position
notional ceilings (`BacktestConfig.max_position_exposure_pct`,
`RiskConfig.max_notional_per_trade`) may exceed 1 — that is leverage, bounded
per path by the broker maximum for the account and asset (#240, maintainer
decisions on #240/#329): the effective ceiling is
`min(configured, broker_max_leverage)`, and an undeterminable broker maximum
fails closed to 1x (`risk.config.effective_max_notional_per_trade`; the live
daemon resolves it through the adapter's `get_max_leverage`, signal replay
takes a declared `max_leverage`, the native engine uses `max_leverage`).
`max_leverage` is a separate multiple of equity and is not a
fraction-valued exposure field: it is the broker maximum leverage for the
account/asset. An unset value means an unknown maximum, and the fallback is
per engine: native clamps to 1x (#347), while the pynecore
adapter resolves it through `runner.engines._shared.resolve_max_leverage`
to 2.0x for the aggregate — and, since #387, both refuse a
`max_position_exposure_pct` above 1 rather than honouring per-position
leverage the aggregate rule cannot see.

| Name | Layer | Meaning (Decision Record, verbatim) |
|---|---|---|
| `max_position_exposure_pct` | `BacktestConfig` field, CLI `--max-position-exposure-pct` | **Position-size semantics**: the maximum notional of ONE position as a fraction of equity (e.g. `0.2` = a single position may reach 20% of equity). Not an aggregate-portfolio limit and not a loss budget. |
| `risk_per_trade_pct` | `BacktestConfig` field, CLI `--risk-pct` | **Maximum loss per trade**: the maximum fraction of equity a single trade may lose if its stop is hit. Sizing derives quantity from the actual stop distance: `qty = (equity × risk_per_trade_pct) / |entry − stop|`. |
| `max_total_exposure` | `risk.RiskConfig` field (live + signal-replay + native risk engine) | **Aggregate exposure limit**: the maximum total open exposure as a fraction of equity. |

## Deprecated alias

`max_position_pct` (config field, CLI flag `--max-position-pct`, and the
private helper `_resolve_max_position_pct`) is a **deprecated alias** of
`max_position_exposure_pct` with identical per-position semantics. Old
invocations keep working during the migration and emit a
`DeprecationWarning`; the alias will be removed in a future release. Passing
both spellings at once is rejected.

Persisted artifacts keep the historical key `max_position_pct` inside
`trade.meta["risk_math"]` (and `grid_summary.json` carries
`max_position_exposure_pct`) so the frontend `TradeRiskMath` type and the
SQLite `risk_percent` fallback stay stable; the key's meaning is the one
documented here.

## Engine mapping

- **pynecore**: `max_position_exposure_pct` caps the per-position
  notional (`equity × max_position_exposure_pct`); when unset a single 100%
  default applies on every asset class — `DEFAULT_MAX_NOTIONAL_PER_TRADE`,
  the same constant the live path resolves `RiskConfig.max_notional_per_trade`
  to (improvement-run N01, maintainer decision 2026-11-29; the
  earlier equities-100%/other-20% asset-class split is gone).
  `risk_per_trade_pct` sizes from the stop distance; the position is filled
  up to the cap, never beyond.
- **native (`TradeEngine`)**: the flag caps one position's notional at
  realized cash `× max_position_exposure_pct`; **unset means "bounded by
  `max_leverage`"** — the maintainer-decided semantics (improvement-run N01
  follow-up): 1.0x equity when leverage is unset/1, up to `max_leverage`x
  when declared, so notional above 100% of equity needs no explicit value.
  An explicit value always wins. The aggregate `RiskConfig.max_total_exposure`
  remains the risk engine default (`0.05`). `max_leverage` is an independent
  ceiling.
  Both sizing branches floor the sized quantity onto the declared
  `lot_step` grid (`runner/engine_pkg/trading_engine.py::_floor_to_lot_grid`,
  the same shared floor the leverage clamp uses): the fixed-risk branch always did, and #746
  extended it to the percent-risk path so MT5-parity percent sizing
  produces broker-grid sizes like `MathFloor(lot/step)*step`. With
  neither a `lot_step` nor a `rules.broker_volume` rule configured the size
  is untouched; the rule brings its own grid and replaces `lot_step`.
  A size reduced by one of the notional caps is floored again. The size
  estimated when an order is created is not floored on the percent-risk
  path: the fill sets the final size, and a floored estimate could drop an
  order whose fill-time size is at least one step. On multi-symbol runs the
  shared-equity replay re-scales the size from before that floor
  (`trade.meta["unfloored_quantity"]`) and floors the result onto
  `trade.meta["lot_step"]` once. Flooring the filled size a second time would
  cost a whole step for any small loss of shared equity. A trade left with less than one step is
  dropped and counted on `stats["lot_step_dropped"]` and
  `meta.data["shared_equity"]["lot_step_dropped"]`.
  Since #347 the leverage check is MT5-style: the order's margin
  (notional / `max_leverage`) must fit **free margin** — mark-to-market
  equity minus the margin already used by open positions — and an order that
  would need more leverage than the broker maximum is clamped down (floored
  to `lot_step` when it binds) instead of refused. The exposure cap itself
  stays on realized cash.
  Two documented limitations of the native free-margin check:
  - **Per symbol, not per account.** `TradeEngine` runs once per symbol, so
    in multi-symbol native runs each engine judges its order against its own
    equity and positions; margin used by other symbols' positions is
    invisible to it (pre-existing for the leverage cap, now stated for the
    free-margin rule).
  - **Pending orders hold no margin.** Several pending orders created on the
    same bar are each judged against the full free margin, so with
    pyramiding they can jointly exceed it — the same convention MT5 applies
    to pending orders.
  `fixed_risk_amount` (the MT5-alignment sizing protocol) routes through the
  same `RiskEngine.calculate_position_size` via `risk_amount_override` on a
  dedicated engine instance: `max_positions` (pending orders included) and
  the aggregate `max_total_exposure` ceiling — which clamps the declared
  amount to the remaining exposure budget — apply, with their own
  configurable limits (`fixed_risk_max_positions`,
  `fixed_risk_max_total_exposure`). `None` on either field means UNCAPPED —
  the settled parity-safe default, because the MT5 EA the protocol mirrors
  applies neither cap; setting a
  field opts that one cap back in. Both fields are **refused on
  multi-symbol runs** — at spec load by `runner.job.JobSpec`
  (`symbols_mode: together` baskets) and, for every other entry point, at
  `runner.run_request::build_backtest_config`, the seam `runner.cli run`,
  `run_job` and the grid/matrix/walk-forward
  builders share: each symbol gets its own engine and `RiskEngine`, so
  the ceiling would bind per symbol rather than to the basket (#556).
  `fixed_risk_amount = 0` is the #170
  "off" idiom: the order falls through to pct sizing like an absent key,
  while NaN/inf/negative amounts raise `ValueError`. Open
  risk is measured in account currency: each position contributes
  `|entry - stop| * qty * (tick_value / tick_size)`, and positions sized on
  an explicit `stop_distance` carry their declared per-unit risk instead of
  being re-measured against `|entry - stop|` — except once the stop has
  trailed off its sizing value (breakeven/locked profit), where the smaller
  of the declared per-unit risk and the current `|entry - stop|` counts.
  The accepted quantity is
  recomputed in the legacy MT5 order `(risk / distance) *
  (tick_size / tick_value)` so unclamped sizes are bit-identical to the
  pre-#279 formula; the per-position notional cap and the free-margin
  leverage clamp are unchanged. `min_lot` is applied after the exposure
  clamp, so a sub-minimum size can be raised back above the remaining
  risk budget — pre-existing behaviour shared with the pct path. For the
  shared-equity replay, an unclamped fixed-risk
  quantity stays absolute-$ while a clamp-bound one is marked
  equity-proportional and re-scaled; an equity-proportional ruled quantity
  is re-scaled from the
  size before the fill-time floor (`trade.meta["unfloored_quantity"]`) and
  floored once onto the grid stamped on `trade.meta["broker_volume"]` (a
  trade without that size raises; a `refuse`-mode trade landing below the
  minimum, or any trade without a positive finite size, is dropped, counted on
  `meta.data["shared_equity"]["broker_volume_dropped"]`; exit legs
  scale by the same ratio but keep the legacy 4-decimal round — they
  are bookkeeping that must sum back to the position quantity, not
  entry orders the broker grid governs).
  The `rules.broker_volume` run rule (#431, `docs/backtest_job_spec.md`
  "Rule sets") can replace that raise with live parity: `mode: refuse`
  floors the sized volume onto the broker step grid and skips — counting
  in `stats["broker_volume_refusals"]` — any entry below the broker
  minimum, exactly as the live `_resolve_order_volume` refusal does;
  `mode: round_up` is the same raise as `min_lot`. Only a real
  sub-minimum volume counts as a refusal: a RiskEngine rejection
  (`missing_stop`, `max_positions`, …) returns before the rule runs, and
  a zero produced by the leverage/free-margin clamp is a margin
  rejection, not a broker-volume one. The rule binds at the fill-time
  re-size only — every order type's creation-time size is an estimate
  priced at the signal close, so it never floors, raises, or counts
  there. The resolved grid is denominated
  in the fixed-risk sizing unit; on a run whose declared tick pair makes
  that unit lots (`tick_value / tick_size == units_per_lot`, the MT5
  convention), the pct path applies the `pip_value`-converted copy in
  base units — see `docs/backtest_job_spec.md` "Rule sets". Note the
  pct-sizing path never had a `min_lot` raise, so under a rule
  `round_up` raises a sub-minimum pct-sized volume pre-cap too —
  `round_up` means "raise to the minimum", not a bit-exact replay of
  either legacy path.
- **signal replay / live**: `risk_per_trade_pct` maps to
  `RiskConfig.max_risk_per_trade`; the exposure request maps to
  `RiskConfig.max_total_exposure`. `RiskConfig.max_notional_per_trade`
  stays `None` when unset and each path resolves it: live deployments take
  `DEFAULT_MAX_NOTIONAL_PER_TRADE` (1.0) clamped by the broker maximum via
  `effective_max_notional_per_trade`; signal replay takes the declared
  `max_leverage` bound (`effective_max_leverage`, fail-closed 1x) — the
  same "bounded by leverage" rule the native engine applies.
  **Direct `RiskEngine` callers** (signal bots, external integrations) that
  pass no `max_notional_per_trade` caller ceiling and leave the config unset
  resolve to `DEFAULT_MAX_NOTIONAL_PER_TRADE` (1.0) — the fail-closed
  fallback inside `calculate_position_size`; callers wanting the leverage
  bound must pass `math.inf` or the resolved leverage explicitly.
  Signal replay additionally applies the same aggregate free-margin rule
  as the native engine (#240/#347): total open notional — each position
  marked at its symbol's latest close — may not exceed
  `equity × max_leverage`, where `L` is the operator-declared
  `max_leverage`. **When `max_leverage` is unset the aggregate bound
  fails closed to 1× equity**: a multi-position replay with default
  settings (`max_notional_per_trade` ≤ 1, `max_positions` > 1) can
  therefore refuse or clamp later entries that earlier versions would
  have taken — there was no aggregate bound in replay before #387.
  This matches the native engine's unset-`max_leverage` → 1× behaviour.

**ATR sizing distance (native, backtests only).** When an entry bar carries
no finite stop level — no `stop_loss`/`sl_price`/sizing-only stop and no
`stop_distance` cell at all — and the strategy publishes an `atr*`-prefixed
signal, the first such column's value on that bar supplies the sizing
distance verbatim (`stop_distance = ATR`, multiplier 1.0), the same rule
the removed vectorbt adapter applied (#484 follow-up). "No `stop_distance`
cell" means absent (missing or NaN): a *present* non-positive distance
(`0.0`, `-1.0`) is the documented "no distance" idiom and does NOT arm this
fallback — it suppresses it exactly as the pre-#601
`stop_distance is None` gate did, while a boolean, unparseable or
infinite distance refuses the order outright. The distance is
sizing-only: it never
becomes `order.stop_loss`, so no protective stop is armed from it. The same
distance also feeds the fallback *exposure* stop when `allow_fallback_stop`
is on, so aggregate open-risk is measured at the declared sizing distance —
coherent with the quantity sizing produced. This applies to `TradeEngine`
runs (backtests); the live internal runner sizes through its own path and
is unchanged.

## Fill prices feeding sizing and PnL (owner decision 2026-11-13)

Sizing is anchored on the price a position actually fills at (§ "entry"). The
exit side of that rule changed on 2026-11-13 and **supersedes** the earlier
"stop/TP always fill at the level" and "signal exits fill at the signal bar's
close" rules in any older text:

- a stop-loss / take-profit fills at its **level on an intrabar touch**, but at
  the bar's **open** when the bar opens beyond it (gap) — a gapped stop can
  therefore lose more than the sized risk (`risk_per_trade_pct` bounds the
  *planned* loss at the stop level, not a gap), exactly as at an MT5/live broker;
- a signal exit fills at the **next bar's open**, like an entry; a signal on the
  last bar is closed by the end-of-data close and flagged.

Details and per-engine mapping: `docs/cross-engine-backtest-contract.md` §1,
§3 and §5.

## Sizing equity vs reporting equity

Sizing draws on **realized cash** (`initial_capital` + closed-trade net PnL;
`TradeEngine._sizing_equity`): unrealized profit is not spendable and a paper
drawdown does not shrink new positions. The **reporting** equity curve that
feeds drawdown / Sharpe / volatility is separate and **mark-to-market** on the
native engine, so an open position's drawdown is reported even though it never
changes a position size. See `docs/cross-engine-backtest-contract.md` §4b.
