"""
US100 Intraday Scalper (long-only NQ breakout scalper).

Vectorized port of the MQL5 EA "us100 intrayday scalper single-symbol mql5.txt"
(discord-zenomtrader-forum-strategies / US100 INTRADAY SCALPER):

- Midnight reference: H1 close into NY midnight (00:00 ET).
- Breakout detect 00:00-08:00 ET: any high > midnight_close + buffer -> armed.
- Entry window 08:00-16:00 ET: hourly buy-stop at prev-H1-close + entry
  offset; the native engine (#525) rests it as a pending stop order —
  re-placed every signal bar, filled at the level on the first later bar
  whose high reaches it (gap-through fills at the open), expiring at the
  16:00 ET flatten. One fill/day.
- Protective stop at prev-H1-close - SL offset; EOD flatten at 16:00 ET (market
  exit filled at the 16:00 OPEN: the signal is raised on the bar before, because
  signal exits fill at the next bar open).

Session mapping: the MQL5 server hours (GMT+3) 07:00 / 07-15h / 15-23h / 23:00
correspond to NY midnight / 00:00-08:00 ET / 08:00-16:00 ET / 16:00 ET; the
port expresses everything in America/New_York derived from bar timestamps.

PARAMETER CONFLICT (infos.txt vs code): infos.txt says entry 0.5 / SL 0.1 /
buffer 0.12, the .txt CODE uses EntryOffsetPercent 0.12 / StopLossPercent 0.10
/ BreakoutBufferPercent 0.12 with ReferencePrice 25000.0. THE CODE WINS:
defaults below are the code values (30 / 25 / 30 points).
"""

import numpy as np
import pandas as pd

from shared.bar_timing import clock_exit_signal_mask, modal_bar_minutes
from shared.strategy_markers import entry_exit_markers
from shared.trading_start import first_entry_bar

STRATEGY_META = {
    "name": "US100 Intraday Scalper",
    "version": "1.3.1",
    "source_url": "https://discord.com/channels/1230977283888648315/1453162378509418657/1453162378509418657",
    "notes": (
        "Long-only NQ scalper ported from 'us100 intrayday scalper "
        "single-symbol mql5.txt'. CONFLICT: infos.txt says entry 0.5 / SL 0.1 "
        "/ buffer 0.12; the .txt CODE uses 0.12 / 0.10 / 0.12 with "
        "ReferencePrice 25000.0 — the code values are implemented "
        "(entry 30pt / SL 25pt / buffer 30pt). MQL5 server hours map to ET: "
        "07:00 ref -> NY midnight, 07-15h detect -> 00:00-08:00 ET, 15-23h "
        "buy-stops -> 08:00-16:00 ET, 23:00 flatten -> 16:00 ET. "
        "Approximations: the buy-stop is a native pending stop order "
        "(#525) — the strategy re-signals it every entry-window bar and the "
        "engine fills the first later bar whose high reaches the level "
        "(gap-through fills at the open); SL exits at bar-low touch via the "
        "armed stop_loss plus the strategy's own exit signal; one fill per "
        "ET day; the resting order expires at 16:00 ET (entry_expiry_time) "
        "so it can never fill after the flatten. The strategy predicts the "
        "fill with the engine's trigger side — ask_high on a two-sided "
        "frame, the bar high otherwise — to keep its one-fill-per-day "
        "state machine in sync. 1.1.0: the EOD flatten is a market "
        "exit without an explicit price; its signal is raised on the bar "
        "before 16:00 ET so it fills at the 16:00 open (next_open), instead "
        "of the old 'book the signal-bar close' price hack; a missing "
        "post-16:00-ET bar books 'day_reset_flatten' on the first bar of the "
        "next ET day (no look-ahead: the last bar of the prior day cannot "
        "know it is the last) instead of dropping the position."
    ),
    "parameters": {
        "reference_price": 25000.0,
        "entry_offset_percent": 0.12,
        "stop_loss_percent": 0.10,
        "breakout_buffer_percent": 0.12,
    },
    "tags": {
        "type": ["breakout", "intraday", "scalper", "long-only"],
        "source": "zenomtrader-discord",
        "link": "https://discord.com/channels/1230977283888648315/1453162378509418657/1453162378509418657",
        "asset_class": ["indices"],
        "complexity": "medium",
    },
}

_TZ = "America/New_York"
_BREAKOUT_START = 0  # 00:00 ET
_BREAKOUT_END = 8 * 60  # 08:00 ET
_ENTRY_END = 16 * 60  # 16:00 ET (flatten)


def _prev_h1_close(close: pd.Series, ts_ny: pd.Series) -> pd.Series:
    """Previous completed H1-bar close aligned to every bar.

    On 1h data this is close.shift(1); on finer data (1m) it is the close of
    the previous clock hour, matching the EA's iClose(H1, 1) semantics.
    """
    hour_key = ts_ny.dt.floor("h")
    # Epoch-int keys: tz-aware Timestamps never match a tz-naive group index,
    # so map on ints (one int per clock hour) instead of datetimes.
    hour_id = pd.Series(hour_key.astype("int64").values, index=close.index)
    hourly_last = close.groupby(hour_id).last()
    return hour_id.map(hourly_last.shift(1))


def generate_signals(df: pd.DataFrame, params: dict):
    reference_price = float(params.get("reference_price", 25000.0))
    entry_offset_percent = float(params.get("entry_offset_percent", 0.12))
    stop_loss_percent = float(params.get("stop_loss_percent", 0.10))
    breakout_buffer_percent = float(params.get("breakout_buffer_percent", 0.12))

    entry_points = reference_price * entry_offset_percent / 100.0
    stop_points = reference_price * stop_loss_percent / 100.0
    buffer_points = reference_price * breakout_buffer_percent / 100.0

    open_ = df["open"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)

    if "timestamp" in df.columns:
        ts_ny = pd.to_datetime(df["timestamp"], utc=True, errors="coerce").dt.tz_convert(_TZ)
    else:
        ts_ny = pd.to_datetime(df.index, utc=True, errors="coerce").tz_convert(_TZ)
        # Keep the tz-aware series (no .values round-trip: that strips the
        # timezone and silently shifts session windows to UTC).
        ts_ny = pd.Series(ts_ny, index=df.index)
    minutes_now = (ts_ny.dt.hour * 60 + ts_ny.dt.minute).to_numpy()
    et_day = ts_ny.dt.date.to_numpy()
    # Signal exits fill at the NEXT bar's open: the EOD flatten is raised on the
    # first bar whose end reaches 16:00 ET so it fills at the 16:00 open.
    eod_signal = np.asarray(
        clock_exit_signal_mask(minutes_now, modal_bar_minutes(ts_ny), _ENTRY_END)
    )

    prev_h1 = _prev_h1_close(close, ts_ny)
    stop_level = prev_h1 + entry_points
    stop_loss_level = prev_h1 - stop_points

    # #525: the engine triggers a resting buy stop on the ASK side of a
    # two-sided frame (#472), so the fill prediction below must read
    # ``ask_high`` there or `traded` desyncs from the engine's fills.
    # One-sided frames (no ask columns) keep the canonical ``high``.
    # Engine parity on partial-ask rows: where ``ask_high`` is missing the
    # engine prices the ask as bid high + the row's quoted spread (the
    # median positive ask-minus-bid diff), NOT the bare bid high — mirror
    # that here or the prediction desyncs on NaN-ask bars.
    if "ask_high" in df.columns:
        ask_high = df["ask_high"].astype(float)
        diffs = []
        for field in ("open", "high", "low", "close"):
            ask_col = f"ask_{field}"
            if ask_col in df.columns:
                diff = df[ask_col].astype(float) - df[field].astype(float)
                diffs.append(diff.where(diff > 0))
        row_spread = (
            pd.concat(diffs, axis=1).median(axis=1)
            if diffs
            else pd.Series(0.0, index=df.index)
        )
        fill_high = ask_high.fillna(
            df["high"].astype(float) + row_spread.fillna(0.0)
        )
    else:
        fill_high = high

    # Cells are read and written through arrays: one pandas access per cell and
    # bar was most of this function's time. The loop's logic is unchanged.
    n = len(df)
    high_a = high.to_numpy(dtype=float)
    low_a = low.to_numpy(dtype=float)
    close_a = close.to_numpy(dtype=float)
    fill_high_a = fill_high.to_numpy(dtype=float)
    stop_level_a = stop_level.to_numpy(dtype=float)
    stop_loss_level_a = stop_loss_level.to_numpy(dtype=float)
    entries_a = np.zeros(n, dtype=bool)
    exits_a = np.zeros(n, dtype=bool)
    direction_a = np.full(n, np.nan, dtype=object)
    sl_price_a = np.full(n, np.nan)
    entry_stop_a = np.full(n, np.nan)
    entry_expiry_time_a = np.full(n, np.nan, dtype=object)
    midnight_close_a = np.full(n, np.nan)
    armed_a = np.zeros(n, dtype=bool)
    exit_price_a = np.full(n, np.nan)
    exit_reason_a = np.full(n, np.nan, dtype=object)
    # Predicted fill bars — drives the chart markers, not the engine: the
    # engine fills the resting stop itself, this only mirrors its rule so
    # the one-fill-per-day state machine and the markers stay in sync.
    fill_marks_a = np.zeros(n, dtype=bool)

    cur_day = None
    ref = np.nan
    cond = False
    traded = False
    in_trade = False
    active_sl = np.nan
    pending_level = np.nan
    pending_sl = np.nan

    first_entry = first_entry_bar(df)
    for i in range(n):
        if et_day[i] != cur_day:
            if in_trade:
                # B-H1: day-reset flatten. The 16:00-ET exit never fired
                # (no post-16:00 bar in the frame, e.g. a session-data gap).
                # Signal the flatten on THIS bar - the first bar of the new
                # ET day - so the next-open fill lands one bar into the new
                # day, the same convention as channel_breakout's
                # session_day_start flatten. Marking the previous bar would
                # be look-ahead: that bar's "signal" would depend on today's
                # date, which live cannot know when the bar closed.
                exits_a[i] = True
                exit_reason_a[i] = "day_reset_flatten"
            cur_day = et_day[i]
            # H1 close into NY midnight: previous bar's close at the first bar
            # of the ET day (exactly iClose(H1,1) at 07:00 server on H1 data).
            ref = float(close_a[i - 1]) if i > 0 else float(close_a[i])
            cond = False
            traded = False
            in_trade = False
            active_sl = np.nan
            pending_level = np.nan
            pending_sl = np.nan

        midnight_close_a[i] = ref
        mins = int(minutes_now[i])

        if _BREAKOUT_START <= mins < _BREAKOUT_END and pd.notna(ref):
            if float(high_a[i]) > ref + buffer_points:
                cond = True
        armed_a[i] = cond

        # #525: the resting buy-stop fills on the first bar AFTER its signal
        # bar whose high reaches the level — never on the signal bar itself.
        # Predict that fill here (the engine's trigger side: ask_high on a
        # two-sided frame, high otherwise) so `traded`/`in_trade` track the
        # engine's position. The 16:00-ET bound mirrors entry_expiry_time:
        # the order is dead by the flatten bar, so a late-day touch must not
        # mark a fill.
        if (
            not in_trade
            and not traded
            and pd.notna(pending_level)
            and mins < _ENTRY_END
            and float(fill_high_a[i]) >= pending_level
        ):
            in_trade = True
            traded = True
            active_sl = pending_sl
            pending_level = np.nan
            pending_sl = np.nan
            fill_marks_a[i] = True

        if in_trade:
            if float(low_a[i]) <= active_sl:
                exits_a[i] = True
                exit_price_a[i] = float(active_sl)
                exit_reason_a[i] = "stop_loss"
                in_trade = False
                active_sl = np.nan
            elif eod_signal[i]:
                exits_a[i] = True
                exit_reason_a[i] = "time_exit_eod"
                in_trade = False
                active_sl = np.nan
            continue

        if (
            i >= first_entry
            and _BREAKOUT_END <= mins < _ENTRY_END
            and cond
            and not traded
            and pd.notna(stop_level_a[i])
        ):
            # Re-signal the buy-stop every entry-window bar: the engine keeps
            # one pending order per side and cancel/replaces it, so the
            # resting level tracks prev-H1-close + offset like the EA's
            # hourly re-place. entry_expiry_time bounds the order to the
            # 16:00 ET flatten — without it a late touch would fill a stop
            # the EA had already cancelled.
            level = float(stop_level_a[i])
            sl = float(stop_loss_level_a[i])
            entries_a[i] = True
            direction_a[i] = "LONG"
            entry_stop_a[i] = level
            sl_price_a[i] = sl
            expiry = ts_ny.iloc[i].normalize() + pd.Timedelta(hours=16)
            entry_expiry_time_a[i] = expiry.tz_convert("UTC").isoformat()
            pending_level = level
            pending_sl = sl

    if in_trade and n > 0:
        # B-H1 edge: the frame ends mid-day with an open position (no further
        # bar to trigger the 16:00 EOD exit or a day-change flatten). Signal the
        # exit on the last bar (the engine's end-of-data close takes it)
        # instead of dropping the position (phantom trade: entry without exit).
        last = n - 1
        # PM11: skip when the entry fired on this very bar — a same-bar flatten
        # would book a phantom round trip (entry at the stop level, exit at the
        # close) for a position that never held. The next frame's day-reset or
        # EOD exit picks it up instead.
        if not entries_a[last]:
            exits_a[last] = True
            exit_reason_a[last] = "day_reset_flatten"

    entries = pd.Series(entries_a, index=df.index)
    exits = pd.Series(exits_a, index=df.index)
    direction = pd.Series(direction_a, index=df.index, dtype=object)
    sl_price = pd.Series(sl_price_a, index=df.index)
    entry_stop = pd.Series(entry_stop_a, index=df.index)
    entry_expiry_time = pd.Series(entry_expiry_time_a, index=df.index, dtype=object)
    midnight_close = pd.Series(midnight_close_a, index=df.index)
    armed = pd.Series(armed_a, index=df.index)
    exit_price = pd.Series(exit_price_a, index=df.index)
    exit_reason = pd.Series(exit_reason_a, index=df.index, dtype=object)
    fill_marks = pd.Series(fill_marks_a, index=df.index)

    _ = open_  # retained for OHLCV-shape parity; logic keys off high/low/close
    indicators_dict = {
        "midnight_close": midnight_close,
        "buffer_level": midnight_close + buffer_points,
        "prev_h1_close": prev_h1,
        "entry_stop": entry_stop,
        "entry_expiry_time": entry_expiry_time,
        "direction": direction,
        "sl_price": sl_price,
        "armed": armed,
        "exit_price": exit_price,
        "exit_reason": exit_reason,
    }

    # Mark the predicted FILL bars, not the order-placement bars: entries is
    # now True on every re-signal bar while the stop rests.
    drawings = entry_exit_markers(df, fill_marks, exits, entry_text="Scalp Long", limit=200)

    return entries, exits, indicators_dict, drawings
