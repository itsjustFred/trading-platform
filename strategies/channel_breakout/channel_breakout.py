"""
Intraday Channel Breakout Strategy

Source-faithful port of "Intraday Channel Breakout nt8.txt"
(NQ 5 min US Equities RTH, Discord ID 1388096847498707044).

Source semantics (NT8, Calculate.OnBarClose):
- Channel Length=5 (MAX(high,5)/MIN(low,5)), EMA(200) trend filter (default ON),
  ATR(14) x 2.0 trailing stop (default).
- Bi-directional: EnableLong/EnableShort default True. Entries are STOP orders
  at the channel (long: upBound+TickSize, short: downBound-TickSize),
  approximated here as close-breakout vs PRIOR bar channel
  (close > upper[-1] / close < lower[-1]) with next-open execution.
- Gap filter (default ON, MinGap 0.5 pts): positive gap -> longs only,
  negative gap -> shorts only, gap < MinGap (incl. gap==0) -> NO trades.
- Channel exit (default ON): opposite-side stop (long exits at
  downBound-TickSize, short at upBound+TickSize).
- Session-close exit (IsExitOnSessionCloseStrategy, 30s): flat by the last
  bar of each NY session day (no overnight holds). Signal exits fill at the next
  bar's open, so the flatten is raised on the second-to-last bar of the session
  (feed schedule + bar spacing, no look-ahead) and fills at the last bar's open.
- EMA exit (default OFF) + fixed-$ stop (default OFF, $100) are opt-in params
  defaulting to source defaults.

Engine notes (native engine):
- SHORTS via the `direction` indicator (LONG/SHORT). Shorts are therefore
  restored (not long-only).
- Next-open execution: signals fire on bar close, fills on next open.
- Fixed-$ stop: NT8 Currency-mode needs account/contract value unavailable in
  generate_signals; stop_loss_amount is a DOLLAR risk amount (D6) converted
  to a price distance via point_value ($/point, default 20.0 = NQ: $100
  risk ~= 5 pts). Pass the instrument's point value for other symbols.
- Trailing-stop trigger is close-based per source (Close <= trail); channel /
  fixed stops are stop orders, checked against low/high.
"""

import logging

import numpy as np
import pandas as pd

from shared.bar_timing import modal_bar_minutes
from shared.strategy_markers import signal_markers
from shared.trading_start import first_entry_bar

logger = logging.getLogger(__name__)


STRATEGY_META = {
    "name": "Intraday Channel Breakout",
    "version": "1.2.1",
    "source_url": "https://discord.com/channels/1230977283888648315/1383712509831155782/1388096847498707044",
    "notes": (
        "- Source: Intraday Channel Breakout nt8.txt (Length=5, EMA200 filter ON, "
        "ATR14x2.0 trailing, gap filter ON MinGap 0.5, channel exit ON, EMA exit OFF, "
        "fixed-$ stop OFF $100, session-close exit ON, longs+shorts ON).\n"
        "- The engine supports SHORT entries via the `direction` indicator "
        "(LONG/SHORT); shorts restored, not long-only.\n"
        "- Stop-entry orders approximated as close vs prior-bar channel with "
        "next-open execution; no intrabar stop fills.\n"
        "- Fixed-$ stop is a DOLLAR risk amount (D6): price distance = "
        "stop_loss_amount / point_value (default point_value 20.0 = NQ, "
        "so $100 ~= 5 pts). Set point_value to the traded instrument's "
        "$/point.\n"
        "- 1.2.0: session-close is raised on the second-to-last bar of the NY session "
        "(fills at the last bar's open under next_open instead of holding overnight); "
        "market exits (trailing / EMA / session close) no longer carry exit_price=close; "
        "no entries from that bar on.\n"
        "- Gap/session-close use NY calendar dates (US Equities RTH); without a "
        "`timestamp` column the gap filter is bypassed (documented)."
    ),
    "tags": {
        "type": ["breakout"],
        "source": "zenomtrader-discord",
        "link": "https://discord.com/channels/1230977283888648315/1383712509831155782/1388096847498707044",
        "asset_class": ["equities", "futures"],
        "complexity": "medium",
    },
}


def _ny_dates(df: pd.DataFrame):
    """Return NY dates array or None when no timestamp column."""
    if "timestamp" not in df.columns:
        return None, None
    ts_utc = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    try:
        ts_ny = ts_utc.dt.tz_convert("America/New_York")
    except Exception:
        logger.warning("NY timezone conversion failed; gap filter bypassed")
        return None, None
    return ts_ny.dt.date.to_numpy(), ts_ny


def generate_signals(df: pd.DataFrame, params: dict | None = None):
    params = params or {}
    channel_length = int(params.get("channel_length", params.get("Length", 5)))
    ema_period = int(params.get("ema_period", params.get("EmaPeriod", 200)))
    use_ema_filter = params.get("use_ema_filter", params.get("UseEmaFilter", True))
    enable_long = params.get("enable_long", params.get("EnableLongTrades", True))
    enable_short = params.get("enable_short", params.get("EnableShortTrades", True))
    atr_period = int(params.get("atr_period", params.get("AtrPeriod", 14)))
    atr_multiplier = float(params.get("atr_multiplier", params.get("AtrMultiplier", 2.0)))
    use_fixed_stop = params.get(
        "use_fixed_stop_loss", params.get("UseFixedStopLoss", False)
    )
    stop_loss_amount = float(params.get("stop_loss_amount", params.get("StopLossAmount", 100.0)))
    # D6 (B-H2): stop_loss_amount is a DOLLAR risk amount, not a price
    # distance. 100 POINTS ~= $2000/contract at $20/pt instead of $100 risk
    # (~20x mis-sized). Convert via the instrument point value ($/point).
    point_value = float(params.get("point_value", params.get("PointValue", 20.0)))
    if point_value <= 0:
        raise ValueError(f"point_value must be positive ($/point), got {point_value!r}")
    fixed_stop_distance = stop_loss_amount / point_value
    use_channel_exit = params.get("use_channel_exit", params.get("UseChannelExit", True))
    use_ema_exit = params.get("use_ema_exit", params.get("UseEmaExit", False))
    use_gap_filter = params.get("use_gap_filter", params.get("UseGapFilter", True))
    min_gap_size = float(params.get("min_gap_size", params.get("MinimumGapSize", 0.5)))
    exit_on_session_close = params.get(
        "exit_on_session_close", params.get("ExitOnSessionClose", True)
    )

    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    open_ = df["open"].astype(float) if "open" in df.columns else close

    ema = close.ewm(span=ema_period, adjust=False).mean()
    upper_channel = high.rolling(channel_length).max()
    lower_channel = low.rolling(channel_length).min()

    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    tr.iloc[0] = high.iloc[0] - low.iloc[0]
    atr = tr.rolling(atr_period).mean()

    n = len(df)
    # Gap direction per bar: 1 = long only, -1 = short only, 0 = no trades.
    gap_direction = pd.Series(np.zeros(n, dtype=int), index=df.index)
    ny_dates, _ny_ts = _ny_dates(df)
    gap_filter_active = bool(use_gap_filter) and (ny_dates is not None)
    if gap_filter_active:
        dates = np.array(ny_dates)
        # first open / last close per date in encountered order
        order: list = []
        first_open: dict = {}
        last_close: dict = {}
        open_a = open_.to_numpy(dtype=float)
        close_a = close.to_numpy(dtype=float)
        for i in range(n):
            d = dates[i]
            if d not in first_open:
                first_open[d] = float(open_a[i])
                order.append(d)
            last_close[d] = float(close_a[i])
        prev_close = None
        gap_by_date: dict = {}
        for d in order:
            if prev_close is None:
                gap_by_date[d] = 0
            else:
                gap = first_open[d] - prev_close
                if abs(gap) >= min_gap_size and gap != 0:
                    gap_by_date[d] = 1 if gap > 0 else -1
                else:
                    gap_by_date[d] = 0
            prev_close = last_close[d]
        gap_direction = pd.Series(
            np.array([gap_by_date[d] for d in dates], dtype=int), index=df.index
        )

    # B-M2: session-close markers are derived whenever a session calendar is
    # available - INDEPENDENT of the gap filter (with use_gap_filter=False,
    # exit_on_session_close=True used to silently hold positions overnight).
    #
    # Signal exits fill at the NEXT bar's open (signal_exit_fill="next_open"), and
    # "last bar of the day" is not knowable on that bar without peeking at the next
    # bar's date. So the flatten is raised on the SECOND-TO-LAST bar of the session,
    # derived from the feed's session schedule (modal last-bar time of day) and bar
    # spacing only: the position is closed at the last bar's open instead of being
    # carried into the next session. Whole-day feed properties, no per-bar look-ahead.
    # The "has a second-to-last bar" question is a FEED property (intraday bar
    # spacing), not a per-day bar count: counting a day's bars would peek at
    # whether later bars exist. On a daily-or-longer feed (spacing >= 1440 min,
    # where the clock formula would mark EVERY bar) the flatten falls to the
    # ``session_day_start`` safeguard on the next session's first bar.
    # Safeguard: if a day ends early (holiday/half day) the signal bar never comes;
    # the position is then flattened on the first bar of the next session
    # (``session_day_start``) - one bar later, never skipped.
    session_exit_bar = pd.Series(False, index=df.index)
    session_day_start = pd.Series(False, index=df.index)
    session_dates = np.array(ny_dates) if ny_dates is not None else None
    session_ts = _ny_ts
    if session_dates is None and "timestamp" in df.columns and (
        bool(use_gap_filter) or bool(exit_on_session_close)
    ):
        # NY conversion failed -> fall back to UTC dates for session-close
        # only; gap stays bypassed (documented).
        try:
            session_ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
            session_dates = session_ts.dt.date.to_numpy()
        except Exception:
            logger.warning("Session-date fallback failed; session-close exit disabled")
            session_dates = None
    if session_dates is not None and session_ts is not None and len(session_dates) == n:
        day_start = np.ones(n, dtype=bool)
        day_start[1:] = session_dates[1:] != session_dates[:-1]
        spacing = modal_bar_minutes(pd.to_datetime(df["timestamp"], utc=True, errors="coerce"))
        minute_of_day = session_ts.dt.hour * 60 + session_ts.dt.minute
        last_minute_by_day = minute_of_day.groupby(session_dates).max()
        # Feed-level gate, not a per-day count of bars (that count depends on
        # whether LATER bars of the day exist - look-ahead). Only an intraday
        # feed has a second-to-last bar to raise the flatten on.
        intraday_feed = 0.0 < spacing < 1440.0
        if len(last_minute_by_day) and intraday_feed:
            session_end = float(last_minute_by_day.mode().min()) + spacing
            # first bar whose END reaches the START of the session's last bar
            session_exit_bar = pd.Series(
                minute_of_day + 2.0 * spacing >= session_end,
                index=df.index,
            )
        session_day_start = pd.Series(day_start, index=df.index)

    # Cells are read and written through arrays: one pandas access per cell and
    # bar was most of this function's time. The loop's logic is unchanged.
    upper_channel_a = upper_channel.to_numpy(dtype=float)
    lower_channel_a = lower_channel.to_numpy(dtype=float)
    ema_a = ema.to_numpy(dtype=float)
    atr_a = atr.to_numpy(dtype=float)
    close_a = close.to_numpy(dtype=float)
    low_a = low.to_numpy(dtype=float)
    high_a = high.to_numpy(dtype=float)
    gap_direction_a = gap_direction.to_numpy()
    session_exit_bar_a = session_exit_bar.to_numpy(dtype=bool)
    session_day_start_a = session_day_start.to_numpy(dtype=bool)
    entries_a = np.zeros(n, dtype=bool)
    exits_a = np.zeros(n, dtype=bool)
    direction_a = np.full(n, np.nan, dtype=object)
    sl_price_a = np.full(n, np.nan)
    trailing_stop_at_exit_a = np.full(n, np.nan)
    exit_price_a = np.full(n, np.nan)
    exit_reason_a = np.full(n, np.nan, dtype=object)

    in_trade = False
    active_direction: str | None = None
    trailing_stop_value: float | None = None
    active_sl = np.nan
    warmup = max(channel_length, ema_period, atr_period, 20)

    first_entry = first_entry_bar(df)
    for i in range(warmup, n):
        up_prev = upper_channel_a[i - 1]
        dn_prev = lower_channel_a[i - 1]
        ema_v = ema_a[i]
        atr_v = atr_a[i]
        c = float(close_a[i])
        lo = float(low_a[i])
        hi = float(high_a[i])
        if pd.isna(up_prev) or pd.isna(dn_prev) or pd.isna(ema_v):
            continue

        if in_trade:
            if active_direction == "LONG":
                # ATR trailing / fixed stop bookkeeping (source: trailing is
                # close-based; fixed SetStopLoss is a stop order -> low/high).
                if not use_fixed_stop and pd.notna(atr_v):
                    new_stop = c - float(atr_v) * atr_multiplier
                    if trailing_stop_value is None or new_stop > trailing_stop_value:
                        trailing_stop_value = new_stop
                    trailing_stop_at_exit_a[i] = trailing_stop_value
                # 1) stop hit (stop-first priority)
                if use_fixed_stop:
                    if lo <= active_sl:
                        exits_a[i] = True
                        exit_price_a[i] = float(active_sl)
                        exit_reason_a[i] = "fixed_stop"
                        in_trade = False
                        active_direction = None
                        trailing_stop_value = None
                        continue
                else:
                    # A-M2: the trailing exit is close-triggered, so it is a MARKET
                    # exit (no explicit exit_price): it fills at the next bar's
                    # open under next_open, never at the stop level (filling
                    # LONGs at the level above the close sells too high) and
                    # never at the signal bar's close with a next-bar timestamp.
                    # Stop-order legs (fixed stop on low/high, channel exit on
                    # low/high) keep level fills.
                    if trailing_stop_value is not None and c <= trailing_stop_value:
                        exits_a[i] = True
                        exit_reason_a[i] = "trailing_stop"
                        in_trade = False
                        active_direction = None
                        trailing_stop_value = None
                        continue
                # 2) channel exit: opposite-side stop (stop order -> low check)
                if use_channel_exit and lo <= float(dn_prev):
                    exits_a[i] = True
                    exit_price_a[i] = float(dn_prev)
                    exit_reason_a[i] = "channel_exit"
                    in_trade = False
                    active_direction = None
                    trailing_stop_value = None
                    continue
                # 3) EMA exit (close-based per source)
                if use_ema_exit and c < float(ema_v):
                    exits_a[i] = True
                    exit_reason_a[i] = "ema_exit"
                    in_trade = False
                    active_direction = None
                    trailing_stop_value = None
                    continue
                # 4) session-close flatten
                if bool(exit_on_session_close) and bool(
                    session_exit_bar_a[i] or session_day_start_a[i]
                ):
                    exits_a[i] = True
                    exit_reason_a[i] = "session_close"
                    in_trade = False
                    active_direction = None
                    trailing_stop_value = None
            else:  # SHORT
                if not use_fixed_stop and pd.notna(atr_v):
                    new_stop = c + float(atr_v) * atr_multiplier
                    if trailing_stop_value is None or new_stop < trailing_stop_value:
                        trailing_stop_value = new_stop
                    trailing_stop_at_exit_a[i] = trailing_stop_value
                if use_fixed_stop:
                    if hi >= active_sl:
                        exits_a[i] = True
                        exit_price_a[i] = float(active_sl)
                        exit_reason_a[i] = "fixed_stop"
                        in_trade = False
                        active_direction = None
                        trailing_stop_value = None
                        continue
                else:
                    # A-M2: market exit (mirror of the LONG leg) - no explicit
                    # exit_price, never the stop level.
                    if trailing_stop_value is not None and c >= trailing_stop_value:
                        exits_a[i] = True
                        exit_reason_a[i] = "trailing_stop"
                        in_trade = False
                        active_direction = None
                        trailing_stop_value = None
                        continue
                if use_channel_exit and hi >= float(up_prev):
                    exits_a[i] = True
                    exit_price_a[i] = float(up_prev)
                    exit_reason_a[i] = "channel_exit"
                    in_trade = False
                    active_direction = None
                    trailing_stop_value = None
                    continue
                if use_ema_exit and c > float(ema_v):
                    exits_a[i] = True
                    exit_reason_a[i] = "ema_exit"
                    in_trade = False
                    active_direction = None
                    trailing_stop_value = None
                    continue
                if bool(exit_on_session_close) and bool(
                    session_exit_bar_a[i] or session_day_start_a[i]
                ):
                    exits_a[i] = True
                    exit_reason_a[i] = "session_close"
                    in_trade = False
                    active_direction = None
                    trailing_stop_value = None
        elif i >= first_entry:
            # Gap gate: 1 -> longs only, -1 -> shorts only, 0 -> no trades.
            if gap_filter_active:
                g = int(gap_direction_a[i])
                long_allowed = bool(enable_long) and g == 1
                short_allowed = bool(enable_short) and g == -1
            else:
                long_allowed = bool(enable_long)
                short_allowed = bool(enable_short)

            if bool(exit_on_session_close) and bool(session_exit_bar_a[i]):
                # An entry signalled now would fill at/after the session-close
                # flatten bar and be carried overnight: no new entries from the
                # second-to-last bar of the session.
                continue
            long_breakout = c > float(up_prev)
            short_breakout = c < float(dn_prev)
            long_ema_ok = (not use_ema_filter) or (c > float(ema_v))
            short_ema_ok = (not use_ema_filter) or (c < float(ema_v))

            if long_allowed and long_ema_ok and long_breakout:
                entries_a[i] = True
                direction_a[i] = "LONG"
                in_trade = True
                active_direction = "LONG"
                if use_fixed_stop:
                    active_sl = c - fixed_stop_distance
                    sl_price_a[i] = float(active_sl)
                    trailing_stop_value = None
                else:
                    if pd.notna(atr_v):
                        trailing_stop_value = c - float(atr_v) * atr_multiplier
                        sl_price_a[i] = float(trailing_stop_value)
                        active_sl = float(trailing_stop_value)
                    else:
                        trailing_stop_value = None
                        active_sl = np.nan
            elif short_allowed and short_ema_ok and short_breakout:
                entries_a[i] = True
                direction_a[i] = "SHORT"
                in_trade = True
                active_direction = "SHORT"
                if use_fixed_stop:
                    active_sl = c + fixed_stop_distance
                    sl_price_a[i] = float(active_sl)
                    trailing_stop_value = None
                else:
                    if pd.notna(atr_v):
                        trailing_stop_value = c + float(atr_v) * atr_multiplier
                        sl_price_a[i] = float(trailing_stop_value)
                        active_sl = float(trailing_stop_value)
                    else:
                        trailing_stop_value = None
                        active_sl = np.nan

    entries = pd.Series(entries_a, index=df.index)
    exits = pd.Series(exits_a, index=df.index)
    direction = pd.Series(direction_a, index=df.index, dtype="object")
    sl_price = pd.Series(sl_price_a, index=df.index)
    trailing_stop_at_exit = pd.Series(trailing_stop_at_exit_a, index=df.index)
    exit_price = pd.Series(exit_price_a, index=df.index)
    exit_reason = pd.Series(exit_reason_a, index=df.index, dtype="object")

    indicators_dict = {
        "EMA_200": ema,
        "Upper_Channel": upper_channel,
        "Lower_Channel": lower_channel,
        "ATR": atr,
        "sl_price": sl_price,
        "fixed_stop_distance_pts": pd.Series(
            fixed_stop_distance, index=df.index, dtype=float
        ),
        "trailing_stop_at_exit": trailing_stop_at_exit,
        "direction": direction,
        "gap_direction": gap_direction.astype(float),
        "exit_price": exit_price,
        "exit_reason": exit_reason,
    }
    drawings = signal_markers(
        df,
        [
            (entries & (direction == "LONG"), "belowBar", "arrowUp", "#22c55e", "Long", 30),
            (entries & (direction == "SHORT"), "aboveBar", "arrowDown", "#f97316", "Short", 30),
            (exits, "aboveBar", "arrowDown", "#ef4444", "Exit", 30),
        ],
    )

    return entries, exits, indicators_dict, drawings
