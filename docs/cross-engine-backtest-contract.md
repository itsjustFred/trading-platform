# Cross-Engine Backtest Contract

> **Engine status (#484, 2026-11-29).** Per
> `docs/adr/0002-native-single-strategy-engine.md`, `native` is the single
> strategy engine: every backtest path — single runs, grid / walk-forward /
> matrix optimization, portfolio, the API and the viewer — runs on it, and
> the `vectorbt` adapter has been removed. `pynecore` and the LEAN *run*
> path remain frozen (bug fixes only, no new features); LEAN becomes
> import-only. This contract covers native + signal replay (which serves
> recorded live/external signals, not strategy backtests) plus the frozen
> engines where they still exist. Selecting a frozen engine emits a
> `DeprecationWarning`.

Status: contract for the backtest engine adapters (`runner/engines/`), shared
primitives in `runner/engines/contract.py`, conformance tests in
`tests/test_engine_contract.py`; the 2026-11-13 fill semantics are pinned per
engine in `tests/test_realistic_fills.py`. The versioned job spec and the
`run_job` entry point that selects these adapters sit one level above this
contract — see `docs/backtest_job_spec.md`.

Every engine adapter — `NativeAdapter` (+ `TradeEngine`),
`PyneCoreAdapter`, `SignalReplayAdapter`, `LeanAdapter` — must satisfy the
facets below. The conformance suite pins them on a deterministic bundled
fixture, so a divergence shows up as a failing test, not as a silent parity
drift between engines.

### Removed engines

`VectorbtAdapter` was removed in #484: `native` is now the only strategy
backtest engine, so every backtest path produces native fills (including
ask-side fills on two-sided data, #483). Mentions of "vectorbt" below are
historical: they document semantics of stored `engine="vectorbt"` artifacts
that remain readable, and divergences that explain why consumers must still
accept the key spellings and curve shapes those artifacts carry. No code
path can select or run the vectorbt engine anymore.

Decision Records referenced below are from Cleanup 16-A (2026-08-31) and the
parent Cleanup 16 record.

> **Owner decision 2026-11-13 (realism / parity with MT5 and live brokers)
> supersedes two earlier fill rules.** (A) A stop-loss/take-profit fills at the
> *level* only when the bar touches it intrabar; a bar that **opens beyond** the
> level (a gap) fills at the bar's **open**. (B) A signal exit fills at the
> **next bar's open**, like an entry — not at the signal bar's close
> (D4 / A-M1 "Fill-zum-Trigger-Close" is superseded). Wherever the old text
> below is marked *superseded*, this decision wins. See §1 (Protective exits,
> Signal exits) and §5.

## 1. Fills

### Market entry

- **Convention: next-bar-open.** A signal produced on bar *N* executes on bar
  *N+1*, filling at bar *N+1*'s **open**.
- Native: orders created on the signal bar are filled by
  `_fill_pending_orders` only on a later bar (`i > created_index`), at
  `bar_open`. The same creation-index guard applies to the native engine's
  LIMIT/STOP/STOP_LIMIT pending-order branches (#288): a pending order may
  never fill on the bar whose close produced its signal. Pending STOP orders
  follow the 2026-11-13 gap rule: a bar that opens through the stop fills at
  the open (`max(open, stop)` LONG / `min(open, stop)` SHORT), while an
  intrabar touch keeps the stop price. STOP_LIMIT applies the open fill only
  when the bar opens through the stop AND the resulting limit is marketable
  at that open; a plain LIMIT keeps the conservative level fill (no
  favourable-gap price improvement). A gap-through open fill is marketable,
  so it fills at the open on the side the order trades on (#472): a LONG
  buys the ask (the bar's `ask_open`, or `open + spread`/`spread_price_col`
  on a one-sided frame), a SHORT sells the bid open — symmetric with
  MARKET entries; intrabar level fills and fills at a resting limit price
  carry no spread on top (the level is already denominated on the order's
  side).
  `ExecutionModelSettings.market_order_timing = "next_bar_open"` and
  `entry_price_side = "open"` document this on every native trade
  (`trade.meta["execution_model"]`, `trade.meta["entry_fill"]`).
  `trade.meta["entry_fill"]["price_side"]` names the price the entry fill was
  formed from: `"open"` (the execution model's `entry_price_side`) for MARKET
  fills and for a pending fill at the bar's open (a gap-through stop, a limit
  opening at or better than its level); `"stop"` for a STOP filled at its
  stop level on an intrabar touch; `"limit"` for a LIMIT filled at its limit
  level and for a STOP_LIMIT resting at its limit. The label is metadata
  only: the fill price is decided first and never depends on it. Pending
  fills on an expiry-clipped bar (`entry_expiry_time` inside the bar) are
  labelled by the triggering sub-bar's open-vs-level rule.
- Vectorbt: strategy output is shifted one bar by
  `_prepare_next_open_execution_data` and entries fill at the execution bar's
  open (`_resolve_entry_price`).
- Signal replay (documented exception, see §5): signals from external bots
  fill **same-bar at the signal bar's close**, because the replay works from
  signal payloads that arrive with a bar already closed. `trade.meta`
  records `signal_timestamp`, `fill_timestamp`, `fill_delay_seconds` and
  `slippage_bps` so the difference stays auditable.

### Unpriced fill bars (native)

A NaN OHLC cell is the missing-bar convention (`runner/engines/_shared.py::bar_price`):
comparisons against it stay False, so a level checked against that cell does
not trigger. That is per cell and per side: on a two-sided frame a level the
order trades on the ask is checked against the `ask_*` columns, so a NaN bid
cell does not suppress it while the ask is priced. A fill price that comes out
non-finite or not > 0 - an all-NaN bar, or a zero print - is refused with a
`ValueError` naming the bar, instead of booking a NaN entry or exit:

- an entry fill (`runner/engine_pkg/trading_engine.py::TradeEngine._fill_pending_orders`);
- any exit leg (`runner/engine_pkg/trading_engine.py::TradeEngine._close_partial`,
  #647): a parked signal exit landing on an all-NaN bar, or an end-of-data
  close on an unpriced last close. A NaN exit used to set `pnl=NaN`, which
  made realized P&L and every later equity point NaN and published the totals
  as null.

**What counts as an unpriced cell.** Three readers decide it for the native
engine - `runner/engines/_shared.py::bar_price` (whole bar; unpriced is NaN),
`runner/engines/_shared.py::intrabar_price` (intrabar sub-bar; unpriced is
`None`, "no chronology") and the ask-side reader
`runner/engines/_shared.py::_row_value` - and all three delegate to one
verdict, `runner/engines/_shared.py::_read_bar_cell` (#682), so they can never
disagree about a spelling:

- **unpriced**: exactly what pandas calls a missing cell - float/numpy `NaN`,
  `pd.NA`, `pd.NaT`, `Decimal("NaN")`;
- **a price**: any finite number, including a numeric string (`"100.5"`) or a
  `Decimal`;
- **refused** with a `ValueError` naming the field and bar: booleans, `+/-inf`,
  an absent (`None`) cell on the whole-bar and intrabar reads, and anything
  unparseable - including the *text* spellings of NaN (`"nan"`, `" NaN "`,
  `"-nan"`) and `Decimal("sNaN")`. A string in a numeric column is corrupt
  data, not a missing-bar marker, so the reader fails closed rather than
  trading on it or silently skipping the sub-bar.

The live money path has no unpriced concept: `shared/money.py::parse_money`
refuses every NaN spelling, and the carve-out above sits in front of it in the
bar readers only - it is not part of `parse_money`.

A `level` signal exit reads the exit bar's high/low through `bar_price` as
well (`runner/engine_pkg/trading_engine.py::TradeEngine._close_position`): an
unpriced high/low makes the level unreachable (market fill, flagged
`exit_level_unreachable`), a corrupt one refuses the run.

**A window with no price at all refuses.** Since #636 a run whose frame has a
required OHLC column (`open`, `high`, `low`, `close`) that is absent, or whose
every bar of it is NaN, is refused up front with a `ValueError` naming the
column(s) (`runner/engine_pkg/trading_engine.py::TradeEngine.run`), instead of
completing with no intrabar stop/TP and NaN excursions. That is the dataset
shape `shared/ohlcv_store.py::read_frame` produces for a column a dataset
lacks. Gapped data - some NaN bars in a present column - still runs under the
missing-bar convention above; one priced bar is enough. Pinned by
`tests/test_nonfinite_coercions.py::test_native_engine_run_refuses_every_required_ohlc_column_entirely_unpriced`.

### Pending entry orders (stop/limit entries, #525)

A native entry signal may rest as a pending order instead of filling at the
next open. The signal contract, all optional except `entries`:

- `entry_order_type`: `"market"` (default), `"stop"` or `"limit"`,
  case-insensitive (`OrderType.STOP_LIMIT` exists engine-side but is not
  requestable from a signal). An explicit `entry_stop` level with no
  explicit type implies `"stop"` — the vectorbt-era spelling `entry_stop`
  maps to a stop entry at that level (maintainer decision on #511: MT5
  parity).
- `entry_price`: the pending level for `stop`/`limit`. `entry_stop` is the
  stop-only legacy alias; `entry_price` wins when both are usable. A pending
  type without a usable level refuses loudly.
- `entry_expiry_bars`: whole number ≥ 1 — the order dies after N bars.
  `entry_expiry_time`: ISO 8601 timestamp — the order dies AT that instant;
  offset-aware values keep their instant and naive values are read as UTC.
  Both may be given (earliest wins); MARKET orders ignore expiry. When the
  expiry instant falls strictly inside a bar, only the pre-expiry part of
  the bar may fill: with intrabar data the first pre-expiry triggering
  sub-bar fills under the same open/level rules; without intrabar data the
  bar is excluded entirely (its pre-expiry part cannot be isolated) and
  the order expires — the whole expiry bar never fills.

Fill semantics:

- A pending order may **never fill on its creation bar** — the earliest fill
  is the next bar (`i > created_index`), same guard as MARKET orders.
- A buy stop/limit triggers and fills on the **ask** side of the bar; a sell
  on the **bid** — on a two-sided frame the ask/bid ranges, on a one-sided
  frame the canonical range (ask = bid, or bid + `spread_price_col`).
- STOP fills at the level on an intrabar touch, or at the bar's open on the
  order's side when the open gaps through (`max(open_ask, stop)` LONG /
  `min(open_bid, stop)` SHORT — the 2026-11-13 gap rule).
- LIMIT fills at the level, or at the open when the open is **better** than
  the level (a buy limit marketable below its price fills at the ask open;
  symmetric for sells) — favourable price improvement, never a worse fill.
- STOP_LIMIT keeps the existing trigger+limit same-bar rule.
- A fill bar can also carry the position's SL/TP: the A-H1 scoped
  `_check_stops` re-check covers positions opened by a pending fill. A
  pending entry can fill MID-BAR, so the re-check only sees prices AFTER
  the entry trigger: with intrabar data the eligible sub-bars start at the
  triggering sub-bar's timestamp (recorded as `entry_fill["trigger_time"]`;
  an open-side gap/better-than-level fill is stamped at the bar open, except
  on an expiry-clipped bar, where it is stamped at its triggering sub-bar);
  without intrabar data — or when no triggering sub-bar can be placed —
  the whole-bar check is the documented pessimistic fallback and the trade
  is counted in `result.stats["pending_entry_fill_bar_fallback"]`. MARKET
  fills open at the bar open and keep whole-bar semantics.
- The position's MAE/MFE on a mid-bar fill bar follow the same rule
  (reporting only — fills and P&L are untouched): with intrabar data the
  excursion is measured over the sub-bars from `entry_fill["trigger_time"]`
  onward (`runner/engine_pkg/trading_engine.py::TradeEngine._check_stops`
  and `runner/engine_pkg/trading_engine.py::TradeEngine._record_bar_excursion`),
  so prices printed before the entry do not count. The triggering sub-bar is
  counted in full, so the resolution is one intrabar bar: a trigger sub-bar's
  own pre-trigger part cannot be separated out. A stop/limit level fill is
  scoped even when it triggers on the bar's first sub-bar, so its excursion
  and its SL/TP re-check use the same sub-bar extremes. An open-side fill
  owns the whole bar and keeps the whole-bar excursion, unless expiry
  clipping made it trigger on a later sub-bar, in which case it is scoped
  from that sub-bar. Without intrabar data, or when the window is unusable,
  the whole fill bar stays in the excursion, as before.
  A scoped fill bar's excursion is recorded once, by the fill-bar check, at
  the entry quantity and capped at any exit level reached on that bar. An
  unscoped fill bar is additionally widened by the whole-bar pass at the
  quantity still open after the bar's exits. The quantity basis of a fill
  bar's MAE/MFE therefore depends on whether the fill was scoped.

Lifecycle:

- **One pending entry per symbol and side.** A new pending signal replaces
  the resting same-side pending order (the old one counts `cancelled`); an
  entry signal in the opposite direction cancels every resting pending
  entry — but only once the superseding order is actually created: a signal
  that fails validation or sizing leaves the resting orders alone. An
  `exits` signal also retires every resting pending entry (they count
  `cancelled`); orders created on the exits bar itself are not resting yet
  and keep their entry.
  MARKET orders never replace a same-side pending order, and in-flight
  MARKET orders are not pending entries: they are exempt from retirement.
- Sizing at creation is only an estimate computed against the pending
  level; `_fill_pending_orders` re-sizes at the actual fill price. A fill
  that cannot be sized (degenerate sizing stop, non-positive quantity,
  inverted protective stop) is skipped loudly and the order is consumed —
  the same drop-once semantics MARKET fills already had; it does not rest
  for a later bar. A signal carrying `stop_distance` but no protective
  stop level gets the same fill-time `stop_distance` → `stop_loss`
  conversion MARKET fills already had, so the opened position is never
  bare (sizing-only stops stay sizing-only).
- Reporting: `Position.order_type` carries `"stop"`/`"limit"`,
  `position.meta["entry_requested_price"]` records the requested level next
  to the realised `entry_price`, `entry_fill["trigger_time"]` records the
  intrabar timestamp the pending order triggered at, and
  `result.stats["pending_entry_orders"]` counts `filled` / `expired` /
  `cancelled` / `skipped` (end-of-data drains still-resting orders into
  `expired`; `skipped` counts fills consumed by the
  unsizeable/inverted-stop guards). `NativeAdapter` sums these counters
  across symbols onto `result.stats`, and
  `result.stats["pending_entry_fill_bar_fallback"]` counts the pending-entry
  trades whose fill-bar SL/TP check ran on the pessimistic whole-bar
  fallback. MARKET orders are not pending entries: one created on the
  final bar(s) has no next open to fill at and is dropped with a warning,
  not counted.

Live parity (#527): the internal strategy runner honours the same contract
on cTrader and Alpaca. A non-MARKET `entry_order_type` emits a resting-order
signal whose metadata carries the resolved level as the entry
(`theoretical_price`) plus `pending_entry_order_type` / `pending_entry_level`
/ optional `pending_entry_expiry_bars` + `pending_entry_bar_open` /
`pending_entry_expiry_time` (the contract lives in
`live_runner/pending_entries.py`). The entry gate validates the spec, checks
the level IS the resolved entry, and replaces the market-entry deviation
gate with a quote-freshness check — a resting level is meant to sit away
from the market, so deviation-vs-quote does not apply; pre-submit caps price
the order at the level. Adapters declare `pending_entry_order_types`: cTrader
submits STOP/LIMIT parents with the same relative SL/TP distances anchored
at the fill (a wall-clock expiry rides `GOOD_TILL_DATE`/`expirationTimestamp`;
a bar-count expiry is converted to an absolute instant at placement —
`bar_open + (expiry_bars + 1)` bars — so both die on the same runner-side
wall-clock sweep; the gate refuses a bar count above
`live_runner/pending_entries.py::PENDING_ENTRY_MAX_EXPIRY_BARS`, which would
overflow that instant, and the runner skips such an entry before building
it — a documented divergence: the engine accepts a larger `entry_expiry_bars`), Alpaca submits LIMIT parents only — its
bracket/OTO classes reject stop parents, so a stop entry would open
unprotected and is refused loudly at the gate's capability check, before
the crossed-stop market substitution can apply (an Alpaca stop pending is
refused whether or not its level is already crossed), and crypto stays
refused under the #241
split. Lifecycle mirrors the engine: a new pending entry supersedes every
resting pending for the symbol and a MARKET entry cancels only opposite-side
pendings — the runner cancels the superseded refs INSIDE the submission
section, immediately before ``adapter.submit_order`` and after every
validation and halt re-check (the engine retires only once the superseding
order exists; live chooses no-coexistence over keeping a stale pending
through a refused submit), skips the new entry when the cancel cannot be
proven complete, and
sweeps expiry on every evaluation pass — wall-clock expiry even without a
new bar. Documented divergences from the engine: on session-bound symbols
a bar-count expiry is converted on the NOMINAL bar grid, approximating
session gaps rather than counting trading bars (warned once per
deployment per symbol; operators who need the engine's exact semantics
there should emit
`pending_entry_expiry_time` instead), and cTrader's relative SL/TP
distances anchor at the fill, so the absolute levels can sit up to ~1 tick
tighter than the strategy's while the risk distance is preserved or
shrunk, never exceeded. An `exits` signal retires resting pendings created on earlier bars
via the same unfilled-entry cancel path as #382. Restart-safe: pending
entries persist as ordinary unfilled `live_signals` rows, so the working-
order narrowing, open-entry caps and kill-switch sweeps cover them — an
`entries`-mode halt cancels them by name via the dedicated pending-entry
sweep, and the `orders`/`flatten` `cancel_open_orders` sweeps see their
refs like any other working order.

### Protective exits (stop-loss / take-profit)

- Trigger sides: a LONG stop triggers when `low <= stop`; a LONG take-profit
  triggers when `high >= take_profit`; mirrored for SHORT — except that on
  a two-sided frame (`ask_*` columns present) the native engine triggers
  SHORT stops/TPs on the ASK range and buy-side pending orders on the ask
  range too (#472; the removed vectorbt adapter had an `ask_ohlc`
  opt-in). Native records this
  as `stop_trigger_side = "bar_low_high"` and
  `take_profit_trigger_side = "bar_high_low"`.
- Fill price (owner decision 2026-11-13, supersedes "always the level"): the
  protective **level ± the resolved slippage model** (#130 — with
  `slippage="none"` the level is exact; on a two-sided frame the level is
  already denominated on the exit's side — bid for LONG, ask for SHORT —
  so the bar-spread model adds nothing on top, #472) on an **intrabar touch** (the bar
  opens on the safe side and trades through the level later); the bar's
  **open** ± slippage when the bar **opens beyond** the level (gap through a
  stop — the worse price — or through a take-profit in your favour — the
  price actually available). An open exactly at the level fills at that
  price either way. The gap is the first event of the bar, so it also beats a
  later same-bar touch of the other level and needs no intrabar data. The
  entry bar is never a gap (the position was opened at that very open).
  Shared primitives: `contract.level_gapped_at_open` /
  `contract.level_fill_price` / `contract.resolve_protective_exit`; the
  gap-first ordering (gap through the stop, then gap through the target, then
  the stop-first range test) is implemented in native `_check_stops` and in
  signal replay's `_check_protective_exit_bar` (#287). The frozen vectorbt
  intrabar walk keeps level fills for protective exits (documented divergence;
  its `exit_order_type="level"` signal exits do honour gap → open, §2). PyneCore
  is frozen: its `_normalize_trade_exits` containment restates a
  level-violating leg to the recorded level only — no gap→open restatement
  (frozen engines get fail-loud guards only, ADR 0002).
  SHORT exits buy the ask (#472): on a two-sided frame the level is
  ask-denominated, so the gap fill is the bar's `ask_open` — no spread is
  added on top, it is already inside the ask price. A gap fill is a market
  fill, so a SHORT target gapped through fills at the ask open, which can
  be worse than the target level — realistic. When a
  trailing stop is active, native reports reason `trailing_stop`; otherwise
  `stop_loss`. Native names take-profit exits after the level name (`tp`,
  `tp1`, …); vectorbt and signal replay use `take_profit`. Consumers must
  treat both spellings as the same event class.
- Level aliases: `take_profit` and `tp_price` are two spellings of the SAME
  plain take-profit level (as `stop_loss`/`sl_price` are one stop). Both engines
  resolve the pair once, and both use the canonical-first order
  `risk.live.resolve_live_levels`, the validation comparison and the engine
  resolvers use (#237): when a row carries both, `take_profit` wins and
  `tp_price` is the fallback when it is absent, null or unusable. Native
  resolves it inside `TradeEngine._extract_levels`; vectorbt resolves it in
  `_find_indicator_series` (which alias series to read) and
  `_resolve_take_profit_price` (the entry-bar value), canonical spelling first,
  so the winner never depends on the order the strategy published them in.
  One alias pair must never become two levels: both would
  be named `tp`, so the row's single intended level filled as two take-profit
  legs that shared the `tp_pct` fraction, and the phantom candidate also took
  a share of the default `1/n` split (an explicit `tpN_pct` fraction is keyed
  by level name, so only the default denominator of the numbered levels
  changes).
- Unusable take-profit price: a level whose price is non-numeric, non-finite
  or `<= 0` arms no level in either engine. Live refuses the whole signal
  instead (`resolve_live_levels` raises, see `docs/live-risk-consistency.md`),
  so neither engine books a take-profit the market cannot price: a LONG level
  of `0` is reached by every bar. The stop pair is validated only by live —
  the stop feeds position sizing, so an engine-side refusal would change risk,
  not just exits.
- Last level rule: the LAST pending take-profit level takes the position's
  remaining quantity, so a ladder closes the position instead of leaving a
  dust remainder, and a single level closes the whole position (the same
  outcome a single live bracket order produces). A `fraction` below 1 on the
  last level therefore does not keep part of the position open; a strategy
  that wants a remainder held past its last level needs a later signal exit.
- Vectorbt has no bar-loop position model: protective levels are resolved on
  the entry bar and enforced through the intrabar walk (§3), where the gap rule
  applies per **sub-bar** (a sub-bar that opens beyond the level fills at its
  open; the entry bar's first sub-bar is exempt). Without intrabar data, exits
  happen on the scheduled signal exit and the levels are recorded in
  `trade.meta` (`sl_price`, `tp_price`) — vectorbt therefore cannot express the
  gap rule without intrabar data; it does not enforce the levels at all there
  (pre-existing, documented limitation).
- Signal replay applies the gap rule in `_check_protective_exit_bar`
  (bar open beyond the level → fill at the open). PyneCore is frozen: its
  broker emulator may fill gaps at the open internally, but the adapter's
  containment (`_normalize_trade_exits`, §5) restates a level-violating leg
  to the recorded level only — frozen engines get no behaviour changes.

### Unsupported native strategy parameters

Maintainer decision (2026-11-23): until the strategies are rebuilt, the native
engine **refuses** a resolved strategy parameter `use_trailing_sl` that
requests trailing stops (`true`, `"true"`, `"1"`, `"yes"`, `"on"`, or a
non-string truthy value; `false`, `"false"`, and absent keep the legacy
fixed-stop behaviour). The shared
check is `runner.engines.base.native_parameter_errors`, wrapped for strategy
paths by `native_strategy_parameter_errors` and enforced by
`NativeAdapter.validate_config`/`run`, `runner.cli run`,
`runner.backtest_grid`, and the viewer `/api/backtests/run` (HTTP 400). The
preflight also reads a literal `generate_signals` default without executing
the strategy; non-literal signature defaults remain enforced by
`NativeAdapter.run` before market data loads. This is
a config guard, not a claim that every strategy-internal trailing mechanism is
modelled: a strategy that trails inside `generate_signals` without exposing the
parameter (for example `pine_supertrend_dema`) still only gets the initial
protective stop unless it emits `exit_order_type="level"` (§2).

### Slippage (fill-price cost model, #130)

Slippage is applied to the **fill price** in the adverse direction —
never as a separate cost line, so `pnl`, `net_pnl`, the equity curve and
sizing equity all carry the same cost. For the fixed-bps models that
means buys fill higher and sells fill lower. The quoted spread itself is
priced by the **fill**, not the model (#472): canonical OHLC is the bid
series, and on a frame that carries `ask_*` columns the native engine
always fills and triggers on the side a real order would hit — buys at
the ask (ask open for market/next-open fills, the ask level for
ask-side stops/limits), sells at the bid, LONG SL/TP on the bid range,
SHORT SL/TP on the ask range. The spread is therefore paid **once per
round trip, inside the fill prices** — an implementer porting this must
not add it again on top of an ask-denominated fill or it is charged
twice. On a frame WITHOUT `ask_*` columns the ask is **derived**, not
absent: `ask = bid + spread_price_col` when that parameter is configured,
else `ask = bid` — and the same table applies on that derived ask (buys
fill and trigger on it, sells stay on the bid, SHORT SL/TP trigger on it).
This is a deliberate #472 semantics change on `spread_price_col` frames —
the MT5-parity path — where previously a SHORT stop triggered on the bid
and filled at level + spread; it is not "unchanged" behaviour.
Scope per the maintainer decision: the **native** engine and **signal
replay** only (the engines #318 keeps; LEAN stays import-only; pynecore
does not model slippage and records that fact in
`meta.data["slippage"]` when run through the CLI).

- `runner.slippage.resolve_slippage_model` resolves one model per run (per
  symbol where asset classes differ) from engine params:
  `slippage="none"|"zero"` is the explicit parity opt-out: on
  single-price frames it reproduces pre-#130 gross fills bit-for-bit;
  on two-sided frames the #472 ask/bid fill prices still apply, so it
  diverges from the old gross fills by exactly the quoted spread
  (`"spread"` uses the bar's bid/ask columns
  (MT5-tester-like) with a fixed-bps fallback; `"bps"`/`slippage_bps` is a
  fixed-bps model; absent config picks the per-asset-class default
  (FX/CFD-like classes → bar spread, equities → 5 bps, crypto → 10 bps,
  all overridable via `slippage_defaults`/`slippage_default_bps`).
- Instruments are classified from the manifest OHLCV store's
  dataset `asset_class` (#471); runs that cannot be classified — or whose class maps to
  no slippage model — REFUSE under the default `auto` resolution
  (fail closed like fees, #84): pass `slippage="none"` for a deliberate
  gross run or an explicit cost (`"bps"`/`"spread"`/`slippage_bps`).
- Every run records the resolved model per symbol in
  `meta.data["slippage"]["models"]` (plus the data's `price_basis`), so a
  reader never has to guess which cost model produced the numbers.
- When a strategy already prices the spread through `spread_price_col`,
  the auto model degrades to fixed bps so the quoted spread is not
  charged twice — but ONLY on one-sided frames. On a frame with usable
  `ask_*` quote values the ask is stated exactly, so `spread_price_col`
  is not consulted for those rows AND the native engine re-resolves the
  slippage model without it (`TradeEngine._resolve_two_sided_slippage`),
  so the model cannot switch to fixed bps on top of the ask (#472). Two
  boundaries keep this honest: a frame whose `ask_*` columns are entirely
  NaN (or an `ask_volume`-only frame) carries no two-sided information —
  it prices like a one-sided feed, `price_basis` reports
  `single_price`, and `spread_price_col` still applies — and a single row
  missing ask values inside a two-sided frame falls back to
  `bid + spread_price_col` for that row only (`has_ask_side` /
  `frame_has_ask_side` in `runner/engines/_shared.py` are the shared
  predicates). The
  legacy `ask_ohlc` parameter is inert — ask-side fills and triggers are
  the default on two-sided data — and passing it truthy emits a
  `DeprecationWarning`. Ask-triggered exits pass `fill_side="ask"` so the
  bar spread is not charged twice on them either.

## 2. End-date boundary

Decision Record (Cleanup 16-A): **a date-only end boundary is inclusive of the
full day.**

- `start_date="2024-01-15"` keeps bars at/after `2024-01-15T00:00:00Z`.
- `end_date="2024-01-15"` keeps bars up to `2024-01-15T23:59:59.999999Z`.
- A value with an explicit time component is used as-is; naive timestamps are
  interpreted as UTC.

The rules are implemented once in
`runner.engines.contract.parse_date_bound` / `contract.apply_date_filter` and
consumed by the adapters (native, pynecore, vectorbt and signal-replay all
filter through the shared helper). A date-only end bound must never drop the
bars of the end date itself.

**Warmup gate (A-M11, A-H4/D3).** `warmup_start` (default `""`) names a
period whose bars feed indicator warm-up but must produce NO trades. All
adapters gate trades before the warm-up boundary; an explicit `start_date`
inside the warm-up span is a hard error (`ValueError`), never a silent
no-gate. Engines agree on the boundary semantics (pinned by cross-engine
conformance tests).

**Trading start (#748, native).** With `warmup_start` set, the trading start
is `start_date` in UTC (a date-only value means 00:00).

- **Strategies are told.** `generate_signals` reads it with
  `shared/trading_start.py::trading_start` (stored in `df.attrs`, not in
  `parameters`, so parameter hashes and fingerprints do not change). A strategy
  with its own position state must not enter on a bar earlier than it, or a
  simulated warm-up position blocks the first real entry. In a bar loop use
  `shared/trading_start.py::first_entry_bar`. The strategies in `strategies/`
  this applies to do so, pinned by
  `tests/test_trading_start_strategies.py::test_a_warmup_entry_never_hides_a_window_entry`.
  Indicators may use every bar. `None` means no restriction: a run without `warmup_start`, and
  live evaluation (`live_runner/internal_strategy_runner.py`), which acts only
  on newly closed bars and so never suppresses a signal by trading start.
- **Safety net.** `runner/engine_pkg/trading_engine.py::TradeEngine` never
  turns an entry signal (market, limit or stop) on an earlier bar into a
  position or resting order. If there were any, it logs one WARNING per engine
  run (one per symbol) with the count and sets
  `stats["warmup_entries_dropped"]`, summed across symbols; the key is absent
  otherwise. A count is expected for a stateless strategy.
- **Boundary.** The first bar that may signal is the first bar at or after the
  trading start; a market entry on it fills at the following bar's open. A
  signal on the last warm-up bar is dropped, although it would fill inside the
  window. An MT5 EA with a new-bar check differs here: on the first tick of
  the first tester bar it acts on the last warm-up bar and can fill on that
  bar, one bar earlier than native. Record this as a parity deviation if it
  shows.

**Signal exit fill convention (owner decision 2026-11-13; supersedes
A-M1/D4 "Fill-zum-Trigger-Close").** A signal exit (not a protective level
exit) fills at the **next bar's open**, exactly like an entry: a signal on bar
*N* exits at bar *N+1*'s open. `BacktestConfig.signal_exit_fill` is validated to
`next_open` (default) / `close`; `close` is an explicit legacy opt-in that fills
on the *signal bar itself* (its close). The former `open` mode (fill at the
signal bar's own open) was **removed** (issue #153): an exit computed from bar
*N* cannot be filled at bar *N*'s open without lookahead, and its only
legitimate use (MT5 clock exits) is served by raising the signal one bar early
under `next_open` (e.g. `intraday_volatility_breakout` 1.2.0). `BacktestConfig`
validation rejects `open` with a `ValueError` carrying that migration message
(`contract.normalize_signal_exit_fill`).

Per engine (ADR `docs/adr/0002-native-single-strategy-engine.md` — only native
is under active development):

- native: the exit signal is parked and executed at the next bar's open inside
  `_check_stops`, **after** open-gap exits (which keep their stop/target reason)
  and **before** the bar's intrabar walk and before pending entries fill, so a
  reversal (exit + entry on one bar) closes the old position and opens the new
  one at the same open. SHORT exits buy the ask — on a two-sided frame
  that is the bar's own ask price (#472), so the quoted spread is inside
  the fill rather than added by the slippage model.
- pynecore / lean (frozen): do **not** implement `next_open` and **refuse**
  a `next_open` config outright (`_frozen_signal_exit_fill` raises) — frozen
  engines get fail-loud guards, not silent re-interpretation. Entry points
  that select a frozen engine declare the legacy `close` fill explicitly
  (`contract.default_signal_exit_fill_for_engine`), so the persisted meta
  records the model actually simulated; explicit `close` keeps working and
  the removed `open` mode fails loudly via `normalize_signal_exit_fill`.
- **Clock exits (strategy authors).** A strategy that must be flat *at* a clock time
  T (end-of-day flatten, session close, forced exit) raises its exit signal on the
  bar BEFORE the one that opens at T - the first bar whose end reaches T - so the
  next-open fill lands at T's open. Derive it from the bar spacing plus the clock
  schedule only, never from a later bar (`shared.bar_timing.modal_bar_minutes` /
  `clock_exit_signal_mask`; PyneCore scripts use `timeframe.in_seconds()`), and add a
  first-bar-of-the-next-session safeguard for data gaps. Do not write a market
  `exit_price` for these exits.
- signal replay: external signals — entries and flip/exit-only exits alike — are
  executed when they arrive at the fill bar's close (§5), so "exits like
  entries" already holds; there is no separate next-open exit.

**A signal exit on the last bar** has no next bar to fill at. On native the
position is closed by the forced **end-of-data** close at that bar's close
with reason `end_of_data`, and the trade is flagged
`trade.meta["signal_exit_deferred_to_end_of_data"] = True` (PyneCore's ledger
drops a trade that never closes, signal replay closes end-of-data at the last
close). Stop/TP exits fill at the level or, on a gap, the open (§1).

**Records without `signal_exit_fill`** predate this decision: the old default
was `close` and the key was omitted when it held that default. Every reader —
`BacktestMeta.from_dict`, the SQLite record loader and the optimizer's
base-runtime reconstruction — reads a missing value as
`shared.models.LEGACY_SIGNAL_EXIT_FILL` (`close`), so a legacy result is never
re-run (or re-optimised) under a different exit model than its stored stats.

**Explicit exit order type (#243).** A strategy may mark a signal exit with an
exit-when `exit_order_type` series (signal column or indicator) taking `market`
or `level` (case-insensitive):

- `market` — the exit follows the `signal_exit_fill` convention (on native,
  the next bar's open); any `exit_price` on that bar is ignored for pricing.
- `level` — the exit is a resting-price order, **not** a market signal exit:
  it fills at the strategy's `exit_price` on the signal bar under the §1
  reachability/gap rules, in every engine that consumes the series, and is
  *not* deferred to the next open even when `signal_exit_fill="next_open"`.
  A `level` exit without a usable (positive, finite) `exit_price` falls back
  to the market fill, logs a warning once and flags the trade
  `meta["exit_level_missing_price"]`.
- a `level` outside the exit bar's traded range is never booked at the
  level (`contract.exit_level_disposition`, evaluated on the ask range for
  a SHORT exit whenever the frame carries `ask_*` columns — always on
  native since #472). On the *untraded* side —
  above the bar's high for a LONG exit, below the low for a SHORT exit —
  the order could never have filled: it falls back to the market fill,
  warns once and flags `meta["exit_level_unreachable"]`. On the
  *marketable* side — below the low for a LONG exit, above the high for a
  SHORT exit — the resting order was marketable at the open, so under the
  gap-through-level convention it fills at the bar's **open** and flags
  `meta["exit_level_gapped"]`.
  Direction-specific, like every open fill: a LONG exit sells the bid at
  the raw open, while a SHORT exit buys the ask — the explicit
  `ask_open`, else bid open + the row's quoted/`spread_price_col` spread,
  else the raw open when ask == bid. `level` has **limit-order semantics**: an
  untraded-side level is "unreachable" and falls back to the market fill.
  A strategy whose `exit_price` is really a *stop* (e.g. a sell stop
  above the whole bar after a gap down) should express it through the
  `stop_loss` legs instead — a stop leg fills at its level whenever the
  bar trades through it, including on a gap-through for native (§1),
  which is the per-bar trigger/fill-at-level behaviour `level` deliberately
  does not reproduce.
- absent or unrecognized — the **legacy fallback** applies per engine:
  native fills at the
  convention price and ignores `exit_price` (an unrecognized non-empty value
  warns once). PyneCore does not consume the series — its exits are
  Pine-native orders, re-priced by `_apply_fill_parity` (§5).

Per-engine support for `exit_order_type` / `exit_price` on signal exits:

| engine | `exit_order_type` | `exit_price` without it |
|---|---|---|
| native (`TradeEngine`) | `market`/`level` honored; absent/unrecognized → market fill (next-open under the default) | ignored |
| pynecore | not consumed — Pine-native orders, `_apply_fill_parity` (§5) | n/a |
| signal_replay | not consumed — replays recorded fills | n/a |
| lean | not consumed | n/a |
| live (`live_runner/`) | **not consumed** — every signal exit is a market order, so a strategy emitting `level` diverges between backtest and live | n/a |

The order type is evaluated only on a real exit signal in every consumer: the
forced end-of-data close fills at the convention price and ignores
`exit_price`/`exit_order_type` entirely, matching native's `end_of_data`
close. The parsing lives in `runner.engines.contract`
(`normalize_exit_order_type`, `usable_exit_price`, `exit_level_disposition`) —
native reads the spelling table; the other engines listed
above do not consume the series at all.

**Pynecore CLI bounds.** Pynecore additionally hands each symbol's frame to
the external `pyne` CLI (`--from`/`--to`). The CLI parses those values with
`datetime.fromisoformat` and resolves a NAIVE result through `timestamp()` —
i.e. in the **host timezone** — and a date-only `--to` lands on that day's
midnight (verified against pynesys-pynecore 6.8.14: `--to 2024-01-01` replays
only the `00:00` bar; under `TZ=America/New_York` a date-only `--from
2024-01-01` lands on `05:00Z` and drops the first five UTC bars of the day).
The adapter therefore translates BOTH bounds to timezone-aware UTC instants
before dispatch — `_pyne_cli_end_bound` (date-only end → inclusive
end-of-day) and `_pyne_cli_start_bound` (date-only start → UTC start-of-day) —
so pyne replays the same window as the other engines **regardless of the host
timezone**. Both translations live in `runner/engines/pynecore_adapter.py`
and are pinned by `TestPyneCoreCliEndOfDayBoundary`, including a real-CLI run
under `TZ=America/New_York`.

## 3. Same-bar stop/take-profit priority

Decision Record (Cleanup 16-A):

- Same-bar SL/TP priority is **stop-first everywhere when intrabar data is
  unavailable** — with one qualifier: a bar that *opens* beyond a level is not
  a same-bar ambiguity at all. The open is the bar's first event, so a gap
  through a level fills at the open and is checked before the stop-first
  tie-break (`resolve_protective_exit`, owner decision 2026-11-13, #287).
- with intrabar data enabled and available, the **actual chronological event**
  is used;
- if intrabar data is missing, fall back to stop-first **and flag the
  result**.

Implementation:

- `runner.engines.contract.resolve_same_bar_exit()` is the single
  classification point. Callers that walk intrabar data invoke it per
  sub-bar in chronological order, so the first event seen is the event that
  happened; within one bar/step that hits both levels, the helper's
  stop-first tie-break applies. It only accepts the engine-wide direction
  spelling `"LONG"`/`"SHORT"`.
- Native: `_check_stops` uses the intrabar walk when
  `modeling_resolution` requests a finer timeframe; otherwise (and whenever
  the walk cannot order the events) it applies stop-first and sets
  `trade.meta["same_bar_priority"]` via `flag_missing_intrabar`:
  `{"same_bar_priority": "stop_first_fallback", "intrabar_resolution": …,
  "intrabar_available": …, "reason": …}`. The flag is present ONLY when the
  fallback was used (never a `null` placeholder), and `reason` distinguishes
  `"intrabar_data_missing"` (no sub-bars for the bar) from
  `"intrabar_unresolved"` (sub-bars exist but touch neither level).
- (removed) vectorbt routed through the same helper per sub-bar. The intrabar resolution itself is honored as requested (`5m`,
  `15m`, `1h`, `1-lower`, `m1`, …); only unknown spellings fall back to
  open/close modeling. The spelling convention lives in exactly ONE place —
  `runner.engines.contract.normalize_intrabar_resolution` /
  `resolve_intrabar_timeframe` — and native resolves through
  it (`BacktestConfig` additionally canonicalizes alias spellings such as
  `m1`/`M1` at the config boundary, so no adapter can receive a spelling it
  might interpret differently). The same configuration therefore yields the
  same intrabar frame — and the same exits (pinned by
  `test_spellings_pinned_against_one_shared_table`).
  intrabar walk covers the trigger bar's own sub-bars (window through the
  trigger bar's close) and a trigger-bar stop/TP therefore fills at the
  level in both engines — except on a gap, where the bar's open is the fill
  (see the gap rule in §1).
- Signal replay: `_process_protective_exits` walks bars chronologically and
  classifies each through the shared helper.
- Configuring `same_bar_order = "take_profit_first"` is **not** part of the
  shared contract: the shared helper has no tp-first mode, and the native
  setting is audit metadata only — stop-first is contractual and no engine
  implements a tp-first mode (`trade.meta["execution_model"]["same_bar_order"]`
  stays `"stop_first"` regardless of the configuration).

## 4. Sizing

- **Sizing basis (native, vectorbt, pynecore):** the `equity` every sizing
  rule below denominates is **realized cash** — `initial_capital` plus the net
  PnL of closed trade legs. The mark-to-market equity that feeds the equity
  curve is never a sizing input: an open position's paper profit is not
  spendable and an unrealized drawdown is not a realized loss. The one
  documented exception is the native free-margin leverage check (#347),
  which reads mark-to-market equity and used margin by design (MT5-style
  margin) — see `docs/sizing-semantics.md`. Native holds it
  in `TradeEngine._sizing_equity` (decision record D2,
  `docs/cleanup-16d1-money-path-semantics.md`); vectorbt accumulates it inline
  and records it as `trade.meta["risk_math"]["equity_at_entry"]`; pynecore walks
  the same realized ledger. A partial exit's proceeds enter the basis as soon
  as the leg closes, less the fee model's cost for the legs that position has
  already incurred (entry leg on its original quantity, plus each closed exit
  leg) — never the exit leg its still-open remainder has not taken. The basis
  is therefore *net realized cash*, not "`initial_capital` until the whole
  trade closes" and not gross proceeds. MT5 is consistent with this basis but
  cannot decide it: its EA risks a fixed cash amount and reads no account value
  at all, and the repo's MT5 sizing code and the vectorbt runner each hold at
  most one position, so they never size while a position is open.
  **Documented per-engine divergence:** signal replay sizes on realized cash
  *plus* the mark-to-market PnL of open positions (decision record D9 / F39,
  pinned by `tests/test_portfolio_sharpe_annualization.py::TestReplaySizingEquity`)
  — that engine's entries must react to an open drawdown, and its divergence
  from the realized-only engines is a recorded decision, not an oversight.
  Do not "align" one side without revisiting the corresponding decision record.
- **Risk-based sizing** (`risk_per_trade_pct` set): position quantity is
  derived from the *actual* stop distance,
  `qty = (equity × risk_per_trade_pct) / |entry − stop|`, capped by the
  max-position notional (`equity × max_position_pct`) and the max-leverage
  notional (`equity × max_leverage`). When the risk target cannot be met
  inside the caps, the position is filled up to the cap (never beyond). The
  native engine floors the size at the fill (#746), to the `volume_step` of a
  `rules.broker_volume` rule or else to a declared `lot_step`; see
  `docs/sizing-semantics.md`.
  vectorbt records the decision in `trade.meta["risk_math"]`
  (`sizing_mode`, `risk_target_usd`, `stop_distance`, `required_notional`,
  `final_notional`, `capped_by_max_position`, `capped_by_max_leverage`).
  **Leverage-cap basis divergence (#347):** vectorbt holds at most one
  position, so its free margin always equals equity and its
  `equity × max_leverage` cap already *is* the MT5 rule. PyneCore keeps
  overlapping trades (`open_ledger`) and caps
  `equity × max_leverage − open_notional` on *realized* equity — a
  different rule; it is frozen and slated for deletion (#318). The native
  engine sizes against **free margin** — mark-to-market equity minus the
  margin open positions already use — and clamps the quantity (floored to
  `lot_step` when the leverage cap binds) instead of refusing; an unknown
  broker maximum means 1x.
- **Stop equal to entry (zero risk distance, #801):** `RiskEngine` keeps
  raising `ValueError("entry_price and stop_loss must differ for risk
  sizing")` for live and direct callers. In a native backtest run, only
  that one entry is refused and the run continues; every other sizing
  error still fails the run. The guard covers MARKET and pending
  (stop/limit) order creation and the fill-time re-size; the shared-equity
  replay never sizes through the risk engine. With fixed risk, an explicit
  positive `stop_distance` sizes the entry instead, so it is not refused.
  Each refusal is recorded on
  `result.stats["rejected_signals"]` as
  `{"count": N, "entries": [{"time", "symbol", "reason":
  "stop_equals_entry"}]}` — published only when `N > 0`, so runs without
  such a signal stay byte-identical — and the engine logs one WARNING per
  run with the count (not one per signal). `count` is always the full
  number of refusals; `entries` stores at most the first 1000 entries per
  run (also after `NativeAdapter` merges symbols, which sums the counts
  and keeps at most 1000 entries in total) so a long 1m run cannot bloat
  the stored stats. The backtest detail page shows one notice when
  `count > 0`, with the first 10 entries expandable.
- **`entry` is the price the order actually fills at**, for every order type
  (MARKET: the next bar's open on the order's side — the ask open for a
  LONG on a two-sided frame, #472; LIMIT: its limit price;
  STOP/STOP_LIMIT: the trigger/limit level on that side, or the bar open on
  that side — ask for a LONG — when the bar gaps
  through the stop and the fill is marketable at that open; for STOP_LIMIT
  only when the limit is marketable at that open). Pre-fill
  creation sizing is only a pending-order estimate and must never survive into
  the position: because the caps are evaluated against the fill price, a
  quantity derived from the signal bar's close sizes a position *beyond* the
  cap whenever the next open gaps (repro: 103.4k notional on 100k equity at a
  1x cap). Native's `_fill_pending_orders` re-sizes at the fill for every
  order type, the no-explicit-stop fallback included.
- **The sizing `equity` is realized cash in the native engine** (`initial_capital
  +` realized PnL, net of fees — Cleanup 16-D1 F21/D2; cash from a partial exit
  is reduced by the round-trip fees the open position still owes), never the
  mark-to-market reporting equity of the curve: an open position's paper profit
  is not spendable and a paper drawdown must not deflate new sizes. The native
  engine records that same figure as `equity_at_entry`. **Exception:**
  `SignalReplayAdapter` deliberately marks open positions to market when sizing
  (D9, `docs/cleanup-16d1-money-path-semantics.md`).
- Native additionally supports `fixed_risk_amount` sizing with MT5 tick
  metadata (`tick_size`, `tick_value`, `lot_step`, `min_lot`, `max_lot`);
  the result is still capped by `max_leverage` (free margin, #347) unless
  `cap_fixed_risk_by_leverage = false`. With `lot_step > 0`, `max_lot` is
  floored to `lot_step` once, so an off-grid `max_lot` cannot yield an
  off-grid size; the documented exception is no grid at all — with
  `lot_step` absent, null or zero the native engine has no grid, so
  `max_lot` applies raw and an off-grid maximum stays off-grid. Because the
  leverage/exposure cap is a raw equity/price ratio, a size that the cap
  reduces is re-floored to `lot_step` afterwards (Issue #151). Every grid
  floor — `max_lot`, the uncapped size and the capped re-floor — is
  `shared.lot_grid.floor_qty_to_step` (#278), the same decimal floor the
  live exit/entry paths use, so a backtest size and the live order built
  from it cannot disagree by one step at the edge (`0.3` on a `0.1` grid).
  With a grid
  configured, a final size within the `min_lot` snap band (relative 1e-9)
  below `min_lot` is snapped up to `min_lot`. Since the decimal grid floor
  returns exact products, that can only happen when `min_lot` itself is off
  the grid a hair above a grid multiple, and the broker accepts the size as
  `min_lot`. Without a grid there is no floored product to sit in the band,
  so the exception does not apply: a capped size below `min_lot` is a cap
  the configured minimum exceeds, and raising it would push the size above
  the cap. Any other final size below `min_lot` is **skipped** (size 0, no
  trade, with a WARNING log) — it is never raised back up to `min_lot`,
  since the caps are what make it unaffordable. A size that no cap reduces
  is not re-floored. `min_lot` is deliberately honoured **off-grid**: the
  MT5 parity reference (`scripts/regenerate_mt5_parity_artifacts.py`,
  `_round_mt5_lots`, .mq5 Z.391-393) applies `max(floored, min_lot)` without
  a second grid floor (MT5 `MathMax`), so the engine reproduces that rule
  rather than correcting it; a venue that requires volumes to be exact step
  multiples would reject such a size, and a config for one must set
  `min_lot` to a grid multiple. `max_lot` is floored to the grid instead;
  with `min_lot == max_lot == 0.15` and `lot_step = 0.1` that combination is
  fail-closed — the cap becomes `0.1`, which is below `min_lot`, and the
  trade is skipped although the same config without `max_lot` trades `0.15`.
  Non-finite values for the sizing parameters are refused with a `ValueError`
  naming the parameter: `inf` would crash the grid floor, and `nan` defeats
  every guard on the sizing path. `fixed_risk_amount` is resolved — and thereby
  validated — **before any stop-dependent branch**, so a `nan`, `-inf` or
  negative amount is refused on **every** path: with a stop, without a stop,
  and with an unusable stop distance. `nan > 0`, `-inf > 0` and a negative
  amount all compare False, so a value checked after a branch is chosen is
  checked too late: on the stopful and the stopless path the trade was then
  sized by `risk_per_trade_pct` instead — a backtest under a risk rule the
  config does not declare, with no error at all (the unusable-distance path
  raised, but named the distance, never the amount). A configured
  `tick_value`/`tick_size` of zero or less is refused as well — `0 or 1.0`
  used to substitute `1.0` and silently drop that leg of the conversion,
  oversizing the order — and so is a negative `lot_step`/`min_lot`/`max_lot`,
  which the `> 0` gates used to discard. Those are parameters of the
  fixed-risk conversion, so they are resolved with that branch, before the
  risk-distance gate: an unusable stop distance is refused too (no risk
  distance means no size), and reporting which of the two is the config error
  must not depend on the bar data. An absent key, an explicit `null`, and
  `0.0` for `fixed_risk_amount` ("off", size from `risk_per_trade_pct`) keep
  their previous meaning. The order's `equity_proportional_sizing` flag reads
  the same way, so a `0.0` order is **now** re-scaled by the shared-equity
  replay like a percentage-sized one: the flag used to read the key's presence
  instead, and stopped the re-scale for a percentage-sized position (Issue
  #170).

- The fixed-risk branch routes its sizing through
  `RiskEngine.calculate_position_size` (`risk_amount_override`) on a dedicated
  engine instance (#279): `max_positions` (pending orders included) and the
  aggregate `max_total_exposure` ceiling apply, with the declared amount
  clamped to the remaining exposure budget. Aggregate exposure is accounted
  in account currency (`|entry - stop| * qty * tick_value / tick_size`, or the
  declared per-unit risk when the strategy sized on `stop_distance`; a trailed
  stop — breakeven/locked profit — counts the smaller of the declared
  per-unit risk and the current `|entry - stop|`). Both caps are configurable
  for this protocol via `fixed_risk_max_positions` /
  `fixed_risk_max_total_exposure`; `None` means UNCAPPED (the settled
  parity-safe default — the MT5 EA applies neither), and setting a field
  opts that cap back in. The accepted size is
  recomputed in the MT5 order `(risk / distance) * (tick_size / tick_value)`
  so unclamped sizes stay bit-identical to the legacy formula; the result is
  still capped by `max_leverage` (free margin, #347) unless
  `cap_fixed_risk_by_leverage = false`, and `min_lot` is applied after the
  exposure clamp exactly as on the pct path.
- **Equity sizing** (no risk config): `qty = equity / entry_price`, capped by
  `max_leverage`.
- Without an explicit stop, engines fall back to a documented default stop
  distance — **2% of the fill price** (native/risk engine:
  `fallback_stop_pct = 2%`, applied to the entry the risk engine is handed;
  vectorbt: `entry_price * 0.02`) — the fallback must be visible in the trade
  meta, not silent. It is a real fill-time risk input, so a stopless order is
  sized from it like any other order (this supersedes the 16-D1 stopless-MARKET
  exception recorded in `docs/cleanup-16d1-money-path-semantics.md` D4).
- **Multi-symbol shared equity (D5, A-M4):** per-symbol engines size each
  trade from the full starting capital; on multi-symbol runs the adapters
  replay all trades onto ONE running portfolio equity
  (`runner.engines._shared.replay_shared_equity`, wired in the native and
  vectorbt adapters): quantities are re-scaled onto the shared equity,
  PnL/fees re-priced from the scaled quantities, and open exposure is summed
  across symbols into `trade.meta["portfolio"]`. Trades flagged
  `equity_proportional_sizing=False` (native fixed-amount sizing is
  absolute-$) keep their quantity; exposure is still summed. Single-symbol
  runs skip the replay (identity). PyneCore performs the equivalent merged
  sizing pass after parsing all symbols: entries are processed in timestamp
  order against one realized-equity ledger, and the aggregate open notional
  is capped by shared `max_leverage`. **#347 exception:** a trade whose
  quantity was clamped by the free-margin leverage rule is rescaled by
  `shared_equity / equity_at_entry` like every other trade — an
  approximation that is not flagged in the trade meta.

## 4b. Reporting equity curve (mark-to-market)

Drawdown, Sharpe, Sortino, volatility and Calmar are computed from the
persisted `equity_curve`, so that curve must show the paper PnL of open
positions. **The native engine persists a mark-to-market (MTM) portfolio
curve** (`runner/engines/mtm_equity.py`, single- and multi-symbol). The frozen
vectorbt / pynecore / signal-replay adapters keep their realized-only curves
until they are removed (ADR `docs/adr/0002-native-single-strategy-engine.md`),
so cross-engine stat comparisons must account for the different curve basis:

- one observation per bar of the traded symbols plus every entry / exit-leg
  time, starting at `start_date` with the initial capital; the observation at
  `t` uses the close of the bar stamped `t`;
- equity = `initial_capital` + realized exit legs (gross) + unrealized PnL of
  the still-open quantity marked at the last close; fees are recognised when
  the trade fully closes, so from the final exit on a trade contributes exactly
  its `net_pnl` and the last point equals `initial_capital + Σ net_pnl`
  (total return is identical to the old realized-only curve);
- multi-symbol runs build ONE portfolio curve from the shared-equity-replayed
  trades; per-symbol paths are never summed;
- a NaN close is not an observation: the last valid close stays the mark.
  The engine's own per-bar equity point follows the same rule
  (`runner/engine_pkg/trading_engine.py::TradeEngine._mark_close`, #704): on an
  unpriced bar (an all-NaN frame, a NaN close, or a bid/ask frame whose bid
  close is blank - an all-NaN ask side alone is still a normal observation)
  an open position keeps the last finite close as its mark, so the bar still
  gets an equity point, equal to the previous one when nothing else changed,
  and never a NaN. `TradeEngine._update_equity` (the curve point) and
  `TradeEngine._mark_to_market_equity` (the loss breaker's pre-entry mark)
  both read that one mark through `TradeEngine._unrealized_pnl`. Before any
  close has been seen the position is marked at its entry price (zero
  unrealized), the same fallback `runner/engines/mtm_equity.py::build_mark_to_market_curve`
  uses. Per-position MAE/MFE skip an unpriced high/low rather than recording
  it. Pinned by `tests/test_native_unpriced_mark.py`;
- runs of unchanged equity with no open position at the running equity peak
  are thinned to their end points (lossless for the daily resampling every
  ratio uses and for drawdown); underwater flat bars are kept, so
  `max_drawdown_duration` is counted in bars of the price series;
- `meta.data["equity_curve_basis"]` is `mark_to_market`
  (`mark_to_market_partial` + `equity_curve_unmarked_symbols` when a traded
  symbol had no bars to mark against) or `realized_exit_timed` for artifacts
  whose PnL cannot be re-derived from bars (MT5-parity trades priced with tick
  values);
- `stats.daily_returns` / `meta.data["daily_equity_curve"]` are derived from
  the same curve (`runner/daily_equity.py`), never from the closed-trade ledger
  next to an MTM curve.

**Headline vs balance drawdown (MT5 reports both).** `max_drawdown_pct` is the
*equity* drawdown on the MTM curve. `max_drawdown_realized_pct` (extras) is the
*balance* drawdown of closed-trade net PnL replayed in exit order. When
positions never overlap it is shallower than or equal to the headline figure;
with concurrent positions (multi-symbol, pyramiding) it can be deeper, because
a realized loss can be offset on the equity curve by another position's
unrealized gain. Consumers must not assume an ordering between the two.

**Sizing is unaffected.** The MTM curve is reporting only: sizing keeps
drawing on realized cash (§4, `TradeEngine._sizing_equity`).

## 5. Execution-timing models (documented divergence)

Three execution-timing models coexist. They are **documented, per-engine
behavior**, not a bug to be fixed by silently changing one engine:

| Engine | Model | Meaning |
|---|---|---|
| native | next-bar-open | Signal on bar *N* — entry **and** market signal exit — fills at bar *N+1* open (2026-11-13); `stop`/`limit` entry signals instead rest as pending orders that fill at their level (or the open on a gap / better open) from bar *N+1* on, per the pending-entry contract (§1, #525). Protective exits evaluated per bar, filling at the level on a touch and at the open on a gap. `exit_order_type="level"` exits fill at their level on the signal bar (§2). |
| signal-replay | same-bar-close | External signal payloads fill at the signal bar's close (entries and signal exits alike); slippage/delay recorded in `trade.meta`. Protective exits fill at the level on a touch and at the open on a gap. |
| pynecore | post-hoc restatement | Pine execution produces exit prices that are then *recontained* to the recorded protective levels. |

**Signal-replay payload strictness (#601).** `ReplaySignal.from_payload`
refuses a present-but-unusable `entry_price`, `stop_loss` or `take_profit`:
booleans (`float(True)` is `1.0`), non-finite values and unparseable
spelling all raise `ValueError`, and a NaN level raises too — it does NOT
map to "absent". Only `None` means no level; a refused payload fails the
run loudly instead of trading on a guessed stop.

The `supertrend_flip` workflow was removed (2026-11-26): the replay leg that
filled at the next bar's open is gone along with the live workflow. A
`trailing_mode: supertrend_flip` signal is refused before it reaches the
replay engine.

The workflow's level exits — the stop before and after TP1, and the TP1
tranche — follow the §1 gap rule (#287): a bar
that opens beyond the level fills at the open (`contract.resolve_protective_exit`,
gap checked before the stop-first same-bar policy), an intrabar touch at the
level. One qualification inside the TP1 bar: a bar that gaps through TP1
fills the tranche at the open, but the remainder's pre-TP1 stop — still
working live until the breakeven amendment takes effect on the next bar —
is checked against the rest of that bar's range, so a later same-bar trade
through it stops the remainder at the stop level. The entry bar is never
evaluated (the fill bar's close is the entry and
`last_checked_at` starts there), so no `allow_gap=False` exemption is needed.

**Pynecore restatement containment.** `_normalize_trade_exits` tightens a
level-violating exit leg to the recorded protective level (frozen engine —
no gap→open restatement):

- a LONG exit below `sl_price` is restated to `sl_price` with reason
  `stop_loss` (mirrored for SHORT);
- a LONG exit above `tp_price` is restated to `tp_price` with reason
  `take_profit` (mirrored for SHORT);
- an exit inside the levels is left untouched.

Since A-H4 (D3) the adapter additionally runs `_apply_fill_parity` before
sizing: non-level exit legs (signal/time exits) are re-priced to the fill
convention the other engines use — the configured `signal_exit_fill`
(`close`: the recorded leg bar's close — the only mode this frozen adapter
accepts; `next_open` is refused and the `open` mode was removed, #153) —
when the recorded Pine price disagrees with that convention. Level exits
(`stop_loss`/`take_profit`) keep their recorded price. This re-pricing is a
documented divergence from the raw Pine ledger, applied so cross-engine
comparisons measure strategy edge instead of engine artifacts.

The restatement never invents prices beyond the recorded levels and never
rewrites entry legs. Conformance tests pin the containment as a property:
for any exit price, the restated price is either the original price or
exactly the violated level.

## 6. Stats keys

Every engine's `BacktestResult.stats` must be able to expose the canonical
`BacktestStats` key set (see `EngineStatsKeys.REQUIRED` in
`runner/engines/contract.py`): `total_trades`, `winners`, `losers`,
`win_rate`, `profit_factor`, `total_pnl`, `avg_winner`, `avg_loser`,
`max_consecutive_wins`, `max_consecutive_losses`, `max_drawdown_pct`,
`sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `total_return`, `p_value`
(plus the optional `avg_holding_bars`, `psr`, `max_drawdown_duration`).

Engines satisfy this by routing through `runner.stats.compute_stats` (derived
from trades + equity curve) rather than emitting a bespoke key set. Engine-
specific stats (pynecore strategy stats) are merged **on top of** the
canonical ones via `EngineStatsKeys.merge_over_canonical`; they may add keys
but never remove or overwrite them — a same-named engine key loses the
collision, so consumers always read the canonical value.

**Sharpe/Sortino convention (#229).** The equity curve is resampled to one
observation per calendar day (the production `attach_daily_equity` shape
fills every day, flat days included), then the calendar-filled rows —
weekend/holiday days the venue was closed, whose forward-filled equity can
only produce a zero return — are dropped before the ratio is computed.
Trading days come from the venue calendar resolved from the run's symbols,
source and asset-class metadata (`shared.venue_calendar`); a symbol whose
venue cannot be resolved falls back to the Monday–Friday grid. The ratio is
annualised at 252 for equities/FX/CFDs and 365 for an all-crypto (24/7)
book, published as `equity_return_periods_per_year`. Cross-platform parity
(the MT5 audit matrix in `validation/statistics/cross_platform.py`) applies
this identical formula to realized-exit equity curves rebuilt from BOTH
trade lists — initial capital plus cumulative net PnL booked at each
position's last exit, calendar-filled to the production daily shape —
rather than comparing against MT5's printed
Sharpe-Ratio, which uses MT5's own convention; the printed value is kept
as `sharpe_ratio_reported`, and the platform artifact's mark-to-market
Sharpe is kept as `sharpe_ratio_mtm`. Because both sides now run the same
formula on the same curve shape, identical trade lists give identical
parity Sharpes; the trade list remains the primary parity evidence.

Engine-specific extras ride on top of the canonical set (never replacing
it): native additionally publishes `stats["pending_entry_orders"]` with
`filled` / `expired` / `cancelled` counts for pending stop/limit entries
(§1, #525), and `stats["rejected_signals"]` when at least one entry was
refused because its sizing stop equalled its entry price (§4, #801).

## 7. `total_bars`

Decision Record (Cleanup 16-A, F6): **`meta.total_bars` is the number of bars
of market data loaded for the backtest, summed across symbols — it is not the
trade count.**

- native: `total_loaded_bars` (sum of `len(data)` per symbol).
- pynecore: `total_bars` (sum of `len(df)` per symbol).
- signal-replay: no parquet-driven bar count is loaded by the adapter itself
  (frames are provided by the caller); `total_bars` stays `0` there, which is
  honest — it must not be repurposed as a trade count.

## 8. Conformance tests

`tests/test_engine_contract.py` pins the facets above on a deterministic
bundled fixture (module `tests/strategies/contract_sma.py`, no network, no
`DATA_DIR` dependence). The suite covers: the shared policy helpers, the
end-date boundary per engine, stop-first fallback (with flag), chronological
intrabar resolution (native), sizing from the actual stop (including
cap behavior), the canonical stats key set per engine, `total_bars` semantics,
market-entry fill parity, signal-replay's documented same-bar-close exception,
and the pynecore restatement containment property.

`tests/test_differential_reference_strategies.py` complements the conformance
suite with differential tests: three textbook strategies (SMA crossover with
all-in sizing, Donchian breakout with ATR stop/target and fixed-risk sizing,
RSI mean reversion with a time exit) are run on the native engine
and compared trade by trade with small independent reference simulators written
in the test module (synthetic edge-case series and one real EURUSD 15m slice,
zero and non-zero costs). Known engine deviations are recorded there as
`xfail(strict=True)` with the exact location and reproducer.

### The real-data slice is downloaded, not committed

The one real slice (600 EURUSD 15m bars: real gaps, a weekend, irregular ranges)
used to be a committed fixture under `tests/fixtures/differential/`. It is
generated on demand instead, because this repository is public and vendor market
data is licensed to be *queried*, not redistributed through a history anyone can
clone - and because a fixture inside the test tree reads as a source of truth.

```bash
# writes $DATA_DIR/differential_reference/eurusd_15m_slice.csv
python -m scripts.fetch_differential_slice
```

* `DIFFERENTIAL_REAL_SLICE_CSV` overrides that path (CI points it at a path it
  restores from `actions/cache`, keyed on the fetch script and `data_tools/`).
* `--raw-cache-dir` opts into keeping the raw daily `.bi5` files between runs
  (`scripts/fetch_differential_slice.py::main`,
  `data_tools/differential_slice.py::fetch_slice_frame`): a valid stored day
  is read before any network request and a successful, non-empty, parseable
  response is written atomically; a corrupt stored day is ignored and fetched
  again, and failed or empty answers are never stored. A stored day that does
  not give all its bars is removed, so the next attempt or run loads it again
  (`data_tools/differential_slice.py::_discard_incomplete_days`). CI restores and saves
  that directory under a key that depends only on symbol, side and window
  (never on `data_tools` code), with a unique run suffix plus restore-keys so
  partial progress accumulates across failed runs while a complete slice can
  still be rebuilt from stored trading days when every request is rate-limited.
* `REQUIRE_REAL_DATA_SLICE=1` turns a missing slice into a test failure. On pull
  requests CI sets it only after the fetch step succeeds, so a Dukascopy
  download failure warns and skips the real-data scenarios instead of failing
  the job; on push to main the fetch step fails on a download error, so the
  slice is always required there. Locally a missing slice skips them with a
  message naming the script.
* A slice that is present but malformed (wrong row count, non-monotonic stamps,
  non-finite OHLC, `high < max(open, close)`, `low > min(open, close)`) always
  fails - see `data_tools/differential_slice.py`, which owns the window, the
  15m aggregation rules (the platform's own, via `data_tools/resample.py`) and
  the validation.
* The committed fixture's provenance was mislabelled: bar for bar it was an
  **MT5 export**, not Dukascopy bid data, so it could not be regenerated from any
  downloader. The slice is now fetched from Dukascopy's bid minute candles for
  the same window; the values therefore differ from the removed file (prices by
  ~0.0008 on average, volumes more, since Dukascopy reports float volumes where
  the MT5 export carried integer tick counts). The contract these tests check is
  engine-versus-reference on one frame, so a different quote series validates
  the same thing - and `tests/test_differential_slice_contract.py` pins the
  window, the rules and the CSV schema without a network.
