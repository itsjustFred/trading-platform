"""
Price Channel Bidirectional Strategy (MT5 EA port).

Vectorized approximation of ``mt5/Price_Channel_Strategy_Bidirectional.mq5``
(price-channel mean reversion, long/short, EMA200 trend filter, SMA9
confluence, ATR-based 1% risk sizing).

EA semantics (OnTick, every tick of the chart timeframe)::

- Channel = highest high / lowest low over ``InpChannelPeriod`` bars,
  EXCLUDING the currently forming bar (``CopyHigh/Low`` shift 0, count
  ``period+1``, ``ArrayMaximum/Minimum(..., 1, period)``).
- ``prevClose`` = close of the previous completed bar.
- Long entry (flat, both directions allowed): ``prevClose >= lower`` and
  ``bid < lower`` -> market BUY at ask, then ``IsLongEntryAllowed()``.
- Short entry (flat): ``prevClose <= upper`` and ``ask > upper`` -> market
  SELL at bid, then ``IsShortEntryAllowed()``.
- Long exit (in long): ``prevClose <= upper`` and ``ask > upper`` -> close.
- Short exit (in short): ``prevClose >= lower`` and ``bid < lower`` -> close.
- No SL/TP; exits are channel-cross market closes only.
- ``prevClose`` always sits inside the channel (the channel contains the
  bar it closes), so the breakout guards reduce to pure channel touches.

Native mapping (documented approximations — see README "Bekannte
Abweichungen"):

- The per-tick trigger becomes a resting LIMIT order: a buy limit at
  ``lower + spread`` fills when the ask side trades down to the lower
  bound (``entry_order_type="limit"``, ``entry_expiry_bars=1`` — the EA
  re-arms every tick, the platform re-signals every bar).
- The channel-cross exit becomes a same-bar ``exit_order_type="level"``
  exit at ``upper - spread`` (long) / ``lower + spread`` (short), emitted
  only on the first bar whose range reaches the level — the engine falls
  back to a market close on unreachable level exits, so emitting on every
  bar would flatten the position early.
- ``direction`` is single-valued per bar, so only ONE side can rest at a
  time. The pick predicts the first touch: next-bar reachability wins,
  ties break by distance to the next bar's open, and the last bar (live:
  every bar) falls back to distance from the signal close.
- Filters are evaluated at the signal bar with forming-bar proxies: the
  trigger price stands in for the tick price inside the EMA recursion and
  the SMA numerator, matching the EA's ``SYMBOL_ASK``/``SYMBOL_BID`` reads.
- Sizing: the EA risks ``InpRiskPercent``% of *balance* over
  ``ATR(D1) * InpATRMultiplier``. The native fixed-risk branch is fed via
  ``stop_distance`` (sizing-only — a ``sizing_sl_price`` column keeps it
  from arming a real stop) and ``fixed_risk_amount``. The parity deposit
  is 100 000, so the default ``fixed_risk_amount`` is 1000 = 1%. MT5's
  ``ACCOUNT_BALANCE`` compounds; the platform amount is constant — drift
  is a documented deviation.
"""

import numpy as np
import pandas as pd

from shared.indicators.core import ema, sma
from shared.indicators.presets import atr_mt5_iatr
from shared.strategy_markers import entry_exit_markers

STRATEGY_META = {
    "name": "price_channel_bidirectional",
    "version": "1.0.0",
    "engine": "native",
    "parameters": {
        "channel_period": 20,
        "trade_direction": "both",
        "ema_period": 200,
        "require_ema_filter": True,
        "sma_period": 9,
        "require_sma_filter": True,
        "use_money_management": True,
        "risk_percent": 1.0,
        "atr_period": 14,
        "atr_multiplier": 1.0,
        "lot_size": 0.1,
        "magic_number": 13579,
        # 1% of the 100 000 parity-test deposit (InpRiskPercent=1.0). For a
        # different initial_capital override with capital * risk% / 100.
        "fixed_risk_amount": 1000.0,
    },
    "tags": {
        "type": ["mean-reversion", "channel", "bidirectional"],
        "source": "mql5-conversion",
        "complexity": "medium",
    },
}

_EA_DIRECTION = {
    "0": "long_only",
    "1": "short_only",
    "2": "both",
    "long_only": "long_only",
    "long": "long_only",
    "buy": "long_only",
    "trade_direction_long_only": "long_only",
    "trade_long_only": "long_only",
    "short_only": "short_only",
    "short": "short_only",
    "sell": "short_only",
    "trade_direction_short_only": "short_only",
    "trade_short_only": "short_only",
    "both": "both",
    "all": "both",
    "trade_direction_both": "both",
    "trade_both": "both",
}


def _as_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _trade_direction(value) -> str:
    normalized = str(value).strip().lower()
    resolved = _EA_DIRECTION.get(normalized)
    if resolved is None:
        raise ValueError(
            f"trade_direction must be 'both', 'long_only' or 'short_only' "
            f"(or the MT5 ENUM_TRADE_DIRECTION spelling), got {value!r}"
        )
    return resolved


def _ohlc_col(df: pd.DataFrame, name: str) -> pd.Series | None:
    lowered = {str(col).lower(): col for col in df.columns}
    key = lowered.get(name)
    if key is None:
        return None
    return pd.to_numeric(df[key], errors="coerce").astype(float)


def _row_spreads(df: pd.DataFrame) -> pd.Series:
    """Per-bar median positive ask-minus-bid difference (``bar_spread_units``)."""
    diffs = []
    for field in ("open", "high", "low", "close"):
        ask = _ohlc_col(df, f"ask_{field}")
        bid = _ohlc_col(df, field)
        if ask is None or bid is None:
            continue
        diff = ask - bid
        diffs.append(diff.where(diff > 0))
    if not diffs:
        return pd.Series(0.0, index=df.index)
    spread = pd.concat(diffs, axis=1).median(axis=1)
    return spread.fillna(0.0).astype(float)


def _frame_has_ask(df: pd.DataFrame) -> bool:
    for field in ("open", "high", "low", "close"):
        ask = _ohlc_col(df, f"ask_{field}")
        if ask is not None and bool(ask.notna().any()):
            return True
    return False


def _daily_atr(
    close: pd.Series,
    high: pd.Series,
    low: pd.Series,
    days: pd.Series,
    period: int,
) -> pd.Series:
    """MT5 ``iATR(PERIOD_D1)`` mapped back to every intraday bar.

    D1 bars are UTC calendar days of the bar timestamps; flat filler rows
    still form bars here (the parity store carries no volume column
    guarantee). The ATR is shifted one completed day — the EA reads the
    *forming* D1 bar (shift 0), which would leak the day's end-of-day TR
    into earlier ticks, so the last completed D1 ATR is used instead.
    """
    d1 = pd.DataFrame(
        {
            "high": high.to_numpy(dtype=float),
            "low": low.to_numpy(dtype=float),
            "close": close.to_numpy(dtype=float),
        },
        index=pd.DatetimeIndex(days.to_numpy()),
    )
    daily = (
        d1.groupby(level=0)
        .agg({"high": "max", "low": "min", "close": "last"})
        .dropna()
    )
    prev_close = daily["close"].shift(1)
    true_range = pd.concat(
        [
            daily["high"] - daily["low"],
            (daily["high"] - prev_close).abs(),
            (daily["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = atr_mt5_iatr(true_range, period).shift(1)
    return pd.Series(days.map(atr), index=close.index, dtype=float)


def generate_signals(df: pd.DataFrame, params: dict):
    channel_period = int(params.get("channel_period", params.get("InpChannelPeriod", 20)))
    channel_period = max(1, channel_period)
    trade_direction = _trade_direction(
        params.get("trade_direction", params.get("InpTradeDirection", "both"))
    )
    ema_period = int(params.get("ema_period", params.get("InpEMAPeriod", 200)))
    require_ema = _as_bool(
        params.get("require_ema_filter", params.get("InpRequireEMAFilter", True)), True
    )
    sma_period = int(params.get("sma_period", params.get("InpSMAPeriod", 9)))
    require_sma = _as_bool(
        params.get("require_sma_filter", params.get("InpRequireSMAFilter", True)), True
    )
    use_mm = _as_bool(
        params.get("use_money_management", params.get("InpUseMoneyManagement", True)), True
    )
    atr_period = int(params.get("atr_period", params.get("InpATRPeriod", 14)))
    atr_multiplier = float(
        params.get("atr_multiplier", params.get("InpATRMultiplier", 1.0))
    )

    n = len(df)
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)

    direction = pd.Series(index=df.index, dtype="object")
    entry_price = pd.Series(np.nan, index=df.index)
    entry_order_type = pd.Series(index=df.index, dtype="object")
    entry_expiry_bars = pd.Series(np.nan, index=df.index)
    exit_order_type = pd.Series(index=df.index, dtype="object")
    exit_price = pd.Series(np.nan, index=df.index)
    exit_reason = pd.Series(index=df.index, dtype="object")
    stop_distance = pd.Series(np.nan, index=df.index)
    sizing_sl_price = pd.Series(np.nan, index=df.index)

    info = {
        "upper_channel": pd.Series(np.nan, index=df.index),
        "lower_channel": pd.Series(np.nan, index=df.index),
        "ema": pd.Series(np.nan, index=df.index),
        "sma": pd.Series(np.nan, index=df.index),
        "atr_d1": pd.Series(np.nan, index=df.index),
        "spread": pd.Series(np.nan, index=df.index),
        "exit_level": pd.Series(np.nan, index=df.index),
    }

    high = _ohlc_col(df, "high")
    low = _ohlc_col(df, "low")
    close = _ohlc_col(df, "close")
    open_ = _ohlc_col(df, "open")
    if high is None or low is None or close is None:
        indicators_dict = {k: v for k, v in info.items()}
        indicators_dict.update(
            {
                "direction": direction,
                "entry_price": entry_price,
                "entry_order_type": entry_order_type,
                "entry_expiry_bars": entry_expiry_bars,
                "exit_order_type": exit_order_type,
                "exit_price": exit_price,
                "exit_reason": exit_reason,
                "stop_distance": stop_distance,
                "sizing_sl_price": sizing_sl_price,
            }
        )
        return entries, exits, indicators_dict, []

    if open_ is None:
        open_ = close.copy()

    # --- Channel (excludes the forming bar == rolling window ending at i) --
    upper = high.rolling(channel_period, min_periods=channel_period).max()
    lower = low.rolling(channel_period, min_periods=channel_period).min()

    # --- Trend filters on chart-TF closes (MT5 iMA, SMA-seeded) -------------
    ema_v = (
        ema(close, ema_period, seed="sma")
        if ema_period > 0
        else pd.Series(np.nan, index=df.index)
    )
    sma_v = (
        sma(close, sma_period)
        if sma_period > 0
        else pd.Series(np.nan, index=df.index)
    )

    # --- D1 ATR (completed-day, ffill semantics via per-day map) ------------
    if "timestamp" in df.columns:
        ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    else:
        ts = pd.to_datetime(pd.DatetimeIndex(df.index), utc=True, errors="coerce")
        ts = pd.Series(ts, index=df.index)
    day = ts.dt.normalize()
    atr_d1 = _daily_atr(close, high, low, day, atr_period)

    # --- Quote sides ---------------------------------------------------------
    has_ask = _frame_has_ask(df)
    spread = _row_spreads(df) if has_ask else pd.Series(0.0, index=df.index)
    if has_ask:
        ask_low_raw = _ohlc_col(df, "ask_low")
        ask_low_eff = (
            ask_low_raw.fillna(low + spread)
            if ask_low_raw is not None
            else low + spread
        )
    else:
        ask_low_eff = low.copy()

    high_v = high.to_numpy(dtype=float)
    open_v = open_.to_numpy(dtype=float)
    close_v = close.to_numpy(dtype=float)
    upper_v = upper.to_numpy(dtype=float)
    lower_v = lower.to_numpy(dtype=float)
    ema_v_v = ema_v.to_numpy(dtype=float)
    sma_v_v = sma_v.to_numpy(dtype=float)
    atr_v = atr_d1.to_numpy(dtype=float)
    spread_v = spread.to_numpy(dtype=float)
    ask_low_v = ask_low_eff.to_numpy(dtype=float)

    ema_alpha = 2.0 / (ema_period + 1.0) if ema_period > 0 else 0.0

    in_dir: str | None = None
    pending_dir: str | None = None
    pending_level = np.nan
    fill_marks = pd.Series(False, index=df.index)

    for i in range(n):
        # (1) A pending entry emitted on bar i-1 gets its single fill bar i.
        if pending_dir is not None:
            if pending_dir == "LONG":
                filled = bool(np.isfinite(ask_low_v[i]) and ask_low_v[i] <= pending_level)
            else:
                filled = bool(np.isfinite(high_v[i]) and high_v[i] >= pending_level)
            if filled:
                in_dir = pending_dir
                fill_marks.iloc[i] = True
            pending_dir = None

        # (2) Channel-cross exit acting on THIS bar (level exit, same bar).
        if in_dir == "LONG" and i >= 1:
            lvl = upper_v[i - 1] - spread_v[i]
            if np.isfinite(lvl) and np.isfinite(high_v[i]) and high_v[i] >= lvl:
                exits.iloc[i] = True
                exit_order_type.iloc[i] = "level"
                exit_price.iloc[i] = lvl
                exit_reason.iloc[i] = "channel_upper"
                info["exit_level"].iloc[i] = lvl
                in_dir = None
        elif in_dir == "SHORT" and i >= 1:
            lvl = lower_v[i - 1] + spread_v[i]
            if np.isfinite(lvl) and np.isfinite(ask_low_v[i]) and ask_low_v[i] <= lvl:
                exits.iloc[i] = True
                exit_order_type.iloc[i] = "level"
                exit_price.iloc[i] = lvl
                exit_reason.iloc[i] = "channel_lower"
                info["exit_level"].iloc[i] = lvl
                in_dir = None

        # (3) Entry decision -> resting limit order for bar i+1.
        if in_dir is not None:
            continue
        if not (np.isfinite(upper_v[i]) and np.isfinite(lower_v[i])):
            continue

        spread_i = spread_v[i]
        long_lvl = lower_v[i] + spread_i
        short_lvl = upper_v[i] - spread_i

        # Direction pick: predicted first touch on bar i+1.
        j = i + 1
        reach_l = False
        reach_s = False
        if j < n:
            reach_l = bool(np.isfinite(ask_low_v[j]) and ask_low_v[j] <= long_lvl)
            reach_s = bool(np.isfinite(high_v[j]) and high_v[j] >= short_lvl)
        # A direction lock removes its side from the first-touch race, like
        # the EA's InpTradeDirection guards around each entry block.
        if trade_direction == "long_only":
            reach_s = False
        elif trade_direction == "short_only":
            reach_l = False
        if reach_l and not reach_s:
            picked = "LONG"
        elif reach_s and not reach_l:
            picked = "SHORT"
        elif reach_l and reach_s:
            # Both bounds inside the next bar's range: nearer to its open
            # is touched first (a gap-through open fills at the open).
            ref = open_v[j] if np.isfinite(open_v[j]) else close_v[i]
            d_l = ref - long_lvl
            d_s = short_lvl - ref
            picked = "LONG" if d_l <= d_s else "SHORT"
        else:
            # Nothing reachable next bar (or last bar / live): the order
            # will expire unfilled in backtest; pick by proximity to the
            # signal close so live picks the same side deterministically.
            ref = close_v[i]
            d_l = ref - long_lvl
            d_s = short_lvl - ref
            if trade_direction == "long_only":
                picked = "LONG"
            elif trade_direction == "short_only":
                picked = "SHORT"
            else:
                picked = "LONG" if d_l <= d_s else "SHORT"

        # Trigger-price proxies for the forming bar i+1 (EA reads the tick
        # price at the touch): bid side vs ask side of the channel bound.
        if picked == "LONG":
            trig_bid = lower_v[i]
            trig_ask = long_lvl
            level = long_lvl
        else:
            trig_bid = short_lvl
            trig_ask = upper_v[i]
            level = short_lvl

        # EMA: forming-bar recursion seeded from the completed bar i EMA,
        # current price = trigger proxy (MT5 EMA uses PRICE_CLOSE ~ last).
        if require_ema:
            ema_i = ema_v_v[i]
            if not np.isfinite(ema_i):
                continue
            ema_form = ema_alpha * trig_bid + (1.0 - ema_alpha) * ema_i
            ok = trig_ask > ema_form if picked == "LONG" else trig_bid < ema_form
            if not ok:
                continue

        # SMA confluence: forming-bar SMA = completed SMA minus the bar
        # that rolls off plus the current price proxy.
        if require_sma:
            sma_i = sma_v_v[i]
            if not np.isfinite(sma_i):
                continue
            oldest = close_v[i - sma_period + 1] if i - sma_period + 1 >= 0 else np.nan
            if not np.isfinite(oldest):
                continue
            sma_form = (sma_i * sma_period - oldest + trig_bid) / sma_period
            ok = sma_form > sma_i if picked == "LONG" else sma_form < sma_i
            if not ok:
                continue

        # Sizing distance: ATR(D1, completed) * multiplier; the EA falls
        # back to a fixed lot when ATR is unusable — the channel height is
        # the closest native distance proxy.
        atr_dist = atr_v[i] * atr_multiplier if use_mm else np.nan
        if not np.isfinite(atr_dist) or atr_dist <= 0:
            atr_dist = upper_v[i] - lower_v[i]
        if not np.isfinite(atr_dist) or atr_dist <= 0:
            continue

        entries.iloc[i] = True
        direction.iloc[i] = picked
        entry_price.iloc[i] = level
        entry_order_type.iloc[i] = "limit"
        entry_expiry_bars.iloc[i] = 1
        stop_distance.iloc[i] = atr_dist
        sizing_sl_price.iloc[i] = (
            level - atr_dist if picked == "LONG" else level + atr_dist
        )
        info["upper_channel"].iloc[i] = upper_v[i]
        info["lower_channel"].iloc[i] = lower_v[i]
        info["ema"].iloc[i] = ema_v_v[i]
        info["sma"].iloc[i] = sma_v_v[i]
        info["atr_d1"].iloc[i] = atr_v[i]
        info["spread"].iloc[i] = spread_i
        pending_dir = picked
        pending_level = level

    indicators_dict = {
        "upper_channel": info["upper_channel"],
        "lower_channel": info["lower_channel"],
        "ema": info["ema"],
        "sma": info["sma"],
        "atr_d1": info["atr_d1"],
        "spread": info["spread"],
        "exit_level": info["exit_level"],
        "direction": direction,
        "entry_price": entry_price,
        "entry_order_type": entry_order_type,
        "entry_expiry_bars": entry_expiry_bars,
        "exit_order_type": exit_order_type,
        "exit_price": exit_price,
        "exit_reason": exit_reason,
        "stop_distance": stop_distance,
        "sizing_sl_price": sizing_sl_price,
    }

    drawings = entry_exit_markers(
        df, fill_marks, exits, entry_text="PChMR", exit_text="PChMR exit", limit=200
    )
    return entries, exits, indicators_dict, drawings
