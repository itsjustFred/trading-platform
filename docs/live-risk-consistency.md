# Live Risk Consistency

## Problem

Position sizing in backtests and in live trading is built on the same `RiskEngine`.
Live has exactly **one** sizing entry point (#125):
`live_runner.daemon.size_live_signal_for_submission()`. The second entry point that
used to exist, `risk.live.size_live_signal()`, had no production caller and has been
removed.

| Module | Purpose | Differences |
|--------|---------|-------------|
| `risk/engine.py` | Backtest risk engine | Complete `RiskEngine` class with a configurable `RiskConfig` |
| `risk/live.py` | Live levels and gate rules | `resolve_live_levels()` (the only entry/SL/TP resolver), `entry_gate_settings()`, `entry_deviation_sl_fraction()`; no sizing |
| `live_runner/daemon.py` | Live sizing and submission | `size_live_signal_for_submission()` (the only live sizing entry point) / `prepare_order_with_risk()`: sizing with the deployment's `RiskConfig` through `RiskEngine`, levels from `resolve_live_levels()`, entry-deviation gate |
| `live_runner/entry_gate.py::EntryGate` | Ordered entry gate (G27) | `check()`: the entry checks above as named steps in fixed order (`pre_broker` phase), plus `check_halt_recheck()`/`check_pre_submit_caps()` (`post_broker` phase) at their await points — including a halt re-check directly before `adapter.submit_order()`, after the caps; exits never reach it |

## Critical Differences

### 1. Stop-Direction Enforcement

**Backtest (`risk/engine.py`):**
```python
enforce_stop_direction = bool(signal.metadata.get("enforce_stop_direction", False))
```
Default: `False` (not enforced)

**Live (`live_runner/daemon.py`, `size_live_signal_for_submission`):**
```python
"enforce_stop_direction": True,  # hardcoded
```
Live always enforces that the stop loss points in the right direction.

### 2. RiskConfig Defaults

Both paths use the same defaults from `RiskConfig`:
- `max_risk_per_trade: 0.01` (1%)
- `max_total_exposure: 0.05` (5%)
- `max_positions: 5` — the ACCOUNT-wide open-position cap (#422): every open
  broker position counts. The optional `max_deployment_positions` deployment
  setting is the per-deployment cap and defaults to `max_positions`, so
  backtests (where the deployment cap IS `max_positions`) are unchanged.
- `default_sl_atr_multiplier: 2.0`
- `fallback_stop_pct: 0.02` (2%)

### 3. Sizing Formula

Both paths use the same formula:
```
position_size = risk_amount / (risk_distance * pip_value)
```

Where:
- `risk_amount = balance * risk_percent`
- `risk_percent = min(max_risk_per_trade, max_total_exposure - current_exposure)`
- `position_size = min(position_size, max_notional_per_trade * balance / (entry_price * pip_value))`
  (notional ceiling, `max_notional_per_trade` as a fraction of the balance, default 1.0;
  values above 1 are leverage and are bounded by the broker maximum for the account and
  asset — `min(configured, broker_max_leverage)`, 1x when unknown, #240).
  The notional of one position in account currency is `position_size * entry_price * pip_value`
  (#146: without `* pip_value` the ceiling was 1000x too loose for cTrader FX).
- `pip_value` is the P&L of **one** `position_size` unit per price move of 1.0, in
  account currency (not per pip). US equities in USD on a USD account: 1.0; cTrader EURUSD
  on a USD account: 1000 (one qty = 0.01 lot = 1,000 EUR).

## Units Contract (Cleanup 20-A)

All risk limits are fractions of the account balance (fraction of balance):

| Quantity | Unit |
|----------|------|
| `max_risk_per_trade` | Fraction of the balance (maximum loss per trade) |
| `max_total_exposure` / `current_exposure` | Fraction of the balance (aggregate open risk) |
| `max_notional_per_trade` | Fraction of the balance (notional ceiling per position; >1 = leverage, bounded by broker max) |
| `SizedOrder.position_size` / `qty` | Account-currency units of the symbol (shares/lots) |

Trust boundary: signal metadata is **untrusted** publisher payload. It may only supply
trading descriptors (entry price, stop, take profit, ATR, timeframe). Never read from
metadata: `qty`/`explicit_qty` (quantity override), `max_risk_per_trade`,
`max_total_exposure`, `max_positions`, `current_positions`, `current_exposure`,
`pip_value` (#125: a payload pip value scaled the quantity directly) and
`max_entry_deviation_sl_fraction`. The pip value comes from the broker
(`adapter.get_pip_value()`, #146) or from a trusted caller; there is no implicit 1.0 in
the live path any more.

Open-position caps (#422): a live entry is checked against two caps resolved
by `risk/live.py::deployment_position_limits`. `max_positions` is the
account-wide cap — every open broker position counts, whoever opened it. The
optional `max_deployment_positions` is the per-deployment cap: on netted or
single-deployment accounts the account count is the deployment count; on a
proven-hedged account shared by several deployments positions whose
openers resolve exclusively to this deployment's entry signals count, and so
does every position attribution cannot classify (it may be this
deployment's own — fail closed); only positions provably foreign count
against the account cap alone. Unreadable attribution refuses the entry
(`DeploymentAttributionError`), like
`UnreadableBrokerPositionQtyError`. A cap refusal raises
`PositionLimitError` naming the scope (`account`/`deployment`), the count and
the limit; the submission records it as `<scope>_position_cap`.

Working pending entries count against both caps (#562): a resting
stop/limit entry is committed-but-unfilled exposure no position row shows,
matching the backtest engine, which counts pendings against its position
cap. The account's unfilled entry ORDERS that the broker still lists as
working are added to the `max_positions` count and each is charged
`max_risk_per_trade` in the `max_total_exposure` estimate; this
deployment's own working pendings are added to the attributed
`max_deployment_positions` count. One slot per ORDER, not per ref: the
ledger names an entry under its signal id and its broker order id, and the
broker reports a working order under both. The pending-entry read runs
BEFORE the position read on both cap paths: a broker-side fill landing
between the reads then counts once — as the still-working order when the
fill preceded the working-order read, as the new position when it
followed — and the only double-count is a fill inside the window itself,
which over-counts (fail closed). A partially filled pending deliberately
occupies two slots until its remainder resolves: the filled part is a
broker position AND the unfilled remainder is still a working order.
Only LEDGER-tracked pendings count: a working entry order placed manually
at the broker is not in the ledger and consumes no cap slot, while manual
positions do count through the position read. An unreadable ledger or
working-order read refuses the entry (`UnreadableWorkingOrdersError`),
fail closed like the unreadable-quantity case.

**Dead unfilled entries on a hedged account (#593):** the internal
runner's per-symbol cap counts an unfilled entry the broker no longer lists
as open while its symbol has a broker position — the position may be its
fill that the ledger has not booked yet (#360). On a proven-hedged account
with position attribution,
`live_runner/internal_strategy_runner.py::InternalStrategyRunner._drop_proven_foreign_symbols`
drops a symbol from that check only when every position on it is proven
foreign by `resolve_owned_positions` (its opener is not one of the
deployment's dead entries), so a sibling deployment's position no longer
blocks re-entry. Anything unproven — an unresolved position, a row without
a position id, a failed read — keeps the symbol-level check. It only runs
for held symbols that carry a dead entry with a broker order id; symbols
compare through `shared/alpaca_symbols.py::crypto_pair_key`, as the ledger's
cap read does (a ledger `BTC/USD` is the broker's `BTCUSD`). Positions
proven foreign are cached per deployment and account (position ids are only
unique within an account). The
whole-book attribution holds the account's order-placement lock, so the
lock wait is bounded to a few seconds and gives way to submissions.
The cache holds because an opener never changes, and an
attribution that leaves a symbol held is retried at most once a minute: a
dead entry stays in the ledger's unfilled set indefinitely, so without
this the attribution would run on every tick.

**Superseded pendings at the account and deployment caps (#562 decision
(k)(a)):** the internal runner's per-symbol cap (`internal_max_open_per_symbol`)
subtracts the resting pendings the incoming signal supersedes, exactly as the
engine does, and it stamps their signal ids into the signal's metadata
(`live_runner/pending_entries.py::PENDING_ENTRY_SUPERSEDES_KEY`). The entry
gate (`live_runner/entry_gate.py::EntryGate._without_superseded_pendings`)
then frees exactly those slots in the account `max_positions` and the
attributed `max_deployment_positions` counts, and in the `max_total_exposure`
risk-at-stake estimate that charges each pending `max_risk_per_trade` - but only for the submitting
deployment's own working pendings the read actually counted, so a stamp
naming a sibling's order or a dead one frees nothing, and a malformed stamp
frees nothing. A cancel/replace at the cap therefore goes out as the backtest
would replace it. It stays safe because the pre-submit supersede hook refuses
the entry unless the cancel of every superseded pending is proven (nothing
outstanding, no target whose refs all came back unmatched - it may have
filled - and no fill-less target whose order the cancel found executed,
partially before the cancel or filled instead of it), so a freed slot can
never hide a fill. The hookless `submit_order_with_risk` path drops the stamp. A signal without the stamp
(any non-runner source) keeps the old, conservative count.

Risk policy comes exclusively from deployment/runtime config (`RiskConfig`), state
(`current_positions`, `current_exposure`) from the portfolio/broker source of truth. The
former `qty`/`explicit_qty` bypass around the whole risk engine is removed;
`size_live_signal_for_submission` sizes every live signal through `RiskEngine`.
State fail-closed (#263): a broker position whose `qty` is unreadable (not numeric,
`nan`/`inf`, missing, or Alpaca's `qty_unparseable` marker) is no longer counted as 0 -
that would read as "the account is flat", and the next entry would be sized against an
empty book although `max_positions` or `max_total_exposure` are already full. The count
raises `UnreadableBrokerPositionQtyError`, the entry is refused (nothing goes to the
broker) and an operator gets an ERROR alert. Exit orders are not affected: they size
against the deployment's own ledger, not against the count.

## Broker Pip Value (#146)

`prepare_order_with_risk()` fetches `adapter.get_pip_value(symbol)` before sizing
(`LivePipValue`: `value = units_per_qty * conversion_rate`):

- **cTrader:** from `ProtoOASymbol.lotSize` (in cents of the base currency; EURUSD
  10,000,000 = 100,000 EUR), i.e. `units_per_qty = lotSize / 100 / 100`, plus the
  conversion of the quote currency into the account currency along the broker chain
  (`ProtoOASymbolsForConversionReq`) with live quotes. Per hop the side that makes the
  rate **higher** is taken (ask when multiplying, bid when dividing): a higher pip value
  sizes smaller, so the spread can only push the loss at the SL below the budget. That
  holds only for the conversion quote at sizing time: cross-currency rates can move until
  the stop, and submission checks only the symbol scale, not the conversion rate. The SL
  budget is therefore not a hard loss limit in account currency. An explicit
  `pip_value` override (`source="caller"`) carries no `units_per_qty`; cTrader refuses it
  because the scale would not be verifiable at submission. Every use of the override
  writes a warning to the log (`Caller-supplied pip_value override in use`), since it
  bypasses the broker lookup including its freshness check.
  The cTrader volume divisor (`CTRADER_VOLUME_PER_BASE_UNIT = 100`) has only been
  verified on the demo symbol classes it was verified on (EURUSD/FX, XAUUSD, US500); for
  other classes it is unverified.
  Only a broker-sent `lotSize` counts; the static fallback table (in base units, 100x
  below the broker cents for FX/XAU, #184) is never used for sizing. If the scale changes
  between sizing and submission (e.g. a reconnect with a failed props fetch), the adapter
  refuses the order (`pip_value_units_per_qty`).
- **Alpaca:** 1.0 (shares/coins in USD on a USD account). A non-USD account or a pair not
  quoted in USD (`ETH/BTC`, `BTC/USDT`) is refused.

Fail closed (entry refused, reason in the log `Pip value unavailable`): adapter without
`get_pip_value`, error or timeout (`PIP_VALUE_FETCH_TIMEOUT_SECONDS` = 60 s,
`live_runner/daemon.py`), a value that is not finite and positive,
`value != units_per_qty * conversion_rate`, a rate other than 1 without quotes, or a
conversion quote that violates the entry gate's freshness rule (missing/invalid time,
future, older than `max_entry_quote_age_seconds`). Exit-only orders need no pip value.

Worst-case wait before an entry is submitted: the daemon bounds both broker fetches it
makes on the entry path — 60 s for the pip value (`PIP_VALUE_FETCH_TIMEOUT_SECONDS`
in `live_runner/daemon.py`) and 20 s for the entry-gate quote
(`ENTRY_QUOTE_FETCH_TIMEOUT_SECONDS` = 20.0, `live_runner/daemon.py`). Pip value and
sizing run before the entry-deviation gate, so an entry that times out on both waits about
80 s before it is refused. The cTrader quote timeout of 5 s
(`quote_timeout_seconds = 5.0`, `live_runner/ctrader_adapter.py`) is an
adapter-internal bound inside that 20 s.

Persisted on the signal: `pip_value`, `pip_value_source`, `pip_value_units_per_qty`,
`pip_value_conversion_rate`, `pip_value_quote_asset`, `pip_value_account_asset`,
`pip_value_conversion_symbols`, `pip_value_conversion_quote_times`,
`pip_value_conversion_quote_ages_seconds`. Payload values under these names are always
overwritten.

Consequence of the corrected notional cap: `RiskConfig` accepts
`max_notional_per_trade` above 1 — that is leverage, bounded by the broker
maximum for the account and asset (#240; `risk/config.py` validates only
`> 0`, the effective ceiling is `min(configured, broker_max_leverage)` with an
undeterminable maximum failing closed to 1x). On a 100-USD account the
default 1.0 cap is 100 USD of order notional, so 0.01 lot EURUSD
(~1,100 USD notional) is already above it — such entries are refused
(below `minVolume`) unless the deployment raises
`max_notional_per_trade` above 1 and the broker maximum allows it.

## Single Level Resolver (#125)

`risk.live.resolve_live_levels()` is the only source for the entry, SL and TP of a live
signal. The daemon sizes **and** submits from it, so quantity and broker levels can never
drift apart:

- **Entry:** metadata `entry_price`, otherwise `theoretical_price`. The signal's
  `theoretical_price` passed to the adapter is set to this entry (cTrader computes
  relative SL/TP distances from it).
- **SL:** first set alias of `stop_loss`, `sl_price`, `stop_price`,
  `resolved_stop_loss`; if it is missing, the risk engine sets the fallback stop, and
  exactly that one goes to the broker. A payload `resolved_stop_loss` can no longer
  overwrite the sized stop.
- **TP:** first set alias of `take_profit`, `tp_price`. A missing TP is not a resolver
  error; a malformed TP (non-numeric, boolean, non-finite, `<= 0`) is refused. Submission
  rule C1 stands: without a TP only with an explicit
  `take_profit_policy="unbounded_exit_on_opposite_signal"`.
- **Unknown spellings are refused, not ignored** (N08, maintainer decision
  2026-12-02): any other SL/TP-shaped metadata key — `sl`, `stopLoss`,
  `take_profit_price`, `tp2`, `target1`, ... — is silently ignored by the
  resolver: the publisher's level never reaches sizing or the broker order,
  a missing stop would be replaced by the `fallback_stop_pct` (2%) fallback
  so sizing and risk run on the wrong distance, a missing TP would be
  refused by the SL/TP guard anyway, and a second spelling beside an
  allowlisted key is dropped. The entry gate therefore refuses the entry
  before any broker read
  (`risk/signal_levels.py::unknown_level_keys`, invoked by
  `live_runner/entry_gate.py::_step_unknown_level_keys`), logs an ERROR
  alert naming the account, signal id and offending keys, and records the
  refusal at stage `prepare`. Only TOP-LEVEL metadata keys are checked — a
  level-shaped key nested inside a mapping value (e.g.
  `{"bracket": {"sl": ...}}`) is not seen. Exits are never refused by this
  check.

## Entry Deviation Gate (#125)

Before the market order is submitted, `prepare_order_with_risk()` compares the entry with
the current broker quote (`adapter.get_quote()`): **ask for buys, bid for sells**.

```
deviation = (entry - quote) / (entry - stop)
```

as a fraction of the SL distance, with sign: positive means **toward the SL**, negative
**away from the SL**. Refused (rules in this evaluation order; the name lands as
`entry_gate_rejection_rule` in the log and in the error message). First the quote must be
**current**: an after-hours "latest" quote can be hours old, and no price check may rest
on it.

| Rule | Condition |
|------|-----------|
| `quote_time_missing` | Quote without timestamp |
| `quote_time_invalid` | Timestamp is not a timezone-aware `datetime` |
| `quote_time_in_future` | Timestamp more than 2 s (clock-skew tolerance, inclusive) in the future |
| `quote_stale` | Quote older than `max_entry_quote_age_seconds` (exactly at the limit is allowed) |
| `quote_at_or_beyond_stop_loss` | Buy: ask `<=` SL. Sell: bid `>=` SL |
| `quote_at_or_beyond_take_profit` | only with a TP. Buy: ask `>=` TP. Sell: bid `<=` TP |
| `deviation_toward_stop_loss` | `deviation > max_entry_deviation_sl_fraction` (setup possibly invalid) |
| `deviation_away_from_stop_loss` | `-deviation > max_entry_deviation_sl_fraction` (chasing: with a fixed SL the real risk is larger than what was sized) |

Both limits come per deployment from `settings`, never from signal metadata, and are
validated by `risk.live.entry_gate_settings()`: when the deployment is created
(`live_runner.deployments_store.create_live_deployment` and the API endpoint, 400) and again on dispatch
(fail-closed, before the quote fetch):

| Setting | Default | Valid |
|---------|---------|-------|
| `max_entry_deviation_sl_fraction` | **0.25** | `0 <= x <= 1` (fraction of the SL distance; `25` meant as 25 % is an error; `0` allows only a quote exactly at the entry) |
| `max_entry_quote_age_seconds` | **10** | finite, `> 0` |

The quote fetch itself is bounded in the daemon at 20 s
(`ENTRY_QUOTE_FETCH_TIMEOUT_SECONDS`); a timeout refuses the entry. The comparison has a
tolerance of `1e-9`, so float rounding at the boundary does not decide.
Without a TP (explicit unbounded policy) only the TP rule drops out. The quote is a
**gate only**, never a sizing input: quantity and levels stay those of the signal.

Fail-closed: an adapter without quote support, a fetch error, a timeout, and missing,
non-positive, non-finite, crossed (bid > ask) or non-current quotes refuse the entry and
are logged. Exit-only orders do not go through the gate.

Sources: Alpaca `get_stock_latest_quote` (IEX feed, like the bars), the timestamp is that
of the quote itself, never `now()`; cTrader briefly subscribes to the symbol's spot
stream, takes the first complete bid/ask and unsubscribes again (timeout
`quote_timeout_seconds`, default 5 s). The timestamp is the broker time of the spot event,
otherwise the local receive time (`timestamp_source="receive"`; a spot event is pushed
live, so its receive time bounds its age).

Persisted on the signal metadata: `entry_quote_bid`, `entry_quote_ask`,
`entry_quote_side`, `entry_quote_price`, `entry_quote_time` (ISO-8601),
`entry_quote_time_source` (`broker` / `receive`), `entry_quote_age_seconds`,
`max_entry_quote_age_seconds`, `entry_quote_source`, `entry_deviation_sl_fraction` (signed),
`entry_deviation_direction` (`toward_stop_loss` / `away_from_stop_loss` / `none`),
`max_entry_deviation_sl_fraction`, `entry_gate_rejection_rule` (`None` for accepted
signals).
On entries, payload values under these keys are overwritten; on exits (which never pass
the gate) they are removed.

Since #134 the quote snapshot is also projected onto its own columns of `live_signals`
(`entry_quote_bid/ask/side/price/time/source`, `entry_quote_time_source`), together with
the timing chain `producer_at` (production time, e.g. Discord `created_at`),
`message_received_at` (local receipt in the daemon) and
`order_submitted_at`/`broker_ack_at`, which the broker adapters set around the submit
call and persist via `set_live_signal_broker_order_id`. Rejected signals land in their
own table `live_signal_rejections` (the same quote/timing columns, plus `stage`,
`reason`, `gate_rejection_rule` and `dedupe_key`), never in `live_signals` - a signal
row claims that an order may exist, which dedupe, reconciliation and recovery rely on.
`GET /api/live/rejections` reads them back, newest first, with optional `account_id`,
`deployment_id` and `limit` (default 100, at most 1000); the live viewer shows them in its
signal log as **Refused**. The stored reason can quote a raw broker response, so
`viewer/routers/live.py::get_live_signal_rejections` redacts secrets, reduces embedded JSON
to its `message` and cuts the text at 1000 characters. A signal refused after its
`live_signals` row was written keeps only that row
(`live_runner/daemon.py::_persist_submission_rejection`) and is not in this list.
Persisting rejections is best-effort: an error is logged and does not change the
rejection. Per fill, `live_executions.order_type` and `requested_qty` are stored where
the broker payload carries them. `list_live_signal_executions_for_deployments` splits
the legacy slippage (`actual - theoretical`) into `signal_delay_bps` (quote at submit
vs. signal price), `execution_slippage_bps` (fill vs. the same quote) and `spread_bps`
(the spread width, not additive); all three are adverse-positive and individually
`NULL` when their inputs are missing. Only `signal_delay_bps + execution_slippage_bps`
gives the total cost - the spread sits in both terms and would be counted twice. A fill
without a usable quote snapshot sets `quote_snapshot_missing=true` - missing data is
marked, never read as 0. The Live pages' **Slippage** money column uses the opposite
sign convention to these adverse-positive bps: positive means in our favour (better than
the signal price), negative means worse (#799).

## Pre-Submit Hard Caps (#302)

`live_runner/pre_submit_caps.py::enforce_pre_submit_caps()` is the last cap check before
the broker submit on the daemon paths - after sizing, after the submission claim; after
it the entries-only halt re-check runs, then `adapter.submit_order()`. It is called at
both submit choke points (`submit_order_with_risk()` and the Discord dispatch in
`_prepare_claim_and_submit_signal()`). Inside `scripts/live_smoke.py` only the direct
order calls bypass the caps: the `submit_order` calls in
`scripts/live_smoke.py::_ctrader_order_worker` (entry),
`scripts/live_smoke.py::_alpaca_roundtrip_check` (entry) and
`scripts/live_smoke.py::_close_filled_alpaca_position` (close), plus the cTrader close
requests via `ProtoOAClosePositionReq`. The call through `submit_order_with_risk` in
`scripts/live_smoke.py::_ctrader_strategy_e2e_worker` is subject to them like any daemon
path. `live_runner/test_signal_trigger.py::_run` is another direct submit. All of these
are operator tools for manual tests, not daemon paths; an error there therefore has no
cap backstop.
**Independent of the sizing code** are the broker facts: quote, pip value, equity, the
used margin (`get_used_margin`, #359) and the broker's maximum leverage for account and
asset (`get_max_leverage`; on cTrader via `ProtoOASymbol.leverageId` +
`GetDynamicLeverageByID` - the tier value is in cents like `leverageInCents`, 1:200 =
20000, and is divided by 100 before use - clamped to the account's own leverage
`leverageInCents` from `ProtoOATrader`, like Spotware's example with
`min(trader, tier)`; `ProtoOATrader.maxLeverage` is deliberately not read - it is a
uint32 without the "InCents" suffix, only the upper bound for *changes* of the
leverage, against which `leverageInCents` is already validated; if a symbol has no
`leverageId`, the account leverage alone is the upper bound; on Alpaca via
`min(account.multiplier, 2)` - the 4x multiplier is intraday buying power only, Reg T's
2x applies overnight, and no platform order is marked intraday-only; crypto stays at
1x; unknown → 1x). The tier leverage is an upper bound: on cTrader leverage falls with
volume, so the first (smallest) tier applies - the leverage actually applied can be
lower and is further enforced by the broker.
Quantity and price levels, by contrast, come from the sized signal - nothing is
reinvented from the payload.

Refused (fail-closed, ERROR alert `pre_submit_cap_refusal` plus an audit entry via
`record_live_control_audit`) when

| Rule | Condition |
|-------|-----------|
| `qty_cap` | `qty > pre_submit_max_qty` (only when configured) |
| `price_deviation` | `|entry - quote_side| / quote_side > pre_submit_max_price_deviation_fraction` (ask for buy, bid for sell, absolute in both directions) |
| `notional_cap` | `qty * quote * pip_value > pre_submit_max_notional_equity_fraction * equity` (only when the fraction is explicitly configured) |
| `stop_risk` | `qty * |entry - stop| * pip_value > pre_submit_max_risk_multiple * (max_risk_per_trade * equity)` |

The caps add **no notional ceiling of their own below the broker maximum** - the only
notional ceiling of this module is the broker's maximum leverage for account and asset
(#240, decision on #329): if a correctly sized order needs more leverage than the
broker allows, the quantity is **clamped to the free margin** (rounded down to the lot
step) instead of being refused - the remaining caps then run against the clamped size.
Free margin is MT5-style and matches the backtest rule from #355 (#359, the live half
of #347): `equity − used_margin`, i.e. the account equity minus the margin the broker
already holds for open positions (`adapter.get_used_margin` - cTrader sums the
broker-reported `ProtoOAPosition.usedMargin` over all open positions, Alpaca reads
`account.initial_margin` and falls back to Σ |Market Value| / effective leverage
without it); the notional ceiling is `free_margin × broker_maximum`. An unknown broker
leverage fails closed to 1x; an **unknown used margin** causes the order to be
refused (`broker_facts_unavailable`) - unlike the leverage, "assume lower" is the unsafe
direction here, because too small a used margin overestimates free margin. If free
margin is exhausted, the clamp leaves less than one lot step and the order is refused
(`broker_leverage_cap`) - live has no silent skip like the backtest, and the refusal
releases the submission lease. **Known limit:** not-yet-filled entry orders reserve
margin in neither of the two margin figures - neither cTrader `usedMargin` nor Alpaca
`initial_margin` is charged for working orders. Two simultaneous entries therefore each
see the full free margin; the broker refuses the second instead of clamping it.
The clamp is logged at WARNING and audited as `pre_submit_leverage_clamp` (the
`broker_max_leverage_is_upper_bound` field marks the upper-bound property; the audit
data carries `used_margin`, `free_margin` and `leverage_ceiling`; if a refusal by
another cap follows the clamp, two audit rows are written deliberately - clamp and
refusal); if free margin does not allow even one lot step, the order is refused
(`broker_leverage_cap`). The clamp is therefore a backstop against a broken size, not a
platform notional policy: sizing caps the notional per order at
`max_notional_per_trade` (default 1.0; `RiskConfig` allows values > 1 since #240) - the
effective ceiling is `min(configured, broker_max_leverage)`, fail-closed 1× when the
broker maximum is undetermined (`risk.config.effective_max_notional_per_trade`).

Notional and stop risk are measured against the account **equity** - and against the
**mark-to-market** value via `adapter.get_equity()`: on Alpaca that is the broker equity
(`account.equity`), on cTrader the realized `balance` plus the sum of the
broker-reported `netUnrealizedPnL` from `ProtoOAGetPositionUnrealizedPnLReq` (net =
gross + swap + commission, i.e. the more conservative side). An unreadable PnL response
makes `get_equity` fail - a reported realized balance alone would overestimate free
margin in falling markets, the unsafe direction. `get_balance()[1]` stays the
**realized** value (the #267 decision: sizing reads it); only `get_equity` carries the
unrealized part. The caps are therefore not a second sizing but a hard backstop against
broken sizes on the same MTM basis.

In addition, any **unverifiable condition** refuses the order: missing stop, invalid
cap settings, quote/pip value/equity/used margin unavailable or unusable, in particular
a quote without a usable broker time or with a stale one (`stale_quote`, the same rule as the
entry gate, `max_entry_quote_age_seconds`) (`broker_facts_unavailable` /
`broker_facts_unusable` / `stale_quote` / `invalid_cap_config` /
`invalid_entry_gate_config` / `missing_stop_loss` / `unresolved_levels` /
`invalid_qty`). Whether an order is an exit is decided by `is_exit_order` - the same
classification the sizing dispatches on - never by a payload marker: an entry with
`risk_sizing_mode="exit_only"` is capped normally, and the entry path removes
`exit_only`/`risk_sizing_mode` before the adapter. Exit orders never pass the caps -
they reduce exposure, and a cap must not block a flatten.

Settings per deployment (deployment = account + symbols, i.e. the per-account /
per-symbol scope), validated at creation (`validate_pre_submit_cap_settings` in
`create_live_deployment`: type, finiteness, positivity and unique symbol keys) and
again fail-closed at submit:

| Setting | Default | Valid |
|---------|---------|--------|
| `pre_submit_max_qty` | **unlimited** | `> 0`, finite (no universal default: share, lot and 0.01-lot are different instruments) |
| `pre_submit_max_notional_equity_fraction` | **broker leverage** (unknown → 1x) | `> 0` (order notional as a fraction of account equity; only explicitly set = hard reject cap) |
| `pre_submit_max_price_deviation_fraction` | **0.02** | `> 0` |
| `pre_submit_max_risk_multiple` | **2.0** | `> 0` (multiple of the configured `max_risk_per_trade` risk) |
| `pre_submit_symbol_caps` | — | mapping `SYMBOL -> {same keys}`, overrides only for this symbol |

The defaults are conservative backstops against sizing bugs (basis: #146 ~1000x, #184
100x), not trading policy — risk multiple 2.0 and price deviation 2% are accepted per
maintainer decision (2026-11-21), overridable per symbol. A 30 s timeout
(`PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS`) bounds the broker reads; on timeout the
order is refused.

## Kill Switch (#300)

Before every entry `prepare_order_with_risk()` refuses the order when the account is
halted (`live_runner.kill_switch.refuse_entry_while_halted`). The check sits **after** the
exit branch, so it never blocks closing a position, and **before** any broker access: a
halted account costs no round trip.

The state lives in `live_kill_switch` (one row per scope: `global` plus one per live
account) and is re-read on every entry and on every tick - no process cache, or a restart
would lift the halt. The strictest mode wins (`entries` < `orders` < `flatten`); an account
scope can never soften a global halt.

Fail closed deliberately means the cheap side here: an unreadable state or a mode that
cannot be interpreted refuses entries and does not touch the broker. An empty read cannot
be told apart from "nothing is halted" - the one answer a kill switch must never produce
by accident.

Set, lift and read: `scripts/live_kill_switch.py` (CLI) and `/api/live/kill-switch`
(viewer); operating details in `docs/live-deploy-runbook.md`.

## Commission Sign (#184 finding 14)

`live_executions.commission` is a **non-negative cost value** on **all** brokers (fee =
positive, known-null = `0.0`; #285). Net P&L is
`gross - commission` on closed round trips everywhere (viewer, `net_pnl`, Alpaca CFEE
backfill from #143); an unknown fee on still-open exposure is not netted and does not
block `net_pnl`, while an unknown fee inside a pool that is later closed makes it null.
Adapters normalize before storing: cTrader reports `ProtoOADeal.commission` as a signed
cash flow (fee negative) and is negated via `base_adapter.commission_from_signed_cash_flow`; Alpaca reports
no commission (known null `0.0` or NULL, see #124) and backfills CFEE as a positive cost.
Since #285 the value is guarded on the write side: `LiveExecution.commission` validates
through `shared.models.validate_commission_cost` (`mode="before"`; `bool` and numeric
strings are refused too) and raises `ValidationError` on a negative or non-finite value;
at the persistence threshold `LiveExecutionModel.from_live_execution` checks again and
raises `ValueError`. Only this funnel is guarded - a direct `LiveExecutionModel(...)` or
`session.add` does not validate. `commission_from_signed_cash_flow` is the only permitted
conversion of the sign convention; its negative result (i.e. a cTrader rebate) is stored
by the adapter as `commission=NULL` ("fee unknown") plus an ERROR log so the fill is not
lost - how a rebate should actually be represented is an open maintainer decision.
`apply_live_execution_commissions` (Alpaca CFEE) refuses negative values as well. The read
path (`LiveExecutionModel.to_live_execution`) builds a `LiveExecution` and so validates
again; it currently has no production callers - the net-P&L readers consume the raw
`live_executions` rows directly.
Already-stored cTrader rows (before this change) carried the raw negative sign; `init_db`
converts them once via migration (`_migrate_ctrader_commission_to_cost`, `abs` of the
stored value) into a positive cost. Only accounts with broker `ctrader` are affected;
NULL (unknown) and `0.0` stay. The migration is recorded in `schema_data_migrations` and
runs exactly once: since #285 no negative value can be written any more, but a second
`abs` would needlessly touch an already converted value. A cTrader rebate stored before
the change (raw positive) cannot be distinguished from a new fee and stays positive.
`commission_from_signed_cash_flow` refuses non-finite values with `ValueError` (no silent
`0.0`).
Deployment note: stop the daemon before the first start of the new build (see
`docs/live-deploy-runbook.md`); an old build that still writes a raw negative fee after
the migration record is no longer converted.

## Broker Grid (Alpaca)

Alpaca accepts bracket/OTO entries only in whole shares and with SL/TP on the price grid
(0.01 from 1 USD, 0.0001 below that). `AlpacaLiveAdapter` normalizes every entry before it
is persisted: the risk-sized `qty` is rounded **down** to whole shares (below 1 share → refused),
and SL and TP are rounded **toward the entry**. The actual risk therefore never exceeds the
sized budget. An exit-only order capped to the broker position or floored to the quantity
step persists that submitted qty too, so a full fill of it does not read as partly unfilled
(#578). Exit-only orders themselves stay simple market/limit close orders; a
**partial** exit-only order first releases the position's reserved bracket/OCO
protection and places a new OCO for the remaining quantity at the original SL/TP
(or the current trailing level) (#145/#350) - a persisted `exit_reprotection`
marker secures crash recovery, and recovery tops up missing shares once the exit
order is terminal: `connect()` schedules a tracked recovery task (never inline -
`connect` itself runs inside the account order-placement lock and
`_order_book_lock`, and the account lock is not re-entrant) that replays the
marker under the account order lock and then `_order_book_lock`; a terminal
trade update of the exit order on the stream raises an ERROR alert only and
never places orders (maintainer decision 2026-11-22 - the stream replay raced
the exit path's own cancel/submit/re-place), and the marker is also cleared
right after the re-place when the exit order is already fully filled. Marker
clears are never blind (#362): a flat read clears only while none of the
marker-owned orders still work, and the immediate clear after a full fill
re-checks position and open orders first - the position must still match the
planned remainder AND the working protection must cover it, so a fill landing
between the read and the clear still finds the marker and replay resolves it. A
recorded stop that cannot go back because the market is through it closes the
unprotected shares at market in the regular session (#770, "A recorded stop the
market has already passed" in `docs/live-deploy-runbook.md`).

Refused before persistence in addition (ValueError, no signal row, no order): SL/TP on the
wrong side of the entry, SL/TP within one tick of the entry, a missing/invalid SL/TP level,
extended-hours brackets and crypto symbols (Alpaca has no bracket/OTO orders for crypto).

Crypto consequence on main: every Alpaca crypto entry is refused before submission —
`AlpacaLiveAdapter._normalize_bracket_entry` classifies the symbol and raises for
`classify_alpaca_symbol(symbol) == "crypto"` (`live_runner/alpaca_adapter.py`). Even a plain
(non-bracket) crypto entry as
proposed in #241 would be refused today by the entry-deviation gate, because that gate
needs a quote and `AlpacaLiveAdapter.get_quote` requests only
`StockLatestQuoteRequest(feed="iex")` (`live_runner/alpaca_adapter.py`) — there is no
crypto quote path. Crypto bars themselves are available (`get_market_data` uses
`CryptoBarsRequest`), so the blockers are order submission and the gate quote, not market
data. **Pending #241** (BTC on Alpaca as a plain order plus a separately managed stop) has
to change both.

## Broker Grid (cTrader)

cTrader receives SL/TP as relative distances in 1/100000 of the price. The grid is
`10 ** max(0, 5 - price_digits)` of the symbol. Both distances are rounded **down toward
the entry** (`floor`), so the actual risk never exceeds the sized budget: a stop of
1.6 ticks goes out as 1 tick. A stop below one tick is refused (ValueError before
sending); a take profit below one tick is sent as one tick (never 0).

## Periodic Broker Reconciliation (#303)

`live_runner/broker_reconciliation.py` periodically compares the local ledger truth
(`live_executions` fills per deployment) with the broker state per account: net
position per symbol, expected working orders and - where the adapter can list them -
protective stops. The expected order quantity is the normalized submitted qty the
adapter persisted (cTrader volume grid, Alpaca whole shares); a sub-step remainder on
older unnormalized rows is never expected, while a remainder of one broker volume step
or more still is. An unreadable broker state counts as a mismatch (fail closed), but
only stops the deployment's **entries** after
`broker_reconciliation_consecutive_mismatches` consecutive failed passes (default 2)
(the status stays ACTIVE; exits and trailing keep running); a clean pass resets the
counter and lifts the halt. The report is read-only under
`GET /api/live/reconciliation`. Details and open maintainer decisions:
`docs/live-deploy-runbook.md`.

## Implicit Divergence

The `enforce_stop_direction` difference means that:

1. **Backtest**: a trade whose stop sits on the wrong side of the entry is accepted and
   sized from the absolute `|entry − stop|` distance — the stop stays where the signal put
   it. Nothing flips or drops it, so the backtest simulates a trade whose risk
   characteristics differ from the signal's intent.
2. **Live**: such a trade is refused with `position_size=0` (rejection reason
   `bad_stop_direction`).

This prevents unrealistic P&L in live trading, but creates a divergence between backtest
and reality: the same signal is traded in the backtest and refused live.

## Recommendation

The current approach is intentional: live trading should validate more strictly than
backtests. This documentation now exists for it.

## Tests

The three cases this file used to list as a wish list are pinned on main as follows:

| Case (former wish list) | Pinned by |
|---|---|
| Identical inputs → identical output between `RiskEngine.calculate_position_size` and the live path `size_live_signal_for_submission` | `tests/test_risk_consistency.py::test_risk_engine_and_live_size_match_for_valid_signals` (parametrized buy/sell) |
| Both paths use the same `RiskConfig` dataclass defaults | Structural, not a test: there is one `risk/config.py::RiskConfig`, and `RiskEngine()` falls back to `RiskConfig()` itself, so the two paths cannot hold different *raw* defaults. Effective notional-cap resolution still differs by path: live resolves an unset `max_notional_per_trade` to `1.0` while the native engine/signal replay resolve it to the `max_leverage` bound — see `risk/config.py::effective_max_notional_per_trade`. |
| Strict stop-direction check enforced in the live path | `tests/test_risk_consistency.py::test_live_size_rejects_wrong_stop_direction`; the backtest side of the same divergence: `tests/test_risk_consistency.py::test_backtest_engine_allows_wrong_stop_direction` |
| Fallback stop used for sizing (percent fallback, no ATR in metadata) | `tests/test_live_sizing_single_resolver.py::test_daemon_fallback_stop_is_submitted_and_used_for_sizing` and `tests/test_live_sizing_single_resolver.py::test_gate_measures_against_the_fallback_stop_sizing_used` |

Not pinned as a backtest-vs-live parity case: an ATR-based fallback stop computed in both
paths. The fallback itself is one shared `RiskEngine` function
(`risk/engine.py::RiskEngine::_fallback_stop_loss`: ATR × `default_sl_atr_multiplier`, otherwise
`entry_price * fallback_stop_pct`) and is covered on the engine side by
`tests/test_live_execution_safety.py::test_fallback_stop_is_below_entry_for_buys_and_above_for_sells`
(ATR 1.5) and
`tests/validation/test_risk_sizing.py::test_calculate_trade_risk_none_stop_fallback_uses_meta_atr`,
but no test feeds a signal with ATR metadata through the live sizing entry point
`size_live_signal_for_submission`.