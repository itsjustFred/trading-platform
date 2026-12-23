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
- Sizing distance is the RAW ``slD`` — the EA's ``LotsForRisk`` runs before
  the broker clamp, so ``stop_distance`` carries ``slD`` while the armed
  ``stop_loss`` carries the clamped level.
- One position at a time: the EA's ``HasPosition`` (magic + symbol) is
  mirrored by an internal state machine that tracks the protective SL/TP
  the engine will arm, so no new entry is signalled while a position is
  still open at the next bar's open.
- Session window and spread filter are evaluated at the *entry* bar's open
  (the EA reads ``TimeCurrent()``/``SYMBOL_SPREAD`` on the first tick of the
  new bar); a spread that cannot be measured rejects the entry, like the
  EA's always-available ``SYMBOL_SPREAD``.

Indicators use the MT5 parity presets: ``iATR`` is an SMA of the true range
(``atr_mt5_iatr``) and ``iMA(MODE_EMA)`` is a first-seeded EMA with values
from the first bar (``ema_first_seed``).
"""

from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np
import pandas as pd

from shared.indicators import core, presets
from shared.strategy_markers import signal_markers
from shared.trading_start import first_entry_bar

STRATEGY_META = {
    "name": "donchian_breakout_atr",
    "version": "1.0.1",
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
    Any positive point maps through ``round(-log10(point))`` clamped to
    [0, 8]; a missing/non-positive point falls back to 8 decimals — finer
    than any contract spec, so it never moves a level by a whole tick.
    """
    if not _finite(price):
        return price
    if _finite(point) and point > 0:
        digits = max(0, min(8, round(-math.log10(point))))
    else:
        digits = 8
    factor = 10.0**digits
    # Round half away from zero (MQL5 NormalizeDouble), prices are positive.
    return math.floor(price * factor + 0.5) / factor


def _bar_hours(df: pd.DataFrame) -> np.ndarray:
    """Bar open hours in UTC — the EA's ``TimeCurrent()`` on the parity
    custom symbol is the same UTC clock."""
    if "timestamp" in df.columns:
        times = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        return times.dt.hour.to_numpy(dtype=float)
    idx = pd.DatetimeIndex(df.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    return idx.hour.to_numpy(dtype=float)


def _entry_refs(
    ask_open: pd.Series | None,
    bid_open: pd.Series | None,
    open_: pd.Series,
    j: int,
) -> tuple[float, float]:
    """Ask/bid the EA reads at send time (first tick of entry bar ``j``):
    the platform's market fill is that bar's open."""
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
    return ask_ref, bid_ref


def _spread_ok(
    ask_open: pd.Series | None,
    bid_open: pd.Series | None,
    ask_close: pd.Series | None,
    bid_close: pd.Series | None,
    i: int,
    j: int,
    point: float,
    max_spread: float,
) -> bool:
    """Order-time spread filter (``SYMBOL_SPREAD`` at the first tick of bar
    ``j``). An unmeasurable spread rejects the entry — the EA's spread is
    always available, so a missing/NaN quote cannot pass the filter."""
    if max_spread <= 0:
        return True
    if ask_open is not None and bid_open is not None:
        spread = float(ask_open.iloc[j]) - float(bid_open.iloc[j])
    elif ask_close is not None and bid_close is not None:
        spread = float(ask_close.iloc[i]) - float(bid_close.iloc[i])
    else:
        return False
    spread_points = spread / point if point > 0 else spread
    return _finite(spread_points) and spread_points <= max_spread


def _order_levels(
    is_long: bool,
    ask_ref: float,
    bid_ref: float,
    sl_dist_raw: float,
    rr: float,
    min_distance: float,
    point: float,
) -> tuple[float, float]:
    """EA order-time levels -> ``(stop_loss, take_profit)``.

    ``slD`` is the raw ATR distance the EA feeds ``LotsForRisk`` (before the
    broker clamp); the armed SL is the clamped level — long:
    ``sl = min(ask - slD, bid - minD)``, ``tp = max(ask + slD*rr,
    bid + minD)``; short mirrored.  ``stop_distance`` carries the RAW
    ``slD`` — that is what the EA sizes from.
    """
    if is_long:
        sl_level = min(ask_ref - sl_dist_raw, bid_ref - min_distance)
        tp = max(ask_ref + sl_dist_raw * rr, bid_ref + min_distance)
    else:
        sl_level = max(bid_ref + sl_dist_raw, ask_ref + min_distance)
        tp = min(bid_ref - sl_dist_raw * rr, ask_ref - min_distance)
    return _normalize_price(sl_level, point), _normalize_price(tp, point)


def _fill_price(
    is_long: bool,
    ask_open: pd.Series | None,
    bid_open: pd.Series | None,
    open_: pd.Series,
    i: int,
) -> float:
    """Fill-side open of bar ``i``: ask for a buy, bid for a sell."""
    side = ask_open if is_long else bid_open
    if side is not None and _finite(side.iloc[i]):
        return float(side.iloc[i])
    return float(open_.iloc[i])


def _hit_stop_take(position: dict, i: int, ask_high, ask_low, high, low) -> bool:
    """Whether bar ``i`` touches the armed SL or TP (engine trigger sides)."""
    if position["dir"] == "LONG":
        # LONG SL/TP trigger on the bid side (canonical OHLC).
        sl_hit = _finite(low.iloc[i]) and low.iloc[i] <= position["sl"]
        tp_hit = _finite(high.iloc[i]) and high.iloc[i] >= position["tp"]
    else:
        # SHORT SL/TP trigger on the ask side (#472).
        up = ask_high.iloc[i] if ask_high is not None else high.iloc[i]
        dn = ask_low.iloc[i] if ask_low is not None else low.iloc[i]
        sl_hit = _finite(up) and up >= position["sl"]
        tp_hit = _finite(dn) and dn <= position["tp"]
    return bool(sl_hit or tp_hit)


class _SignalContext(NamedTuple):
    """Resolved params and per-bar series for one ``generate_signals`` run.

    Bundled so ``_evaluate_entry`` and the position-state helpers stay under
    the parameter-count/complexity limits without threading a dozen locals.
    NamedTuple, not dataclass: strategy modules are loaded via
    ``spec_from_file_location`` without a ``sys.modules`` entry, which
    breaks ``dataclass`` field resolution.
    """

    n: int
    warmup: int
    open_: pd.Series
    high: pd.Series
    low: pd.Series
    close: pd.Series
    hours: np.ndarray
    channel_hi: pd.Series
    channel_lo: pd.Series
    atr: pd.Series
    ema: pd.Series | None
    ema_period: int
    ask_open: pd.Series | None
    bid_open: pd.Series | None
    ask_high: pd.Series | None
    ask_low: pd.Series | None
    ask_close: pd.Series | None
    bid_close: pd.Series | None
    sl_atr: float
    rr: float
    max_spread: float
    start_hour: int
    end_hour: int
    min_distance: float
    point: float


def _resolve_context(df: pd.DataFrame, params: dict | None) -> _SignalContext:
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

    open_ = pd.to_numeric(df["open"], errors="coerce").astype(float)
    high = pd.to_numeric(df["high"], errors="coerce").astype(float)
    low = pd.to_numeric(df["low"], errors="coerce").astype(float)
    close = pd.to_numeric(df["close"], errors="coerce").astype(float)

    tr = core.true_range(high, low, close, first_bar="hl")
    atr = presets.atr_mt5_iatr(tr, atr_period)
    channel_hi, channel_lo = presets.donchian_channel(high, low, breakout)
    ema = presets.ema_first_seed(close, ema_period) if ema_period > 0 else None

    # Broker minimum stop distance: (STOPS_LEVEL + 1) * point.  The parity
    # custom symbol sets STOPS_LEVEL = 0, i.e. one point; live symbols may
    # carry a larger value via ``stops_level_points``.
    min_distance = (stops_level_points + 1.0) * point if point > 0 else 0.0

    return _SignalContext(
        n=len(df),
        # First bar the EA could possibly trade: the channel needs
        # ``breakout`` prior bars (i >= breakout) and iATR's first value
        # lands at index ``atr_period - 1`` — ``max`` of the two, NOT
        # ``atr_period`` which would skip the first valid ATR bar when
        # atr_period > breakout. The EMA boundary is enforced in
        # ``_ema_gate`` (the preset emits values before MT5's iMA does).
        warmup=max(breakout, atr_period - 1),
        open_=open_,
        high=high,
        low=low,
        close=close,
        hours=_bar_hours(df),
        channel_hi=channel_hi,
        channel_lo=channel_lo,
        atr=atr,
        ema=ema,
        ema_period=ema_period,
        ask_open=_col(df, "ask_open"),
        bid_open=_col(df, "bid_open"),
        ask_high=_col(df, "ask_high"),
        ask_low=_col(df, "ask_low"),
        ask_close=_col(df, "ask_close"),
        bid_close=_col(df, "bid_close"),
        sl_atr=sl_atr,
        rr=rr,
        max_spread=max_spread,
        start_hour=start_hour,
        end_hour=end_hour,
        min_distance=min_distance,
        point=point,
    )


def _entry_window_ok(ctx: _SignalContext, i: int, j: int) -> bool:
    """Session-hour and spread gates evaluated at the entry bar's open."""
    hour_raw = float(ctx.hours[j])
    if not _finite(hour_raw):
        return False
    hour = int(hour_raw)
    if hour < ctx.start_hour or hour >= ctx.end_hour:
        return False
    return _spread_ok(
        ctx.ask_open,
        ctx.bid_open,
        ctx.ask_close,
        ctx.bid_close,
        i,
        j,
        ctx.point,
        ctx.max_spread,
    )


def _ema_gate(ctx: _SignalContext, i: int, close_i: float) -> tuple[bool, bool]:
    """``(long_ok, short_ok)`` against the optional EMA trend filter.

    MT5's ``iMA`` has no value until ``ema_period`` bars of history exist —
    the EA's ``CopyBuffer`` fails and it returns early — so the gate stays
    shut for signal bars ``i < ema_period - 1`` even though the
    first-seeded preset already emits values from bar 0.
    """
    if ctx.ema is None:
        return True, True
    if i < ctx.ema_period - 1:
        return False, False
    e = ctx.ema.iloc[i]
    if not _finite(e):
        return False, False
    return close_i > e, close_i < e


def _evaluate_entry(ctx: _SignalContext, i: int) -> dict | None:
    """Evaluate the EA's entry decision for signal bar ``i`` (fill bar
    ``i + 1``). Returns the emitted levels or ``None``."""
    hi = ctx.channel_hi.iloc[i]
    lo = ctx.channel_lo.iloc[i]
    a = ctx.atr.iloc[i]
    c1 = ctx.close.iloc[i]
    if not (_finite(hi) and _finite(lo) and _finite(a) and _finite(c1)):
        return None
    sl_dist_raw = ctx.sl_atr * a
    if sl_dist_raw <= 0:
        return None

    # Filters the EA applies at order time (first tick of bar i+1).
    if not _entry_window_ok(ctx, i, i + 1):
        return None

    long_ok, short_ok = _ema_gate(ctx, i, c1)
    is_long = c1 > hi and long_ok
    is_short = (not is_long) and c1 < lo and short_ok
    if not (is_long or is_short):
        return None

    ask_ref, bid_ref = _entry_refs(
        ctx.ask_open, ctx.bid_open, ctx.open_, i + 1
    )
    sl_level, tp = _order_levels(
        is_long, ask_ref, bid_ref, sl_dist_raw, ctx.rr, ctx.min_distance, ctx.point
    )
    return {
        "dir": "LONG" if is_long else "SHORT",
        "sl": sl_level,
        "tp": tp,
        # Raw slD: the EA's LotsForRisk sizes from it before the clamp, and
        # the engine re-anchors the armed SL at fill -/+ this distance.
        "sizing_dist": sl_dist_raw,
    }


def _fill_pending(
    pending: dict, i: int, ctx: _SignalContext
) -> dict:
    """Arm the position a bar-``i-1`` signal fills at bar ``i``'s open,
    using the prices the engine will use (fill -/+ stop distance for the
    SL, the emitted level for the TP)."""
    is_long_fill = pending["dir"] == "LONG"
    fill = _fill_price(is_long_fill, ctx.ask_open, ctx.bid_open, ctx.open_, i)
    sign = -1.0 if is_long_fill else 1.0
    return {
        "dir": pending["dir"],
        "sl": fill + sign * pending["sizing_dist"],
        "tp": pending["tp"],
        "fill_idx": i,
    }


def _position_closed(position: dict, i: int, ctx: _SignalContext) -> bool:
    """Whether bar ``i`` touches the armed SL or TP (engine trigger
    sides): flat again at the next bar's open."""
    return _hit_stop_take(
        position, i, ctx.ask_high, ctx.ask_low, ctx.high, ctx.low
    )


def _record_entry(
    i: int,
    decision: dict,
    entries: pd.Series,
    direction: pd.Series,
    stop_loss_out: pd.Series,
    stop_distance_out: pd.Series,
    take_profit_out: pd.Series,
) -> None:
    entries.iloc[i] = True
    direction.iloc[i] = decision["dir"]
    stop_loss_out.iloc[i] = decision["sl"]
    stop_distance_out.iloc[i] = decision["sizing_dist"]
    take_profit_out.iloc[i] = decision["tp"]


def _advance_position(
    pending: dict | None, position: dict | None, i: int, ctx: _SignalContext
) -> tuple[dict | None, dict | None]:
    """Fill a pending entry due at bar ``i``, then drop a position closed on ``i``."""
    if pending is not None and i == pending["fill_bar"]:
        position = _fill_pending(pending, i, ctx)
        pending = None
    if position is not None and i >= position["fill_idx"] and _position_closed(position, i, ctx):
        position = None
    return pending, position


def generate_signals(df: pd.DataFrame, params: dict | None = None):
    ctx = _resolve_context(df, params)

    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    direction = pd.Series(index=df.index, dtype="object")
    stop_loss_out = pd.Series(np.nan, index=df.index, dtype=float)
    stop_distance_out = pd.Series(np.nan, index=df.index, dtype=float)
    take_profit_out = pd.Series(np.nan, index=df.index, dtype=float)

    pending: dict | None = None
    position: dict | None = None

    first_entry = first_entry_bar(df)
    for i in range(ctx.warmup, ctx.n):
        pending, position = _advance_position(pending, position, i, ctx)

        # The EA decides on the first tick of bar i+1: it needs a fill bar.
        if i < first_entry or i >= ctx.n - 1 or position is not None:
            continue

        decision = _evaluate_entry(ctx, i)
        if decision is None:
            continue
        _record_entry(i, decision, entries, direction, stop_loss_out,
                      stop_distance_out, take_profit_out)
        pending = {
            "dir": decision["dir"],
            "sizing_dist": decision["sizing_dist"],
            "tp": decision["tp"],
            "fill_bar": i + 1,
        }

    indicators_dict = {
        "channel_hi": ctx.channel_hi,
        "channel_lo": ctx.channel_lo,
        "atr": ctx.atr,
        "direction": direction,
        "stop_loss": stop_loss_out,
        "stop_distance": stop_distance_out,
        "take_profit": take_profit_out,
    }
    if ctx.ema is not None:
        indicators_dict["ema"] = ctx.ema

    drawings = signal_markers(
        df,
        [
            (entries & (direction == "LONG"), "belowBar", "arrowUp", "#22c55e", "Long", 30),
            (entries & (direction == "SHORT"), "aboveBar", "arrowDown", "#f97316", "Short", 30),
        ],
    )

    return entries, exits, indicators_dict, drawings
