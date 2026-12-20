"""Donchian channel breakout with EMA trend filter, ATR stop and RR target.

Vectorized port of the MQL5 EA ``mt5/DonchianBreakoutATR.mq5`` (parity target,
see ``mt5/parity.yaml`` and ``README.md``).

EA semantics reproduced here (all decisions on the last CLOSED bar, fills at
the next bar's open — the platform's market-entry convention):

- Channel: highest high / lowest low of the ``breakout`` bars *before* the
  signal bar (the EA loops ``i = 2 .. breakout + 1`` relative to the forming
  bar, i.e. the ``breakout`` bars preceding bar 1).
- Signal: ``close[signal] > channel_hi`` -> long, ``close[signal] <
  channel_lo`` -> short (strict), optionally gated by ``close[signal]`` vs
  the ``ema_period`` EMA of closes (``0`` disables the filter).
- Stop distance ``slD = sl_atr * ATR(atr_period)``; take profit at
  ``rr * slD`` from the entry side, with the broker minimum-distance clamps
  the EA applies against bid/ask (``minD = (STOPS_LEVEL + 1) * point``).
- One position at a time: the EA's ``HasPosition`` (magic + symbol) is
  mirrored by an internal state machine that tracks the protective SL/TP
  the engine will arm, so no new entry is signalled while a position is
  still open at the next bar's open.
- Session window and spread filter are evaluated at the *entry* bar's open
  (the EA reads ``TimeCurrent()``/``SYMBOL_SPREAD`` on the first tick of the
  new bar).

Indicators use the MT5 parity presets: ``iATR`` is an SMA of the true range
(``atr_mt5_iatr``) and ``iMA(MODE_EMA)`` is a first-seeded EMA with values
from the first bar (``ema_first_seed``).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from shared.indicators import core, presets
from shared.strategy_markers import signal_markers

STRATEGY_META = {
    "name": "donchian_breakout_atr",
    "version": "1.0.0",
    "source_url": "mt5/DonchianBreakoutATR.mq5",
    "notes": (
        "MT5 parity port of DonchianBreakoutATR.mq5: N-bar Donchian breakout "
        "(channel over the bars before the signal bar), optional EMA trend "
        "filter, ATR stop distance, RR take profit, one position at a time, "
        "server-hour window and max-spread filters. Percent-of-equity risk "
        "(InpRiskPct) is engine configuration: set ``risk_per_trade_pct`` on "
        "the job (parity.yaml declares it), never a strategy parameter."
    ),
    "parameters": {
        "breakout": 20,
        "ema_period": 200,
        "atr_period": 14,
        "sl_atr": 2.0,
        "rr": 3.0,
        "max_spread": 0,
        "start_hour": 0,
        "end_hour": 24,
        "stops_level_points": 0,
        "point": 0.0,
        "magic_number": 770011,
    },
    "tags": {
        "type": ["breakout", "donchian", "trend"],
        "source": "mql5-conversion",
        "complexity": "medium",
    },
}


def _param(params: dict, key: str, default: float) -> float:
    value = params.get(key, default)
    if value is None or value == "":
        return float(default)
    return float(value)


def _param_int(params: dict, key: str, default: int) -> int:
    return int(_param(params, key, default))


def _finite(value: float) -> bool:
    return math.isfinite(value)


def _col(df: pd.DataFrame, name: str) -> pd.Series | None:
    if name in df.columns:
        return pd.to_numeric(df[name], errors="coerce").astype(float)
    return None


def _normalize_price(price: float, point: float) -> float:
    """``NormalizeDouble(price, digits)`` with digits derived from ``point``.

    ``point`` is the symbol's minimum price step (``tick_size`` on parity
    runs); ``digits`` is the count of decimals that represents it, matching
    the contract specs' digits (forex 1e-5 -> 5, metals/indices 1e-3 -> 3).
    Without a usable point the price is rounded to 8 decimals — finer than
    any contract spec, so it never moves a level by a whole tick.
    """
    if not _finite(price):
        return price
    if point > 0 and point < 1:
        digits = max(0, round(-math.log10(point)))
    else:
        digits = 8
    factor = 10.0**digits
    # Round half away from zero (MQL5 NormalizeDouble), prices are positive.
    return math.floor(price * factor + 0.5) / factor


def generate_signals(df: pd.DataFrame, params: dict | None = None):
    p = params or {}
    breakout = _param_int(p, "breakout", 20)
    ema_period = _param_int(p, "ema_period", 200)
    atr_period = _param_int(p, "atr_period", 14)
    sl_atr = _param(p, "sl_atr", 2.0)
    rr = _param(p, "rr", 3.0)
    max_spread = _param(p, "max_spread", 0)
    start_hour = _param_int(p, "start_hour", 0)
    end_hour = _param_int(p, "end_hour", 24)
    stops_level_points = _param(p, "stops_level_points", 0)
    point = _param(p, "point", 0.0)
    if point <= 0:
        point = _param(p, "tick_size", 0.0)

    if breakout < 1:
        raise ValueError(f"breakout must be >= 1, got {breakout}")
    if atr_period < 1:
        raise ValueError(f"atr_period must be >= 1, got {atr_period}")
    if ema_period < 0:
        raise ValueError(f"ema_period must be >= 0, got {ema_period}")

    n = len(df)
    open_ = pd.to_numeric(df["open"], errors="coerce").astype(float)
    high = pd.to_numeric(df["high"], errors="coerce").astype(float)
    low = pd.to_numeric(df["low"], errors="coerce").astype(float)
    close = pd.to_numeric(df["close"], errors="coerce").astype(float)

    ask_open = _col(df, "ask_open")
    bid_open = _col(df, "bid_open")
    ask_high = _col(df, "ask_high")
    ask_low = _col(df, "ask_low")
    ask_close = _col(df, "ask_close")
    bid_close = _col(df, "bid_close")

    tr = core.true_range(high, low, close, first_bar="hl")
    atr = presets.atr_mt5_iatr(tr, atr_period)
    channel_hi = high.shift(1).rolling(breakout, min_periods=breakout).max()
    channel_lo = low.shift(1).rolling(breakout, min_periods=breakout).min()
    ema = (
        presets.ema_first_seed(close, ema_period) if ema_period > 0 else None
    )

    # Bar open times in UTC; the EA's TimeCurrent() on the parity custom
    # symbol is the same UTC clock.
    if "timestamp" in df.columns:
        times = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        hours = times.dt.hour.to_numpy(dtype=float)
    else:
        idx = pd.DatetimeIndex(df.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        hours = idx.hour.to_numpy(dtype=float)

    # Broker minimum stop distance: (STOPS_LEVEL + 1) * point.  The parity
    # custom symbol sets STOPS_LEVEL = 0, i.e. one point; live symbols may
    # carry a larger value via ``stops_level_points``.
    min_distance = (stops_level_points + 1.0) * point if point > 0 else 0.0

    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    direction = pd.Series(index=df.index, dtype="object")
    stop_loss_out = pd.Series(np.nan, index=df.index, dtype=float)
    stop_distance_out = pd.Series(np.nan, index=df.index, dtype=float)
    take_profit_out = pd.Series(np.nan, index=df.index, dtype=float)

    warmup = max(breakout, atr_period)
    pending: dict | None = None
    position: dict | None = None

    def _hit_stop_take(position_: dict, i: int) -> bool:
        """Whether bar ``i`` touches the armed SL or TP (engine trigger sides)."""
        if position_["dir"] == "LONG":
            # LONG SL/TP trigger on the bid side (canonical OHLC).
            sl_hit = _finite(low.iloc[i]) and low.iloc[i] <= position_["sl"]
            tp_hit = _finite(high.iloc[i]) and high.iloc[i] >= position_["tp"]
        else:
            # SHORT SL/TP trigger on the ask side (#472).
            up = ask_high.iloc[i] if ask_high is not None else high.iloc[i]
            dn = ask_low.iloc[i] if ask_low is not None else low.iloc[i]
            sl_hit = _finite(up) and up >= position_["sl"]
            tp_hit = _finite(dn) and dn <= position_["tp"]
        return bool(sl_hit or tp_hit)

    for i in range(warmup, n):
        # A signal emitted on bar i-1 fills at bar i's open: arm the
        # position with the prices the engine will use (fill +- stop
        # distance for the SL, the emitted level for the TP).
        if pending is not None and i == pending["fill_bar"]:
            if pending["dir"] == "LONG":
                fill = (
                    float(ask_open.iloc[i])
                    if ask_open is not None and _finite(ask_open.iloc[i])
                    else float(open_.iloc[i])
                )
                sl = fill - pending["stop_dist"]
            else:
                fill = (
                    float(bid_open.iloc[i])
                    if bid_open is not None and _finite(bid_open.iloc[i])
                    else float(open_.iloc[i])
                )
                sl = fill + pending["stop_dist"]
            position = {
                "dir": pending["dir"],
                "sl": sl,
                "tp": pending["tp"],
                "fill_idx": i,
            }
            pending = None

        # SL/TP manage the exit; the position is flat again at the next
        # bar's open once either level was touched on bar i.
        if position is not None and i >= position["fill_idx"]:
            if _hit_stop_take(position, i):
                position = None

        # The EA decides on the first tick of bar i+1: it needs a fill bar.
        if i >= n - 1 or position is not None:
            continue

        hi = channel_hi.iloc[i]
        lo = channel_lo.iloc[i]
        a = atr.iloc[i]
        c1 = close.iloc[i]
        if not (_finite(hi) and _finite(lo) and _finite(a) and _finite(c1)):
            continue
        sl_dist_raw = sl_atr * a
        if sl_dist_raw <= 0:
            continue

        # Filters the EA applies at order time (first tick of bar i+1).
        j = i + 1
        hour_raw = float(hours[j])
        if not _finite(hour_raw):
            continue
        hour = int(hour_raw)
        if hour < start_hour or hour >= end_hour:
            continue
        if max_spread > 0:
            if ask_open is not None and bid_open is not None:
                spread = float(ask_open.iloc[j]) - float(bid_open.iloc[j])
            elif ask_close is not None and bid_close is not None:
                spread = float(ask_close.iloc[i]) - float(bid_close.iloc[i])
            else:
                spread = 0.0
            spread_points = spread / point if point > 0 else spread
            if spread_points > max_spread:
                continue

        long_ok = True
        short_ok = True
        if ema is not None:
            e = ema.iloc[i]
            if not _finite(e):
                continue
            long_ok = c1 > e
            short_ok = c1 < e

        # Entry-side prices the EA reads at send time (first tick of the
        # entry bar): the platform's market fill is that bar's open, so the
        # open ask/bid is the exact analogue — not the signal bar's close.
        ask_ref = (
            float(ask_open.iloc[j])
            if ask_open is not None and _finite(ask_open.iloc[j])
            else float(open_.iloc[j])
        )
        bid_ref = (
            float(bid_open.iloc[j])
            if bid_open is not None and _finite(bid_open.iloc[j])
            else float(open_.iloc[j])
        )
        spread_ref = max(ask_ref - bid_ref, 0.0)

        is_long = c1 > hi and long_ok
        is_short = (not is_long) and c1 < lo and short_ok
        if not (is_long or is_short):
            continue

        # EA order-time levels: slD = sl_atr * ATR, minD = (STOPS_LEVEL+1)
        # * point.  Long: sl = min(ask - slD, bid - minD), tp = max(ask +
        # slD*rr, bid + minD); short mirrored.  The clamped stop makes the
        # effective distance max(slD, spread + minD) on both sides — emitted
        # as ``stop_distance`` so sizing never inherits fill-price noise.
        stop_dist = max(sl_dist_raw, spread_ref + min_distance)
        if is_long:
            sl_level = min(ask_ref - sl_dist_raw, bid_ref - min_distance)
            tp = max(ask_ref + sl_dist_raw * rr, bid_ref + min_distance)
        else:
            sl_level = max(bid_ref + sl_dist_raw, ask_ref + min_distance)
            tp = min(bid_ref - sl_dist_raw * rr, ask_ref - min_distance)
        sl_level = _normalize_price(sl_level, point)
        tp = _normalize_price(tp, point)

        entries.iloc[i] = True
        direction.iloc[i] = "LONG" if is_long else "SHORT"
        stop_loss_out.iloc[i] = sl_level
        stop_distance_out.iloc[i] = stop_dist
        take_profit_out.iloc[i] = tp
        pending = {
            "dir": "LONG" if is_long else "SHORT",
            "stop_dist": stop_dist,
            "tp": tp,
            "fill_bar": j,
        }

    indicators_dict = {
        "channel_hi": channel_hi,
        "channel_lo": channel_lo,
        "atr": atr,
        "direction": direction,
        "stop_loss": stop_loss_out,
        "stop_distance": stop_distance_out,
        "take_profit": take_profit_out,
    }
    if ema is not None:
        indicators_dict["ema"] = ema

    drawings = signal_markers(
        df,
        [
            (entries & (direction == "LONG"), "belowBar", "arrowUp", "#22c55e", "Long", 30),
            (entries & (direction == "SHORT"), "aboveBar", "arrowDown", "#f97316", "Short", 30),
        ],
    )

    return entries, exits, indicators_dict, drawings
