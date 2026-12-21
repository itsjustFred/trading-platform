# Money-Path Semantics — Cleanup 16-D1 Decision Records

Baseline: `6caf461` (tag `cleanup-baseline-2026-08-26`). Sub-issue #39.
Each record names the finding from the parent issue (#16), the behavior change,
and the conformance test that pins it.

## D1 — Signal-row merge is element-wise (F20)

**Before:** `TradeEngine.run` merged the OHLCV bar with the signal row via
`pd.concat([row, signal_row])` — a *vertical* stack producing a row of length
`len(row) + len(signal_row)` with duplicated labels. Any signal/indicator named
like an OHLCV column (`close`, `high`, `low`, `open`) made the OHLCV lookups
ambiguous; a colliding `close` crashed `_create_order` with a hard
`TypeError: float() argument must be … not 'Series'` (worse than the reported
silent corruption).

**Decision:** the merge overlays the signal values onto the OHLCV row
element-wise, aligned by label (`row.combine_first(signal_row)`). OHLCV labels
keep their authority; signal-only labels (direction, stop levels, meta
columns) are added. A signal column named like an OHLCV column cannot shadow
the price data.

**Pinned by:** `tests/test_engine_behavior.py::TestSignalMergeElementWise`.

## D2 — Sizing capital excludes unrealized PnL (F21)

**Before:** `TradeEngine._calculate_position_size` sized from
`self.equity = initial + realized + unrealized` — open positions' paper profit
compounded into the next entry's quantity, and paper drawdown shrank it.

**Regression found in #190 and re-fixed there:** the 16-D2 structural split
(`runner/engine.py` → `runner/engine_pkg/`) dropped `_sizing_equity` and
reverted every sizing call to `self.equity`. The two F21 tests stayed green only
because creation sizing runs *before* the bar's `_update_equity`, so the
mark-to-market figure they compared against lagged one bar and happened to be
realized in that fixture. The fill-time re-size added in #190 removed the lag
and exposed it. `_sizing_equity` is restored (initialised in `__init__`,
refreshed in `_close_partial` and `_finalize_position`, and used by
`_calculate_position_size` / `_current_risk_exposure`).

**Decision:** sizing draws on `_sizing_equity = initial_capital + realized_pnl`
(realized cash only). `self.equity` remains the mark-to-market *reporting*
equity for the curve. Sizing is therefore indifferent to open-trade
fluctuations: unrealized profit is not spendable, and unrealized loss does not
shrink new positions. Every sizing input reads that one basis — the risk
engine's `account_balance`, the notional/exposure caps
(`_sizing_equity × max_position_exposure_pct`), the aggregate-exposure
denominator
(`_current_risk_exposure`) and `equity_at_entry`, the recorded basis the
multi-symbol shared-equity replay (`replay_shared_equity`) divides the
quantity by — that replay accumulates realized PnL only, so a mark-to-market
`equity_at_entry` would rescale a realized-cash quantity by a reporting
denominator. The one exception is the #347 free-margin leverage check,
which reads mark-to-market equity and used margin by design (MT5-style
margin) — it is a clamp on the sized quantity, not a sizing basis. Each
order carries the basis its own quantity was computed from,
so the recorded figure is the fill-time basis for an order that is re-sized at
fill and the creation-time basis for the fallback-sized MARKET order that
keeps its creation quantity under the D4 exception.

`_sizing_equity` is recomputed by `_refresh_sizing_equity()` when a position is
opened, at every partial close and when a trade is finalized. What it holds
back is exactly the cost the fee model has already **incurred** for every
still-open position, and nothing it has not (`_close_partial` books exit legs
gross; the whole round-trip fee only leaves the ledger at finalization):

- the **entry leg on the position's original quantity**, plus the per-trade
  surcharge — owed from the moment the position was opened, which is why a
  position that has not exited yet holds it back too; and
- the **exit leg of every leg that has already closed**, priced at that leg's
  own fill price.

The exit leg of the still-open remainder is a *future* cost and is deliberately
not held back: sizing may not be reduced by a fee the position has not
incurred. Because `fee_for_trade == entry_fee + exit_fee`, the held-back
figure and the fee charged at finalization meet there exactly.

**Basis parity (#262):** D2 decides the basis. Neither reference marks open
positions to market for sizing, so they are *consistent* with it — but they
cannot distinguish the two bases, because none of them ever sizes while a
position is open:

- **MT5 (basis-independent fixed cash):** the EA's `CalculateLotSize`
  (`strategies/intraday_volatility_breakout/mt5/IntradayVolatilityBreakout.mq5::CalculateLotSize`)
  sizes from the `Fixed_Risk_Amount` input
  (`strategies/intraday_volatility_breakout/mt5/IntradayVolatilityBreakout.mq5::Fixed_Risk_Amount`)
  — a fixed cash amount — and never reads
  the account value at all (no `AccountInfoDouble`, `ACCOUNT_BALANCE` or
  `ACCOUNT_EQUITY` anywhere in the EA), so its lots are the same on either
  basis. The repo's MT5 sizing code matches that: lots come from
  `fixed_risk_amount` (`scripts/regenerate_mt5_parity_artifacts.py::_mt5_raw_lots`),
  with a 2% default stop distance when the report
  carries no stop — the fixed-risk branch is taken whenever that
  distance is positive. Its only equity-denominated branch is the
  degenerate non-positive-distance fallback `equity / entry_price`,
  and that `equity` starts at the starting capital and is credited
  with a *closed* trade's PnL at its exit — realized cash (all inside
  `scripts/regenerate_mt5_parity_artifacts.py::_build_trades`). The
  script pairs one entry with one exit (`entry_indices` / `exit_cursor`), so
  it never sizes while a position is open either.
- **vectorbt (credited only at the close; adapter removed in #484):**
  `runner/engines/vectorbt_adapter.py`'s `_process_symbol`
  seeds `equity = config.initial_capital` and credits `pnl - fees`
  at each close, so `_size_trade`'s sizing basis is realized cash;
  its `trade.meta["risk_math"]["equity_at_entry"]` records that same figure.
  The runner holds one position at a time (`in_trade`)
  and has no partial exit, so it never sizes while a position is open.

**Therefore the references are consistent with realized cash but cannot decide
between realized cash and mark-to-market** — in both, the two figures are equal
at every moment a sizing decision is taken (no open position, hence no open
mark), and MT5 could not even express a mark-to-market basis because it reads
no account value. What decided D2 is the requirement itself: an open position's
paper profit is not spendable and an unrealized drawdown is not a realized
loss, which only the realized basis states directly.

**Partial-exit timing vs. the multi-symbol replay (documented divergence):**
`_close_partial` credits a partial leg to `_realized_pnl` (and hence to
`_sizing_equity`) the moment it closes, while `replay_shared_equity`
(`runner/engines/_shared.py`) credits a trade's PnL to its shared ledger only
at that trade's **last** exit (`_release_through`, before the next entry;
a trade whose entry and last exit share one stamp is credited before the
next *strictly later* entry, so every entry at that stamp sizes from the
pre-round-trip equity, #659).
So a symbol's own run already books the first leg's cash into a later entry's
basis, while the replay does not credit it until the whole trade is out: the
per-unit coefficient `quantity / equity_at_entry` therefore stays exact only
for the run that produced it, and a cross-symbol replay reproduces *quantities*
rather than matching cash step for step. Accepted, not papered over — the
alternative (credit nothing until the last exit) would let partial proceeds
compound into entries that the ledger had not received.

**Scope note:** F21 also flags the hidden per-call sizing protocol
(`fixed_risk_amount`, `tick_value`, `lot_step`, `min_lot`, `max_lot`,
`cap_fixed_risk_by_leverage` read straight from `config.parameters`). That
protocol is **deliberately untouched** here — it is a deliberate MT5-alignment
interface (see `validation/risk/` and `docs/mt5_html_report.md`), documented rather than
removed; only the equity base it reads was wrong and is fixed.

**Leverage/margin check moved to free margin (#347):** the maintainer
decisions on #267/#240/#329 resolved the open question this branch left —
the leverage cap is no longer denominated in realized cash. It is now
MT5-style: an order's margin (notional / `max_leverage`, the broker maximum
for the account/asset; unknown → 1x) must fit **free margin** =
mark-to-market equity − margin already used by open positions, marked at
the sizing price. An order that would need more leverage than the broker
maximum is clamped down (floored to `lot_step` when the leverage cap binds)
instead of refused. #329 (open) proposes live pre-submit caps judging
against `broker_leverage × equity` without used margin; #359 tracks
moving them to the same free-margin rule — backtest and live do NOT yet
apply the identical rule. The
mark-to-market equity here is the *margin-check* input only — the sizing
target, the exposure cap and the aggregate-exposure denominator all stay on
realized cash. Pinned by
`tests/test_engine_behavior.py::TestFreeMarginLeverageCap`.

**Pinned by:** `tests/test_engine_behavior.py::TestSizingEquityExcludesUnrealizedPnl`.
The two original scenarios are basis-blind (the first entry fills at the next
bar's open, so its paper PnL only reaches equity on the bar the second entry is
sized — *after* that bar's sizing call). The class therefore also pins the
scenarios where a position is open and already marked when the next entry is
sized: `test_open_paper_profit_does_not_grow_next_entry`,
`test_open_paper_loss_does_not_shrink_next_entry`,
`test_recorded_equity_at_entry_is_the_sizing_basis`,
`test_recorded_basis_follows_the_surviving_quantity`,
`test_resized_order_records_its_fill_time_basis`,
`test_resized_limit_order_records_its_fill_time_basis` and
`test_aggregate_exposure_denominator_is_realized_cash`. The held-back fee rule
is pinned by `test_entry_fee_is_owed_before_the_first_exit` (a position with no
exit yet still owes its entry leg), `test_partial_exit_fees_are_not_spendable_while_owed`
(only the incurred legs are held back, on hand-computed figures) and
`test_finalized_fees_are_not_held_back_twice` (a closed trade's fee is already
in the ledger), with the per-leg additivity contract pinned in
`tests/test_fees.py`.

## D3 — Engine risk policy is not strategy-configurable (F22)

**Before:** `TradeEngine` read `max_positions` out of
`config.parameters` — any strategy parameter silently rewrote engine-level
concurrency risk policy.

**Decision:** the concurrent-position limit is the module constant
`TRADE_ENGINE_MAX_POSITIONS = 5`. The concurrency limit specifically can no
longer be reached from strategy `parameters`. Scope note: the MT5-alignment
sizing protocol (`fixed_risk_amount`, `tick_value`, `lot_step`, …) is still
read from `config.parameters` by design — that is a strategy-facing sizing
interface, documented in D2, not a risk-policy rewrite.

**Pinned by:** `tests/test_engine_behavior.py::TestMaxPositionsPolicy`.

## D4 — Every order is sized exactly once, at fill (F23)

**Before:** MARKET orders were sized at creation (signal-bar close) and
re-sized at the next-bar-open fill; LIMIT/STOP/STOP_LIMIT orders kept their
creation-price estimate forever.

**Decision (documented policy):** orders size once, at the price they
actually fill. MARKET re-sizes at the next-bar open (creation sizing is only
the pending estimate); LIMIT/STOP/STOP_LIMIT re-size from their fill price
at fill (the level, or the bar open for a stop that gaps through — for a
LONG that open fill is the ask a MARKET buy pays — `open + spread` on a
one-sided frame, the bar's `ask_open` on a two-sided one since #472). Quantities
across order types are now computed from the same rule:
quantity = sizing rule evaluated at the fill price.

**Superseded (#190):** the original record carried one exception — a MARKET
order **without any stop** kept its creation-time (signal-bar close) estimate
because it was said to have "no fill-time risk input". That premise is false:
a stopless order has a documented fill-time risk input, the fallback stop
(`allow_fallback_stop` / `RiskConfig.fallback_stop_pct`, see
`docs/live-risk-consistency.md`), which the risk engine derives from the entry
price it is handed — and `docs/cross-engine-backtest-contract.md` §4 documents
that fallback as "2% of entry". Keeping the exception also breached the
documented notional cap: the cap is `equity * leverage / fill`, but the quantity
came from the signal close, so a gap between them sized a position beyond the
cap (#189's `gap_up_at_fill` repro: 103.4k notional on a 100k equity / 1x cap;
vectorbt and the differential reference both cap it). MARKET orders therefore
re-size at the fill like every other order type, fallback stop included, and
the fallback stop level recorded in `trade.meta` is anchored to the fill.

**Scope note:** F23 also lists the O(n) intrabar replay
(`engine.py` `iterrows()` window per bar instead of searchsorted). That is a
performance facet, deliberately **not** addressed here — this branch is
behavior only; the perf fix lands with the structural cleanup (16-D2) to keep
the golden-master diffs reviewable.

**Pinned by:** `tests/test_engine_behavior.py::TestOrderTypeSizingSemantics`
(LIMIT and STOP re-sized at their fill price, and the stopless MARKET order
sized at the fill price with the fallback stop anchored to it — no exception).

## D5 — Stats definitions are environment-independent (F17)

**Before:** with quantstats installed, `total_return` was the compounded
product of resampled daily returns and Calmar used that annualization; without
it, `total_return` was the equity-endpoint ratio and Calmar used an
inferred-frequency annualization. The same backtest JSON published different
Sharpe/Calmar/total_return on different machines.

**Decision:** one definition per metric on both paths — `total_return` is the
equity-endpoint ratio (`E_end / E_start − 1`); `calmar_ratio` = elapsed-time
CAGR / max drawdown; Sharpe/Sortino on daily-resampled returns annualized with
252 periods (quantstats when available, manual fallback otherwise). MaxDD and
duration are computed once, outside the branches. The F17 third facet — QS
installed but the daily series unresolvable, metrics silently 0.0 — is closed
by falling through to the manual 252-period path on raw period returns in that
case instead of staying at 0.0. The dead `_infer_periods_per_year` /
`_annualize_total_return` helpers of the old fallback path are removed.

> Update (#229): Sharpe/Sortino annualisation later moved to the asset-class
> convention — calendar-filled weekend/holiday rows dropped, then 252 for
> equities/FX/CFDs or 365 for 24/7 crypto (maintainer decision 2026-11-22);
> the sqrt(252) wording above records the D5 decision as made, not the
> current contract.

**Daily series includes the first trading day.** The daily equity build writes
an inception point at the window start (00:00) and a close at
`23:59:59.999999` of every day. Resampling to the *last* observation of each
calendar day therefore dropped the inception point whenever its day also
carried a close, so the first day's return never reached the series: three
trading days produced two daily returns, a first-day loss vanished, and
Sharpe/Sortino/PSR came out too high by an amount that depended on whether day
one happened to be a loss. The curve's first observation is that day's opening
equity and is now the base of its return; a day carrying a single observation
still yields no return rather than a synthetic flat one.

`daily_returns[*].equity` and the matching `EquityPoint.equity` are both
cent-quantised, so the two published views describe the same number at the same
instant instead of differing by up to half a cent per row. The running balance
itself stays exact — only the reported values are rounded — so a long window
does not accumulate a quantisation drift that would push its endpoint outside
the reconciliation gate, and each `return` is computed from the exact balance
before it is published beside the rounded equity.

**Pinned by:** `tests/test_stats.py` (existing suite, green on both paths — the
QS and fallback formulas provably share the total_return/Calmar computation),
plus `TestFirstTradingDayReturn` (3 trading days ⇒ 3 returns with the first-day
loss included; Sharpe and Sortino strictly lower than the collapsed series) and
`TestComputeStats::test_intraday_sharpe_uses_daily_returns_not_bar_density` (one
return per trading day, including the first).

## D6 — Risk-parity covariance uses asset prices first (F30)

**Before:** `_run_risk_parity_covariance_optimization` preferred
`_asset_returns_frame_from_base_result` (per-symbol trade-PnL pseudo-equity)
and only fell back to market data when fewer than two symbols had trades —
so with ≥2 traded symbols the market-data path never ran. Correlations
measured strategy-trade overlap, not asset co-movement, yet drove covariance
weights and universe selection.

**Decision:** the precedence is inverted. Market-data returns (asset prices)
are the primary covariance input; the trade-PnL pseudo-equity frame is the
explicit last-resort fallback when no market data is loadable, and its use is
visible in the payload (`risk_parity` section's return source is whichever
frame was selected).

**Pinned by:** `tests/test_optimizer_validation.py::TestRiskParityCovarianceSource`.

## D7 — No-trade trials cannot win the optimization (AC 2)

**Before:** no-trade trials returned the penalty `0.0` under
`direction="maximize"` — *beating* every honest trial with negative Sharpe,
so Optuna was steered toward parameter regions that avoid trading. An
all-failing study also raised an opaque Optuna error at `study.best_trial`.

**Decision:** a no-trade trial scores strictly below the worst completed
trading trial so far (margin −1.0; a large finite negative constant
`_NO_TRADE_PENALTY = −1e9` applies to the first trial) and keeps the explicit
`penalty_applied=True` marker. An empty study raises a plain
`RuntimeError("Optimization produced no completed trials …")`. Selecting a
no-trade trial is therefore impossible without the selection being an
explicit, visible penalty event.

**Pinned by:** `tests/test_optimizer_validation.py::TestNoTradeTrialsCannotWin`.

## D8 — Portfolio Sharpe is annualized (F36)

**Before:** `portfolio_optimizer._portfolio_sharpe_from_weights` returned the
raw per-point mean/std — not annualized, incomparable to `runner.stats`'s
Sharpe though both surface under the name "sharpe".

**Decision:** per-observation mean/std scaled by
`sqrt(periods_per_year)`, with the cadence inferred from the aligned equity
timestamps. Since #353 the periods-per-year is the *measured* observation
density of the combined curve's actual timestamps
(``runner.stats.return_periods_per_year``): crypto books measure ~365/366
calendar days, equity books their observed trading-day density, and mixed
books whatever the combined timestamps carry; unmeasurable timestamps fall
back to 252. Both `sharpe` and `oos_sharpe` in the payload are annualized.

**Pinned by:** `tests/test_portfolio_sharpe_annualization.py::TestPortfolioSharpeAnnualized`.

## D9 — Replay sizing marks open positions to market (F39)

**Before:** `SignalReplayAdapter` sized new entries from
`initial_capital + realized_pnl` (floor $1) — unrealized drawdown of open
positions was invisible to sizing, so entries opened *during* a drawdown were
sized as if nothing had been lost; sizing-time and reporting-time equity also
diverged.

**Decision:** sizing balance = `initial_capital + realized_pnl + unrealized
MTM PnL of open positions` (marked at the last bar ≤ the signal's fill time),
floored at $1 as before. Entries opened during a drawdown are no longer sized
as if nothing had been lost.

**Precision note (residual divergence):** the *reported* equity curve is
still a realized-PnL replay in exit order (same realized-only convention as
the other engines, D11). Sizing-time equity now includes unrealized PnL while
the curve does not — the two paths measure different capital by design, and
that is the documented distortion. Closing it fully (an MTM-marked replay
curve) requires the structural replay rework deferred to 16-D2.

> **Superseded (native reporting equity is now mark-to-market).** The native
> replay curve is built with `runner/engines/mtm_equity.py`, so sizing-time and
> reporting-time equity now measure the same capital on the native path (the
> frozen engines keep realized-only curves). See
> `docs/cross-engine-backtest-contract.md` §4b.

**Pinned by:** none — D9 governed the signal-replay engine, removed in #318
(its sizing test went with it). The surviving native sizing basis is the
realized-cash rule of D2, pinned by
`tests/test_engine_behavior.py::TestSizingEquityExcludesUnrealizedPnl`.

## D10 — vectorbt: max_leverage is an independent cap; sizing semantics (F35, F7)

**Before:** the leverage branch silently promoted a conservative
`max_leverage` to the position cap
(`if max_leverage < max_position_pct: max_leverage = max_position_pct`) and
its `if/elif` arms were behaviorally identical while logging "leverage used".

**Decision:** `max_position_pct` stays the per-position notional cap
(documented in `--help`); `max_leverage` is an independent, respected limit.
The binding notional is `min(position cap, leverage limit)`; the
`risk_underfilled` warning fires only when the risk target actually had to be
underfilled.

**Pinned by:** `tests/test_vectorbt_sizing_semantics.py` `TestLeverageSemantics`
(file removed with the vectorbt engine in #484; the native sizing pin lives in
`tests/test_engine_contract.py`).

## D11 — vectorbt total_bars and equity-curve semantics (F6, F5)

**Before:** `meta.total_bars` carried the **trade count**; the portfolio curve
credited PnL at `trade.entry_time` (the simulator credits on close) — the
persisted curve described a trajectory never traded.

**Decision:** `total_bars` is the loaded bar count across symbols (same
contract as the engines then had). The portfolio curve is a realized-PnL curve
over **exit** time, replayed in exit order (documented limitation: not an
intraday mark-to-market path — per-symbol sizing compounds from shared
capital and summing those paths would multiply capital by symbol count).
(Historical note: the pynecore adapter this compared against was removed in
#318.)

> **Superseded (D11 curve semantics, native path).** The "realized-only,
> drawdown/Sharpe describe the realized portfolio" limitation was a defect: a
> 40 % crash inside one long hold reported `max_drawdown_pct == 0` and real
> runs under-reported drawdown by roughly 2x. The native engine now persists a
> mark-to-market portfolio curve (`runner/engines/mtm_equity.py`; one point per
> bar, fees at the final exit, last point == capital + Σ net PnL, so total
> return is unchanged). The frozen engines keep realized-only curves. The
> balance drawdown stays available as `max_drawdown_realized_pct`. Pinned by
> `tests/test_mtm_equity.py`. See `docs/cross-engine-backtest-contract.md` §4b.

**Pinned by:** `tests/test_vectorbt_sizing_semantics.py` `TestTotalBarsIsBarCount`
and `TestPortfolioEquityCurveSemantics` (file removed with the vectorbt engine
in #484).

## D12 — `--max-position-pct` semantics (F7) — defused, not renamed

The finding documents three meanings (native risk-policy exposure, vectorbt
per-position cap, CLI per-position help). The **rename to
`max_position_exposure_pct` happens in #41 / PR #64** and is deliberately NOT
done here. This branch defuses the ambiguity:

- the CLI help documents the per-position notional-cap semantics explicitly
  (and that it is neither a risk-policy exposure limit nor a leverage grant);
- the vectorbt sizing no longer folds `max_leverage` into the position cap
  (D10), so the flag has one behavioral meaning per consumer, documented;
- the native engine's mapping of the flag onto its single-symbol risk
  engine's exposure limit is commented at the construction site.

A dedicated test pins the vectorbt meaning (`TestLeverageSemantics`); the
rename in #64 will carry the unification.

## Golden-master diffs

Deterministic A/B (`/home/ubuntu/tmp/golden_master.py`, 2 symbols × 300 hourly
bars, SMA 5/20; left = baseline `6caf461` checkout, right = this branch):

| Metric | native before | native after | vectorbt before | vectorbt after |
|---|---|---|---|---|
| trade_count | 4 | 4 | 4 | 4 |
| total_pnl | 57340.16 | 57340.16 | 54798.56 | 54798.56 |
| quantities (first 4) | 995.02/995.02/1128.68/1128.68 | unchanged | 990.10/990.10/1117.54/1117.54 | unchanged |
| drawdown | not directly captured (curve diff below) | — | — | — |
| vectorbt total_bars | **4 (trade count)** | **600 (bar count)** | — | — |
| vectorbt first curve point | entry-time 2024-01-05 05:00 | exit-time 2024-01-07 07:00 | — | — |

Trade count, PnL and per-trade quantities are **identical** on this fixture:
the multi-symbol/no-parallel-position scenarios where D2/D4 shift sizing are
covered by the deterministic regression fixtures instead (this fixture opens
at most one position at a time, so realized-only vs MTM sizing coincide).
The changed fields (vectorbt `total_bars`, curve timing) are exactly the
documented semantics fixes.

## D8 appendix — annualization cadence

`_infer_portfolio_periods_per_year` annualises at the measured observation
density of the aligned equity curve's actual timestamps (#353,
`runner.stats.return_periods_per_year`): each consecutive equity pair is
one return observation stamped at the later point, and the density is the
interval count over the span measured in calendar years (365, or 366
across a leap day) — intervals, not a padded day-count, so an hourly
curve measures ~8760/8784 and a weekly curve ~52 rather than a biased
span ratio. A calendar-daily crypto book therefore measures ~365/366, a
business-day equity book its observed trading-day density (~250-262
depending on the calendar), an intraday book its measured intraday
density, and a mixed book whatever the combined timestamps carry. When
the timestamps carry no usable cadence the fallback is 252. There is no
artificial ceiling: clamping an intraday curve's period count (the
earlier `252 × 4` ≈ 1008 cap) would understate the annualization. Note
this measured density is deliberately NOT the convention `runner.stats`
uses for its own reported Sharpe, which keeps the fixed #229
asset-class factors (252 equities/FX, 365 all-crypto): an FX book
therefore annualises ~1.6% higher here than in the reported stats, and a
leap-year crypto book 366 vs 365. Sub-hourly curves still need enough
bars for the per-observation mean/std to be meaningful, which is a
sample-size question the cadence cap never addressed.

## D11 appendix — vectorbt bar-count reload

`VectorbtAdapter.run` re-loads each symbol's OHLCV once after the per-symbol
processing loop purely to count bars for `meta.total_bars` (F6). The count
could be threaded out of `_process_symbol` instead; the second read is
bounded by the same parquet pages the loop just touched and keeps
`_process_symbol`'s signature (and its ProcessPoolExecutor pickling surface)
unchanged. Revisit when 16-D2 touches the adapter.

## Changelog note for consumers of the metric definitions (D5)

As of Cleanup 16-D1 the following definitions changed for runs produced by
this code (older persisted artifacts keep their original numbers):

- `total_return` is the equity-endpoint ratio (`E_end / E_start − 1`). The
  pre-16-D1 QuantStats path published the compounded product of resampled
  daily returns, which differs from the endpoint ratio on curves with
  intraday swings (e.g. 100k → 90k → 111k same day → 121k next day:
  endpoint 0.21, daily product 0.09).
- `calmar_ratio` divides elapsed-time CAGR by max drawdown on BOTH paths.
- Portfolio-optimizer `sharpe`/`oos_sharpe` are annualized (F36); values
  produced before 16-D1 are per-observation and ~15.9x smaller on daily
  curves.
- `sharpe_ratio`/`sortino_ratio` are annualized with `sqrt(periods)` on
  daily returns, on both code paths, where `periods` is the asset-class
  convention (#229 maintainer decision 2026-11-22): calendar-filled
  weekend/holiday rows — days the venue was closed, whose forward-filled
  equity can only produce a zero return — are dropped before the ratio is
  computed, then 252 applies for equities/FX/CFDs and 365 for an all-crypto
  (24/7) book, published as `equity_return_periods_per_year`. Trading days
  come from `shared.venue_calendar` resolved from the run's symbols,
  source and asset-class metadata; an unresolvable venue falls back to the
  Monday–Friday grid and is never treated as 24/7. When the equity curve's
  timestamps cannot be
  parsed the observation spacing is unknown, so the annualisation factor is
  unknown: Sharpe, Sortino and PSR are listed in `undefined_metrics` (and
  published as `0.0`, the repo's convention for an undefined metric) and
  `extras.equity_return_frequency` carries the reason
  (`unknown:unparseable_equity_timestamps`). The p-value is a t-test on the raw
  observation returns, independent of the period, and stays defined.
  History: that path first passed `annualization_factor=1.0`, publishing a
  per-observation ratio under the name "Sharpe" (a daily 3.2 reported as 0.20);
  an intermediate fix annualised the raw bars with `sqrt(252)` on the unstated
  assumption that they were daily, which overstates hourly bars and understates
  weekly ones with nothing in the payload to say so. Declaring the ratios
  undefined is the only answer that does not publish a guessed number.
- **Ruin (#132).** The equity curve is cut at the FIRST point (in time order,
  inclusive) whose equity is `<= 0`, non-finite (NaN/inf), or unreadable
  (`None`, text that is not a number, an integer outside float64 range -
  #139/#250): `ruined` is `true` and `ruin_time` is that point's `time` string
  as given. A non-positive or non-finite account is not a tradeable path, and
  neither is a value no metric can read, so both fail closed instead of
  skipping the point and publishing the pre-ruin subset. `total_return` and max
  drawdown are computed from the truncated curve, so a later "recovery" cannot
  rescue them. An unreadable point is normalised to NaN in the truncated slice
  and a readable number stored as text (`"101000"`) is coerced, so downstream
  arithmetic sees a float and never the raw stored type.
  `sharpe_ratio`, `sortino_ratio`, `psr`, `p_value`, `cagr` and `calmar_ratio`
  are published as `null` (not `0.0`) and listed in `undefined_metrics`: a
  series that ends in ruin has no meaningful risk-adjusted ratio or annualised
  growth rate, and the old behaviour (dropping returns after the zero)
  published the ratios of the pre-ruin subset. When the terminating point is
  non-finite the endpoint figures are unmeasurable too: `total_return`,
  `total_pnl` (trade-less runs) and `max_drawdown_pct` are `null` and listed in
  `undefined_metrics` instead of the NaN/inf the endpoint arithmetic produces -
  which is neither a measurement nor valid JSON. A *finite* ruin keeps them
  (the endpoint ratio is about -1.0: the final equity is known). Non-ruined
  runs carry
  `ruined: false`,
  `ruin_time: null`. Optimizer trials whose target metric is `null` get the
  no-trade penalty and can never be selected as best. Backtest metadata rows
  read `ruined` from the stored stats; artifacts saved before the flag existed
  (no `ruined` key) are checked against their persisted equity curve, and any
  non-positive or unreadable point marks them ruined (logged), so the
  live-deployment gate covers the historical corpus. A legacy artifact with no
  stored curve cannot be checked and is read as not ruined.
- A *reconciling* engine curve is compacted to one point per **calendar** day,
  not per observed day. A curve that observed only 01-05, 01-08 and 01-09
  produced three returns for an eight-day window, so a multi-day move was
  annualised as if it had happened in one day (~2x here, and the factor grew
  with the gap). `daily_equity_curve` and `daily_return_count` now describe the
  same window as the calendar fill, with an explicit flat point for every day
  the engine did not observe. Artifacts that compare `daily_return_count`
  across code generations are not comparable.
  The first day of the window is a day like any other: a ten-day window
  publishes ten returns on either path (an earlier engine-path build anchored
  its gap fill on the opening midnight and published nine, which moved Sharpe,
  Sortino and PSR with whichever path adopted the curve). The opening point and
  the first day's close are distinct instants (the close is stamped one
  microsecond after the opening point when the engine stamps it at the same
  midnight), so no timestamp is published twice, and
  `daily_returns[i]["equity"]` is the cent-quantised value of the matching
  curve point on both paths.
- The reconciliation gate grows with the trade count, so an adopted engine
  curve can legitimately sit a few dollars from the ledger on a long run. The
  accepted drift is published as `meta.data["engine_curve_reconciliation"]`
  (`expected_final_equity`, `engine_final_equity`, signed `drift`, `tolerance`,
  `trade_count`) instead of being absorbed silently.
- The engine-curve-vs-trades reconciliation gate is no longer a flat `$0.05`.
  It is `max(n·one cent, 8·n·2⁻⁵²·|expected|)` — derived from the cent
  quantisation the equity arithmetic actually performs, plus the float64
  accumulation term that grows with the account. Curves that were off by cents
  of accumulated per-trade rounding are now preserved instead of silently
  discarded; the endpoint-only rejection is unchanged. The two terms are
  combined with `max`, not addition, so a single-trade run keeps the absolute
  one-cent cliff: the per-trade cent already contains that trade's own
  endpoint quantisation.

If a fresh run's metrics disagree with a persisted pre-16-D1 artifact, this
is the expected cause — re-run comparisons within one code generation.
