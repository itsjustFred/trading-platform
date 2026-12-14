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
is *consistent* with this basis without being able to decide it).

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
daemon resolves it through the adapter's `get_max_leverage`, the native
engine uses `max_leverage`).
`max_leverage` is a separate multiple of equity and is not a
fraction-valued exposure field: it is the broker maximum leverage for the
account/asset. An unset value means an unknown maximum, and the fallback is
per engine: native clamps to 1x (#347) and refuses a
`max_position_exposure_pct` above 1 rather than honouring per-position
leverage the aggregate rule cannot see.

| Name | Layer | Meaning (Decision Record, verbatim) |
|---|---|---|
| `max_position_exposure_pct` | `BacktestConfig` field, CLI `--max-position-exposure-pct` | **Position-size semantics**: the maximum notional of ONE position as a fraction of equity (e.g. `0.2` = a single position may reach 20% of equity). Not an aggregate-portfolio limit and not a loss budget. |
| `risk_per_trade_pct` | `BacktestConfig` field, CLI `--risk-pct` | **Maximum loss per trade**: the maximum fraction of equity a single trade may lose if its stop is hit. Sizing derives quantity from the actual stop distance: `qty = (equity × risk_per_trade_pct) / |entry − stop|`. |
| `max_total_exposure` | `risk.RiskConfig` field (live + native risk engine) | **Aggregate exposure limit**: the maximum total open exposure as a fraction of equity. |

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

*Post-#318 the native engine is the only backtest engine; "live" below is
the live-trading path, not a selectable backtest engine.*

- **live**: `risk_per_trade_pct` maps to
  `RiskConfig.max_risk_per_trade`; the exposure request maps to
  `RiskConfig.max_total_exposure`. `RiskConfig.max_notional_per_trade`
  stays `None` when unset and the live path resolves it to
  `DEFAULT_MAX_NOTIONAL_PER_TRADE` (1.0) clamped by the broker maximum via
  `effective_max_notional_per_trade` — fail-closed 1x.
  **Direct `RiskEngine` callers** (signal bots, external integrations) that
  pass no `max_notional_per_trade` caller ceiling and leave the config unset
  resolve to `DEFAULT_MAX_NOTIONAL_PER_TRADE` (1.0) — the fail-closed
  fallback inside `calculate_position_size`; callers wanting the leverage
  bound must pass `math.inf` or the resolved leverage explicitly.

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

Details: `docs/cross-engine-backtest-contract.md` §1, §3 and §5.

## Sizing equity vs reporting equity

Sizing draws on **realized cash** (`initial_capital` + closed-trade net PnL;
`TradeEngine._sizing_equity`): unrealized profit is not spendable and a paper
drawdown does not shrink new positions. The **reporting** equity curve that
feeds drawdown / Sharpe / volatility is separate and **mark-to-market** on the
native engine, so an open position's drawdown is reported even though it never
changes a position size. See `docs/cross-engine-backtest-contract.md` §4b.
