# Price Channel Bidirectional

Mean reversion against a 20-bar price channel, long and short, with an
EMA trend filter and an SMA confluence filter. The source sizes at 1% of the
live balance over a daily-ATR distance; the port sizes the same intent as a
fixed risk amount (deviation D4).

- Source: MQL5 EA `Price_Channel_Strategy_Bidirectional.mq5`
  (`strategies/price_channel_bidirectional/mt5/Price_Channel_Strategy_Bidirectional.mq5`).
- Version: 1.0.0
- Converted: 2026-12-17
- Meant for: forex and index CFDs on the chart timeframe the EA runs on
  (M15/H1 in the parity runs); it reads only `PERIOD_CURRENT` plus a D1 ATR,
  no session/clock logic.

## Logic (from the source)

1. **Price channel** (`GetPriceChannelValues`): `upper` = highest high and
   `lower` = lowest low of the last 20 *completed* bars — the EA excludes the
   forming bar (`ArrayMaximum(..., 1, InpChannelPeriod)`).
2. **Long entry**: previous bar closed at/above `lower`, the live bid then
   trades below `lower`, and (when enabled) the ask is above EMA200 and SMA9
   is rising.
3. **Long exit**: previous bar closed at/below `upper`, the live ask then
   trades above `upper` — close the long.
4. **Short entry / short exit**: mirrored — the ask crossing above `upper`
   with the bid below EMA200 and SMA9 falling sells; the bid crossing below
   `lower` closes the short.
5. One position at a time (`g_in_long` / `g_in_short`), `InpTradeDirection`
   gates each side.
6. **Sizing** (`CalculateLotSize`): `lots = balance * InpRiskPercent /
   (D1-ATR * InpATRMultiplier in points)`, floored to the volume
   step and clamped to min/max volume; `InpLotSize` is the fallback when
   money management is off or the ATR copy fails.

Deviation-relevant source details: the EA evaluates its EMA/SMA at buffer
shift 0 (the *forming* bar) and its D1 ATR likewise at the forming day; it
submits CTrade market orders (ask for buys, bid for sells) at the tick where
the level is crossed, with `ORDER_FILLING_FOK` and `InpSlippage`=50 points.

## Parameters (all source inputs plus the sizing bridge)

| Port parameter | EA input | Default | Notes |
|---|---|---|---|
| `channel_period` | `InpChannelPeriod` | 20 | |
| `trade_direction` | `InpTradeDirection` | `both` | `long_only` / `short_only` accepted |
| `ema_period` | `InpEMAPeriod` | 200 | |
| `require_ema_filter` | `InpRequireEMAFilter` | true | |
| `sma_period` | `InpSMAPeriod` | 9 | |
| `require_sma_filter` | `InpRequireSMAFilter` | true | |
| `lot_size` | `InpLotSize` | 0.1 | see deviation D6 — inert while money management is on |
| `magic_number` | `InpMagicNumber` | 13579 | no native counterpart (D6) |
| `use_money_management` | `InpUseMoneyManagement` | true | see D6 |
| `risk_percent` | `InpRiskPercent` | 1.0 | folded into `fixed_risk_amount` (D4) |
| `atr_period` | `InpATRPeriod` | 14 | D1 |
| `atr_multiplier` | `InpATRMultiplier` | 1.0 | |
| `slippage_points` | `InpSlippage` | 50 | inert: parity and golden run with `slippage: none` (D6) |
| `debug_mode` | `InpDebugMode` | false | logging only |
| `fixed_risk_amount` | — (platform bridge) | 1000.0 | = 1% of the 100000 tester deposit (D5) |

## Deviations

- **D1 — per-tick EA, bar engine.** The EA acts on every tick; the port emits
  one signal per bar and lets the engine fill:
  - the entry is a **resting limit order** at `bound +/- the bar spread` with
    `entry_expiry_bars = 1`, re-signalled while the EA would still be flat —
    the engine's ask-side trigger for a long (`ask_low <= level`) is the same
    crossing as the EA's `bid < lower` (contract §1 "Pending entry orders"),
    except that the engine's limit trigger is INCLUSIVE while the EA needs a
    strict cross: a bar whose low touches the bound exactly fills in the port
    and does not in the EA (measured on EURUSD H1 2024-01..06: 10 exact touches
    vs 358 strict crossings, ~2.7% of trigger bars);
  - the exit is a **level exit** (`exit_order_type="level"`) at the opposite
    bound, raised on the bar whose traded range reaches the level, so it
    fills intrabar on the signal bar (contract §2) — the EA closes at the
    first crossing tick of the same bar.
  Fill-price differences are the documented limit-vs-market conventions: the
  EA's market order fills at the touching ask/bid (so a bar that undershoots
  the bound gives the EA a better fill than the level), and the level offset
  uses the *signal* bar's spread while the EA pays the *fill* tick's spread.
- **D2 — indicator shift.** The EA reads EMA200/SMA9 at the forming bar
  (`CopyBuffer(..., 0, ...)`); the port reads the last *completed* bar (the
  shift-1 equivalent), the non-look-ahead bar-level equivalent. A filter can
  therefore flip one bar earlier/later than the EA on borderline bars — and for
  this EA it is structural, not marginal: at a strict channel break the EA's
  forming-bar SMA read contradicts its own trigger (see the PR comment), so
  the EA as coded blocks nearly all entries while the port trades.
- **D3 — D1 ATR of the forming day.** The EA reads `iATR(PERIOD_D1, 14)` at
  shift 0 — the *forming* UTC day (the custom symbol builds D1 bars on the UTC
  clock from the same M1 bars the run timeframe aggregates). The port
  reproduces that value from the frame's own bars: the running day high/low
  against the previous existing day's close, averaged over the last 14
  existing days (`shared/indicators/presets.py` documents MT5's iATR as a
  simple moving average of the true range; MQL5 docs, `iATR`). The ATR is
  *sizing-only*: no protective stop is ever armed from it, matching the EA,
  which has no stop loss.
- **D4 — sizing amount.** `fixed_risk_amount = 1000.0` is the EA's
  `InpRiskPercent = 1.0` of the 100000 tester deposit. The MT5-parity
  protocol sizes from a fixed amount (`docs/sizing-semantics.md`), so the
  port's per-trade risk does not follow the balance: after realized P&L moves
  the balance, the EA's lots scale with it and the port's do not. Quantity
  drift in parity is expected to be proportional to the balance change.
- **D5 — ATR-copy failure.** When the EA's `CopyBuffer` for the D1 ATR fails
  or returns a non-positive value it falls back to `InpLotSize`; the port has
  no fixed-lot sizing mode and instead skips that entry (no usable sizing
  distance). With the 30 warm-up days of a parity run the D1 ATR is always
  valid inside the measured window, so this only bites during warm-up.
- **D6 — inputs with no native counterpart.** `InpUseMoneyManagement = false`
  (fixed 0.1 lots), `InpMagicNumber`, `InpSlippage` (parity/golden run with
  `slippage: none` on both sides) and `ORDER_FILLING_FOK` are not modelled;
  the parameters are carried for fidelity but are inert in the port.
- **D7 — direction conflict on one bar.** When a single bar completes both a
  long and a short setup, the port signals the long, mirroring the EA's
  `OnTick` block order; the EA's actual choice depends on tick order inside
  the bar.
- **D8 — same-bar round trip.** A bar that spans from below the lower bound
  to above the upper bound books entry+exit on that bar in the port
  regardless of intrabar order; MT5's synthetic tick order ("high and low in
  the order MT5 derives from the bar's shape", `references/mt5.md`) decides
  whether the EA's exit could happen at all after its entry tick.
- **D9 — pre-existing positions.** The EA's `OnInit` adopts positions already
  open on the symbol and carrying `InpMagicNumber`; a backtest cannot express
  that, both sides start flat.
- **D11 — position state runs over the loaded frame.** The port replays the
  EA's one-position-at-a-time bookkeeping across the whole frame the engine
  loads, but the engine only creates orders from `start_date` and ignores
  signal rows in the warm-up window (`warmup_start`). A fill the port predicts
  inside the warm-up window can therefore leave the simulated state long/short
  into the trading window and suppress entries the flat engine would have
  placed. The strategy contract gives `generate_signals` no trading boundary,
  so this is a platform-level gap, not a port bug: the strategy cannot know
  which bars the engine will skip. Parity avoids it for this strategy by
  running with `warmup_days: 0` (both sides cold-start at the window), and the
  golden runs without `warmup_start` — under which the simulated state is
  flat exactly where the engine starts trading.
- **D10 — trace-only EA edit.** `TE_Trace(...)` calls (channel bounds, prev
  close, bid/ask, EMA, SMA, D1 ATR) were added to the `.mq5` for the CI
  parity debug loop. `tools/mt5_ci/TradeExport.mqh` is injected into a copy
  by `.github/workflows/backtest-mt5.yml`; the committed EA source does not
  compile on its own without that injection (`TE_Trace` is undefined).

## Version

1.0.0 — first port of the EA.