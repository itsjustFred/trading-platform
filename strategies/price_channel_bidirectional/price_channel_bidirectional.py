"""Price Channel Mean Reversion (bidirectional) — native port of the MT5 EA.

Source: ``mt5/Price_Channel_Strategy_Bidirectional.mq5``. The EA works on
every tick of the chart timeframe; this port is the bar-level equivalent the
platform engines execute:

- **Price channel.** ``upper``/``lower`` are the highest high / lowest low of
  the last ``channel_period`` *completed* bars — the EA's window excludes the
  forming bar (``ArrayMaximum(..., 1, ...)``), so during bar ``b`` it spans
  ``[b-N, ..., b-1]``. An entry signal on bar ``s`` rests a limit at bar
  ``s``'s window (``[s-N+1, ..., s]``) so it fills during bar ``s+1`` against
  exactly the window the EA evaluates there; a level exit on bar ``e`` uses
  the shifted window (``[e-N, ..., e-1]``) the EA evaluates during bar ``e``
  itself (``docs/cross-engine-backtest-contract.md`` §1 "Market entry" and
  the pending-entry contract).
- **Entries are resting limits, not market orders.** The EA fires a market
  order at the first tick where the bid crosses the bound; a limit order
  resting at ``bound +/- the bar's spread`` triggers on the engine's own side
  rule (a long buys on the ask: ``ask_low <= level``, a short sells on the
  bid) and fills at the level (``contract`` §1 "Pending entry orders"). The
  order is re-signalled every bar the EA would still be flat and re-evaluates,
  and expires after one bar (``entry_expiry_bars = 1``), which is exactly the
  EA's "the channel is re-read on the next bar" behaviour.
- **Exits are level exits** at the opposite bound (minus/plus the spread),
  raised on the bar whose traded range reaches that level, so they fill
  intrabar on the signal bar at the level — the EA closes at the first
  crossing tick (contract §2, ``exit_order_type="level"``).
- **Sizing.** The EA risks ``risk_percent`` of the live balance with the D1
  ATR (``iATR(_Symbol, PERIOD_D1, ...)`` read at the *forming* day, buffer
  shift 0) as the distance. The port reproduces the forming-day ATR from the
  frame's own bars on UTC day boundaries and publishes it as the ``atr*``
  sizing signal (``docs/sizing-semantics.md`` "ATR sizing distance"); the
  risk *amount* is the static ``fixed_risk_amount`` parameter because the
  parity protocol has no balance-proportional sizing (README deviation).
- **Filters.** EMA/SMA are read on the last *completed* bar (the EA reads the
  forming bar, buffer shift 0 — a one-bar indicator-shift deviation, README).
  Prices compare against the EA's sides: the ask for a long entry, the bid
  for a short one.

The state machine replays the EA's position bookkeeping over the same bars
the engine will fill (a pending limit fills on bar ``s+1`` iff the bar's
ask-low / bid-high reaches the level — the engine's own trigger side), so
"one position at a time" and the flat-only entry rule hold exactly as in the
EA.
"""

import numpy as np
import pandas as pd

from shared.indicators import presets
from shared.strategy_markers import entry_exit_markers

STRATEGY_META = {
    "name": "Price Channel Bidirectional",
    "version": "1.0.0",
    "engine": "native",
    "source_url": (
        "strategies/price_channel_bidirectional/mt5/"
        "Price_Channel_Strategy_Bidirectional.mq5"
    ),
    "notes": (
        "Bar-level port of Price_Channel_Strategy_Bidirectional.mq5 (price-channel "
        "mean reversion, long/short, EMA trend filter, SMA9 confluence, D1-ATR "
        "risk sizing). Entries rest as one-bar limit orders at the channel bound "
        "(+/- the bar spread) and exits are level exits at the opposite bound. "
        "Sizing is the fixed-risk MT5-parity protocol: fixed_risk_amount = 1000 "
        "is the EA's 1% of the 100000 tester deposit; the EA's live "
        "balance-proportional risk is not expressible in the protocol (README)."
    ),
    "parameters": {
        # --- EA inputs (same names/defaults as the .mq5) -------------------
        "channel_period": 20,
        "trade_direction": "both",
        "ema_period": 200,
        "require_ema_filter": True,
        "sma_period": 9,
        "require_sma_filter": True,
        "lot_size": 0.1,
        "magic_number": 13579,
        "use_money_management": True,
        "risk_percent": 1.0,
        "atr_period": 14,
        "atr_multiplier": 1.0,
        "slippage_points": 50,
        "debug_mode": False,
        # --- Platform-side sizing bridge (not an EA input) ------------------
        # The parity protocol sizes from a fixed amount, not a percentage of
        # the balance: 1% of the 100000 tester deposit the parity/ golden jobs
        # use. See README "Deviations".
        "fixed_risk_amount": 1000.0,
    },
    "tags": {
        "type": ["mean-reversion", "channel"],
        "source": "mql5-conversion",
        "asset_class": ["forex", "indices"],
        "complexity": "medium",
    },
}


def _normalize_trade_direction(value) -> str:
    # ``ENUM_TRADE_DIRECTION`` in the EA: LONG_ONLY = 0, SHORT_ONLY = 1,
    # BOTH = 2.
    normalized = str(value).strip().lower()
    if normalized in {"2", "both", "all"}:
        return "both"
    if normalized in {"0", "long", "long_only", "buy"}:
        return "long_only"
    if normalized in {"1", "short", "short_only", "sell"}:
        return "short_only"
    raise ValueError(
        "trade_direction must be 'both', 'long_only' or 'short_only'; "
        f"got {value!r}"
    )


def _timestamps_utc(df: pd.DataFrame) -> pd.Series:
    """UTC timestamps of every bar (column first, index as fallback)."""
    if "timestamp" in df.columns:
        ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        return pd.Series(ts.to_numpy(), index=df.index)
    ts = pd.to_datetime(df.index, utc=True, errors="coerce")
    return pd.Series(ts, index=df.index)


def _spread_series(
    df: pd.DataFrame, close: pd.Series, spread_price_col: str = ""
) -> pd.Series:
    """Per-bar spread in price units, mirroring the engine's own resolution.

    The EA's custom symbol quotes ask = bid + the bar's spread, so its market
    orders pay the spread and its bid-side crossings happen a spread below the
    ask side; the port carries that spread into the resting levels so the
    engine's ask-side trigger lines up with the EA's crossing. Resolution
    order mirrors ``runner.engines._shared.resolve_bar_spread`` and the
    engine's ``_ask_bar`` fallback: explicit ``ask_*`` columns quote their own
    spread, a configured ``spread_price_col`` is the one-sided-frame spread,
    and a frame with neither prices zero.
    """
    if "ask_close" in df.columns:
        ask_close = pd.to_numeric(df["ask_close"], errors="coerce").astype(float)
        return (ask_close - close).fillna(0.0)
    col = str(spread_price_col or "").strip().lower()
    if col and col in df.columns:
        return pd.to_numeric(df[col], errors="coerce").astype(float).fillna(0.0)
    return pd.Series(0.0, index=df.index)


def _partial_day_atr(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    day: pd.Series,
    period: int,
) -> pd.Series:
    """MT5 ``iATR(_Symbol, PERIOD_D1, period)`` read at the forming D1 bar.

    MT5's built-in ATR is the simple moving average of the true range over the
    last ``period`` D1 bars, and the EA reads it at buffer shift 0 — the
    *forming* day. On the CI custom symbol D1 bars are built on the UTC clock
    from the same M1 bars the run timeframe aggregates, so the forming day's
    true range is the running day high/low of the frame through each bar, and
    the window is the last ``period`` *existing* days (a calendar day without
    bars has no D1 bar and takes no window slot).

    Returns the ATR value at every bar: for bars inside day ``d`` it is
    ``mean(TR[d-period+1 .. d-1], TR_partial(d))``. ``NaN`` while fewer than
    ``period`` days of history exist.
    """
    period = max(1, int(period))

    # Running (partial) day range through each bar, and the true range of the
    # forming day against the previous existing day's close. ``max`` skips the
    # NaN gap terms of the frame's very first day (no previous D1 close), which
    # is exactly MT5's first-bar TR = high - low.
    day_high = high.groupby(day).cummax()
    day_low = low.groupby(day).cummin()
    day_close = close.groupby(day).last()
    prev_close = day_close.shift(1)
    prev_close_bar = day.map(prev_close)
    with np.errstate(invalid="ignore"):
        candidates = [
            day_high - day_low,
            (day_high - prev_close_bar).abs(),
            (day_low - prev_close_bar).abs(),
        ]
        tr_partial = pd.concat(candidates, axis=1).max(axis=1)

    if period == 1:
        return tr_partial

    # Completed days' final true range; the window is the last period-1 days
    # BEFORE the current one, plus the current day's partial TR. The shift on
    # the day-indexed series is load-bearing: without it a bar inside day d
    # would read day d's *final* TR (bars after d's current bar) — look-ahead.
    day_tr_final = tr_partial.groupby(day).last()
    window_sum = day_tr_final.rolling(period - 1).sum().shift(1)
    completed_sum = day.map(window_sum)
    atr = (completed_sum + tr_partial) / float(period)
    return atr


def generate_signals(df: pd.DataFrame, params: dict):
    # --- parameters --------------------------------------------------------
    channel_period = int(params.get("channel_period", 20))
    trade_direction = _normalize_trade_direction(
        params.get("trade_direction", "both")
    )
    ema_period = int(params.get("ema_period", 200))
    require_ema_filter = bool(params.get("require_ema_filter", True))
    sma_period = int(params.get("sma_period", 9))
    require_sma_filter = bool(params.get("require_sma_filter", True))
    atr_period = int(params.get("atr_period", 14))
    atr_multiplier = float(params.get("atr_multiplier", 1.0))
    # One-sided frames price the ask off this column
    # (``runner.engines._shared.resolve_bar_spread``).
    spread_price_col = str(params.get("spread_price_col") or "")

    allow_long = trade_direction in ("both", "long_only")
    allow_short = trade_direction in ("both", "short_only")

    high = pd.to_numeric(df["high"], errors="coerce").astype(float)
    low = pd.to_numeric(df["low"], errors="coerce").astype(float)
    close = pd.to_numeric(df["close"], errors="coerce").astype(float)
    ask_close = (
        pd.to_numeric(df["ask_close"], errors="coerce").astype(float)
        if "ask_close" in df.columns
        else close
    )
    # A partial two-sided frame (ask_open/ask_close present, ask_low missing)
    # must price the missing ask side off the row's own quoted spread, not
    # off the bid — the same derivation the engine's ``_ask_bar`` makes, so
    # the state machine's fill prediction stays on the engine's side.
    ask_low = (
        pd.to_numeric(df["ask_low"], errors="coerce").astype(float)
        if "ask_low" in df.columns
        else low + _spread_series(df, close, spread_price_col)
    )

    ts = _timestamps_utc(df)
    # Missing timestamps cannot form D1 bars: fail loudly rather than
    # silently sizing on a broken day grouping.
    if ts.isna().any():
        raise ValueError("price_channel_bidirectional requires UTC timestamps on every bar")
    # UTC day key (the custom symbol's D1 bars are built on the UTC clock).
    day = ts.dt.normalize()

    spread = _spread_series(df, close, spread_price_col)

    # --- indicators ---------------------------------------------------------
    # Channel over the last `channel_period` completed bars. The entry signal
    # on bar s rests against the window that INCLUDES bar s (the window the EA
    # evaluates during bar s+1); the level exit on bar e uses the window that
    # EXCLUDES bar e (what the EA evaluates during bar e itself).
    channel_upper_entry = high.rolling(channel_period, min_periods=channel_period).max()
    channel_lower_entry = low.rolling(channel_period, min_periods=channel_period).min()
    channel_upper_exit = channel_upper_entry.shift(1)
    channel_lower_exit = channel_lower_entry.shift(1)

    # MT5 iMA(MODE_EMA, PRICE_CLOSE) on the bid series: SMA-seeded recursion.
    ema = presets.ema(close, ema_period, seed="sma")
    sma = close.rolling(sma_period, min_periods=sma_period).mean()
    sma_prev = sma.shift(1)

    atr_d1 = _partial_day_atr(high, low, close, day, atr_period)
    atr_distance = atr_d1 * atr_multiplier

    # --- signal state machine ------------------------------------------------
    n = len(df)
    hi = high.to_numpy(dtype=float)
    cl = close.to_numpy(dtype=float)
    ask_cl = ask_close.to_numpy(dtype=float)
    ask_lo = ask_low.to_numpy(dtype=float)
    spread_arr = spread.to_numpy(dtype=float)
    up_e = channel_upper_entry.to_numpy(dtype=float)
    lo_e = channel_lower_entry.to_numpy(dtype=float)
    up_x = channel_upper_exit.to_numpy(dtype=float)
    lo_x = channel_lower_exit.to_numpy(dtype=float)
    ema_arr = ema.to_numpy(dtype=float)
    sma_arr = sma.to_numpy(dtype=float)
    sma_prev_arr = sma_prev.to_numpy(dtype=float)
    atr_arr = atr_distance.to_numpy(dtype=float)

    entries = np.zeros(n, dtype=bool)
    exits = np.zeros(n, dtype=bool)
    direction = np.full(n, None, dtype=object)
    entry_order_type = np.full(n, None, dtype=object)
    entry_price = np.full(n, np.nan)
    entry_expiry_bars = np.full(n, np.nan)
    exit_order_type = np.full(n, None, dtype=object)
    exit_price = np.full(n, np.nan)
    exit_reason = np.full(n, None, dtype=object)
    entry_fill_marks = np.zeros(n, dtype=bool)

    state = 0  # 0 flat, 1 long, 2 short
    pending_dir = 0
    pending_level = np.nan

    for i in range(n):
        # 1. Resolve the limit order signalled on bar i-1: it may fill during
        #    bar i and never on its signal bar (engine: i > created_index).
        if pending_dir != 0:
            if pending_dir == 1:
                # A long buys on the ask side of a two-sided frame (#472).
                filled = ask_lo[i] <= pending_level
            else:
                # A short sells on the bid side.
                filled = hi[i] >= pending_level
            if filled:
                state = pending_dir
                entry_fill_marks[i] = True
            pending_dir = 0
            pending_level = np.nan

        # 2. Exit while in a position: level exit at the opposite bound,
        #    raised on the bar whose traded range reaches that level.
        if state != 0:
            if state == 1:
                level = up_x[i] - spread_arr[i]
                ok = (
                    np.isfinite(level)
                    and i > 0
                    and np.isfinite(up_x[i])
                    and cl[i - 1] <= up_x[i]
                    and hi[i] >= level
                )
                if ok:
                    exits[i] = True
                    exit_order_type[i] = "level"
                    exit_price[i] = float(level)
                    exit_reason[i] = "upper_channel"
                    state = 0
            else:
                level = lo_x[i] + spread_arr[i]
                ok = (
                    np.isfinite(level)
                    and i > 0
                    and np.isfinite(lo_x[i])
                    and cl[i - 1] >= lo_x[i]
                    and ask_lo[i] <= level
                )
                if ok:
                    exits[i] = True
                    exit_order_type[i] = "level"
                    exit_price[i] = float(level)
                    exit_reason[i] = "lower_channel"
                    state = 0

        # 3. Entry while flat: rest a one-bar limit at the bound the EA's
        #    bid/ask crossing would have hit during bar i+1. Long is checked
        #    first, mirroring the EA's OnTick block order.
        if state == 0:
            ema_ok_long = (
                not require_ema_filter
                or (np.isfinite(ema_arr[i]) and ask_cl[i] > ema_arr[i])
            )
            ema_ok_short = (
                not require_ema_filter
                or (np.isfinite(ema_arr[i]) and cl[i] < ema_arr[i])
            )
            sma_ok_long = (
                not require_sma_filter
                or (
                    np.isfinite(sma_arr[i])
                    and np.isfinite(sma_prev_arr[i])
                    and sma_arr[i] > sma_prev_arr[i]
                )
            )
            sma_ok_short = (
                not require_sma_filter
                or (
                    np.isfinite(sma_arr[i])
                    and np.isfinite(sma_prev_arr[i])
                    and sma_arr[i] < sma_prev_arr[i]
                )
            )
            atr_ok = np.isfinite(atr_arr[i]) and atr_arr[i] > 0
            long_ok = (
                allow_long
                and atr_ok
                and np.isfinite(lo_e[i])
                and cl[i] >= lo_e[i]
                and ema_ok_long
                and sma_ok_long
            )
            short_ok = (
                allow_short
                and atr_ok
                and np.isfinite(up_e[i])
                and cl[i] <= up_e[i]
                and ema_ok_short
                and sma_ok_short
            )
            if long_ok:
                level = float(lo_e[i] + spread_arr[i])
                entries[i] = True
                direction[i] = "LONG"
                entry_order_type[i] = "limit"
                entry_price[i] = level
                entry_expiry_bars[i] = 1
                pending_dir = 1
                pending_level = level
            elif short_ok:
                level = float(up_e[i] - spread_arr[i])
                entries[i] = True
                direction[i] = "SHORT"
                entry_order_type[i] = "limit"
                entry_price[i] = level
                entry_expiry_bars[i] = 1
                pending_dir = 2
                pending_level = level

    entries_s = pd.Series(entries, index=df.index, dtype=bool)
    exits_s = pd.Series(exits, index=df.index, dtype=bool)

    indicators_dict = {
        # First ``atr*`` column is the engine's ATR sizing distance
        # (``docs/sizing-semantics.md`` "ATR sizing distance"): the EA's D1
        # ATR times the multiplier, sizing-only, never a protective stop.
        "atr_sizing_distance": atr_distance,
        "channel_upper": channel_upper_entry,
        "channel_lower": channel_lower_entry,
        # The window the EA evaluates during THIS bar (its trace stamps
        # exactly these values at the first tick of the bar).
        "exit_channel_upper": channel_upper_exit,
        "exit_channel_lower": channel_lower_exit,
        "ema": ema,
        "sma": sma,
        "atr_d1": atr_d1,
        "spread": spread,
        "direction": pd.Series(direction, index=df.index, dtype=object),
        "entry_order_type": pd.Series(entry_order_type, index=df.index, dtype=object),
        "entry_price": pd.Series(entry_price, index=df.index, dtype=float),
        "entry_expiry_bars": pd.Series(entry_expiry_bars, index=df.index, dtype=float),
        "exit_order_type": pd.Series(exit_order_type, index=df.index, dtype=object),
        "exit_price": pd.Series(exit_price, index=df.index, dtype=float),
        "exit_reason": pd.Series(exit_reason, index=df.index, dtype=object),
    }

    # Mark the predicted FILL bars (the engine's trigger side), not the
    # order-placement bars: entries is True on the signal bar, the fill is on
    # the next bar when the level is reached.
    drawings = entry_exit_markers(
        df, pd.Series(entry_fill_marks, index=df.index), exits_s
    )

    return entries_s, exits_s, indicators_dict, drawings

