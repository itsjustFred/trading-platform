# Donchian Breakout ATR

## Source
- Original: MQL5 (MetaTrader 5), `strategies/donchian_breakout_atr/mt5/DonchianBreakoutATR.mq5`
- Author: Minh Hung Nguyen
- Converted: 2026-12-20

## Target
Donchian channel breakout with an optional EMA trend filter. On each new bar the EA reads the last closed bar: if its close exceeds the highest high of the previous `Breakout` bars it goes long (below the lowest low it goes short), provided the close is on the right side of the `Ema_Period` EMA of closes. The stop is `Sl_Atr * ATR(Atr_Period)` from the entry price and the target is `RR` times the stop distance. One position per symbol at a time; an optional server-hour window and a max-spread filter gate entries. Sizing risks `InpRiskPct` percent of balance per trade.

## Symbols / timeframes
- Intended for liquid CFD/FX symbols on intraday-to-swing timeframes; the parity runs use EURUSD H1 and XAUUSD H1.

## Deviations from the EA
- `InpRiskPct` is not a strategy parameter: percent-of-equity sizing is engine configuration (`risk_per_trade_pct` on the job; `mt5/parity.yaml` declares `0.01` to mirror the EA default `1.0`). `scripts/mt5_parity.py` gained an optional `risk_per_trade_pct` key for exactly this.
- Order-time prices: the EA reads `Ask`/`Bid`/`SYMBOL_SPREAD`/`TimeCurrent()` on the first tick of the entry bar. The platform's market fill is that bar's open, so the port anchors the SL/TP levels, the spread clamp and the session/spread filters at the entry bar's `ask_open`/`bid_open`/`open` — the exact analogue of the EA's order-time read. Sizing distance is the raw `slD` (`InpSlAtr * ATR`): the EA's `LotsForRisk` runs before the broker minimum-distance clamp, so `stop_distance` carries `slD`. The emitted `stop_loss` carries the EA's clamped level; at fill the engine re-anchors the armed stop at `fill -/+ stop_distance`, which equals the EA's `ask/bid -/+ slD` whenever the clamp does not bind (it only binds for degenerate ATR distances).
- `SYMBOL_TRADE_STOPS_LEVEL` is mirrored by the `stops_level_points` parameter (default `0`, matching the parity custom symbol which sets it to `0`, so `minD = 1 * point`). `point` falls back to the `tick_size` sizing parameter.
- `NormalizeDouble(sl/tp, digits)` is reproduced with digits derived from `point` (1e-5 -> 5, 1e-3 -> 3); the SL distance itself is not re-normalized, so the armed stop can differ from the EA's by at most half a point.
- Position-state tracking: the EA's `HasPosition` is mirrored by an internal simulation of the armed SL/TP (engine trigger sides: LONG on bid, SHORT on ask). The engine resolves same-bar SL+TP touches with its own priority; the port only needs flat/not-flat for re-entry gating, so either hit frees the slot at the next bar's open — matching the EA.
- `MarginOk`/`OrderCalcMargin` has no direct equivalent: the EA *rejects* the order when free margin is insufficient, while the engine's free-margin/leverage clamps (`max_leverage`, exposure caps) can instead *shrink* the quantity and still submit — a real behavioural difference on margin-bound trades, accepted because parity runs start with ample margin.
- Lot sizing: the EA floors lots to `SYMBOL_VOLUME_STEP` and clamps `[min, max]`; the parity bridge expresses the same grid through `lot_step`/`min_lot`/`max_lot`. On the percent-risk path the engine does not re-floor quantity to the lot grid (bounded by one `lot_step`, <0.2% of a typical size) — an accepted engine-level difference.
- `InpMagic`/`magic_number` is carried as metadata only; the platform has one strategy instance per symbol.
- Warm-up: `generate_signals` sees the whole frame including warm-up bars, and the one-position state machine advances over them — a warm-up signal could leave a phantom position open at `range.from` that blocks the first trading-window entries (the same class of bug #743 fixed with `warmup_days: 0`). `mt5/parity.yaml` therefore declares `warmup_days: 0`: both sides start their history at the window start.
- EMA warm-up boundary: MT5's `iMA` produces no value until `ema_period` bars of history exist, so the EA's `CopyBuffer` fails and it returns early — the port reproduces this by keeping the EMA gate shut for signal bars `i < ema_period - 1` even though the `ema_first_seed` preset emits values from bar 0. The ATR (`iATR`, SMA of TR) and the Donchian channel need no extra gate: `atr_mt5_iatr` first validates at bar `atr_period - 1` like MT5, and the channel is already NaN until `breakout` prior bars exist. Note the two sides are NOT symmetric during the first `ema_period` bars — that is the point: MT5 cannot trade there either, which is why the early-window unmatched trades disappeared once the gate was added.
