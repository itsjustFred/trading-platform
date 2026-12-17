"""Tests for the strategy: Price Channel Bidirectional.

Small synthetic frames (no market data). Every README deviation gets at least
one test that fails if the ported behaviour breaks:

- D1 — entries rest as one-bar limit orders at ``bound +/- bar spread``,
  exits are level exits at the opposite bound raised on the reaching bar;
- D2 — EMA/SMA are read on the last *completed* bar (the EA reads the
  forming bar); the EMA is SMA-seeded like MQL5's ``iMA``;
- D3 — the D1 ATR is the forming day's true range averaged over the last
  N existing days, and is sizing-only (no protective stop is published);
- D5 — no usable ATR distance means no entry;
- D6/D7 — direction parameter and the long-first tie-break;
- day roll / weekend gap / DST — the D1 ATR day grouping stays on the UTC
  clock and a missing calendar day takes no window slot.

Fixture note: the EA's ``prevClose >= lowerBound`` / ``prevClose <= upperBound``
guards can never fire — the previous bar is inside the 20-bar channel window,
so its close always sits within ``[min low, max high]`` (pinned by
``test_prev_close_guards_are_vacuous``). The fixtures below therefore control
signals through the channel reachability of the *next* bar and the filters.
"""

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from strategies.price_channel_bidirectional.price_channel_bidirectional import (
    STRATEGY_META,
    generate_signals,
)

SPREAD = 0.00002


def make_frame(bars, *, start="2024-01-02 00:00", freq="h", spread=SPREAD, stamps=None):
    """Build a two-sided frame from ``(open, high, low, close)`` tuples."""
    if stamps is None:
        stamps = pd.date_range(start, periods=len(bars), freq=freq, tz="UTC")
    frame = pd.DataFrame(
        {
            "timestamp": stamps,
            "open": [b[0] for b in bars],
            "high": [b[1] for b in bars],
            "low": [b[2] for b in bars],
            "close": [b[3] for b in bars],
        }
    )
    frame["ask_open"] = frame["open"] + spread
    frame["ask_high"] = frame["high"] + spread
    frame["ask_low"] = frame["low"] + spread
    frame["ask_close"] = frame["close"] + spread
    return frame


def position_of(frame, row):
    return int(frame.index[frame["timestamp"] == row][0])


#: Long round-trip fixture. Bar 0 pins the channel bounds (low 1.1000, high
#: 1.1010); bars 1..18 sit inside it (low 1.1005 / high 1.1008), so the resting
#: limit of every earlier signal bar never fills. Bar 19 is the last signal bar
#: before the position opens, bar 20 fills the limit (its low dips below the
#: bound but its high stays below the upper bound), bar 21 reaches the upper
#: bound and closes the long. Bars 22..24 are flat again.
LONG_SETUP = [(1.1002, 1.1010, 1.1000, 1.1004)]  # bar 0: pins low+high
LONG_SETUP += [(1.1005, 1.1008, 1.1005, 1.1007)] * 18  # bars 1..18: inside
LONG_SETUP += [(1.1005, 1.1008, 1.1005, 1.1007)]  # bar 19: last signal bar
LONG_SETUP += [(1.0992, 1.1002, 1.0990, 1.0996)]  # bar 20: fills the limit
LONG_SETUP += [(1.1000, 1.1015, 1.0995, 1.1014)]  # bar 21: upper-bound exit
LONG_SETUP += [(1.1005, 1.1008, 1.1005, 1.1007)] * 3  # bars 22..24: idle


#: Bars 0..19 of LONG_SETUP plus flat bars: the limit fills on bar 20 and no
#: later bar reaches the upper bound, so the position stays open to the end.
LONG_OPEN_END = list(LONG_SETUP[:20]) + [
    (1.1005, 1.1006, 1.1005, 1.1005)
] * 3

#: Short fixture: a falling series (EMA(3) above the close, SMA(3) falling, so
#: only the short filter passes) with a spike on bar 20 that fills the resting
#: sell limit and a bar 21 that trades down to the lower bound.
SHORT_SETUP = [(1.1005, 1.1010, 1.0995, 1.1008)]  # bar 0: pins the high
SHORT_SETUP += [
    (
        1.1010 - i * 0.0003,
        1.1010 - i * 0.0003 + 0.0005,
        1.1010 - i * 0.0003 - 0.0005,
        1.1010 - i * 0.0003,
    )
    for i in range(1, 20)
]
SHORT_SETUP.append((1.0958, 1.1020, 1.0956, 1.1018))  # bar 20: fills the limit
SHORT_SETUP.append((1.1000, 1.1006, 1.0950, 1.0956))  # bar 21: lower-bound exit
SHORT_SETUP += [
    (
        1.1010 - i * 0.0003,
        1.1010 - i * 0.0003 + 0.0005,
        1.1010 - i * 0.0003 - 0.0005,
        1.1010 - i * 0.0003,
    )
    for i in range(22, 25)
]

SHORT_PARAMS = {"ema_period": 3, "sma_period": 3, "atr_period": 1}
NO_FILTERS = {
    "require_ema_filter": False,
    "require_sma_filter": False,
    "atr_period": 1,  # a 1-day window keeps the ATR valid without history
}


def signals(frame, params=None):
    entries, exits, indicators, _ = generate_signals(frame, params or {})
    e_mask = entries.to_numpy()
    x_mask = exits.to_numpy()
    return {
        "entries": entries,
        "exits": exits,
        "indicators": indicators,
        "entry_positions": {
            position_of(frame, row) for row in frame.loc[e_mask, "timestamp"]
        },
        "entry_dirs": list(indicators["direction"][e_mask]),
        "entry_types": list(indicators["entry_order_type"][e_mask]),
        "entry_levels": list(indicators["entry_price"][e_mask]),
        "entry_expiry": list(indicators["entry_expiry_bars"][e_mask]),
        "exit_rows": frame.loc[x_mask, "timestamp"].tolist(),
        "exit_types": list(indicators["exit_order_type"][x_mask]),
        "exit_levels": list(indicators["exit_price"][x_mask]),
    }


def rolling_bounds(frame, period=20):
    low = frame["low"].astype(float)
    high = frame["high"].astype(float)
    return (
        low.rolling(period, min_periods=period).min(),
        high.rolling(period, min_periods=period).max(),
    )


# ── D1: resting limit entries / level exits ───────────────────────────────────


def test_entry_rests_as_one_bar_limit_at_lower_bound_plus_spread():
    frame = make_frame(LONG_SETUP)
    lower, _ = rolling_bounds(frame)
    out = signals(frame, NO_FILTERS)
    assert out["entry_dirs"] == ["LONG"] * len(out["entry_dirs"])
    assert set(out["entry_types"]) == {"limit"}
    assert set(out["entry_expiry"]) == {1.0}
    # Every signal bar rests at that bar's lower bound plus its spread.
    for row, level in zip(frame.loc[out["entries"], "timestamp"], out["entry_levels"], strict=True):
        pos = position_of(frame, row)
        assert level == pytest.approx(float(lower.iloc[pos]) + SPREAD)
    # No signal on the fill bar: the position is open there. (Bar 21 may
    # re-signal AFTER its exit closed the position — the EA re-arms on the
    # next tick of the same bar; the engine keeps that bar's new order.)
    assert 20 not in out["entry_positions"]
    # The order may never fill on its signal bar: bar 19's own low is above the
    # level, bar 20's ask low reaches it — the engine fills a resting long
    # limit on the ask side, i.e. ``ask_low <= level``.
    assert frame["ask_low"].iloc[19] > float(lower.iloc[19]) + SPREAD
    assert frame["ask_low"].iloc[20] <= float(lower.iloc[19]) + SPREAD


def test_exit_is_level_exit_at_upper_bound_minus_spread():
    frame = make_frame(LONG_SETUP)
    _, upper = rolling_bounds(frame)
    out = signals(frame, NO_FILTERS)
    assert out["exit_rows"] == [frame["timestamp"].iloc[21]]
    assert out["exit_types"] == ["level"]
    # The exit uses the SHIFTED 20-bar window (excludes the exit bar) minus the
    # bar's spread, and is raised on the bar whose traded range reaches it.
    assert out["exit_levels"][0] == pytest.approx(float(upper.iloc[20]) - SPREAD)
    assert frame["high"].iloc[21] >= out["exit_levels"][0]


def test_short_entry_rests_at_upper_bound_minus_spread():
    frame = make_frame(SHORT_SETUP)
    _, upper = rolling_bounds(frame)
    out = signals(frame, SHORT_PARAMS)
    assert out["entry_dirs"] == ["SHORT"] * len(out["entry_dirs"])
    for row, level in zip(frame.loc[out["entries"], "timestamp"], out["entry_levels"], strict=True):
        pos = position_of(frame, row)
        assert level == pytest.approx(float(upper.iloc[pos]) - SPREAD)
    # A short fills on the BID side: the bar's high reaching the level. The
    # spike on bar 20 fills the last resting order (signalled on bar 19).
    assert 19 in out["entry_positions"]
    assert 20 not in out["entry_positions"]
    assert frame["high"].iloc[20] >= float(upper.iloc[19]) - SPREAD


def test_short_exit_is_level_exit_at_lower_bound_plus_spread():
    frame = make_frame(SHORT_SETUP)
    lower, _ = rolling_bounds(frame)
    out = signals(frame, SHORT_PARAMS)
    # The fill happens on bar 20 (the spike); the exit fires on the first bar
    # whose ask low reaches the shifted lower bound plus the spread — bar 22.
    assert out["exit_rows"] == [frame["timestamp"].iloc[22]]
    assert out["exit_types"] == ["level"]
    assert out["exit_levels"][0] == pytest.approx(float(lower.iloc[21]) + SPREAD)
    # A short exit buys the ask: the engine judges the level on the ask range.
    assert frame["ask_low"].iloc[22] <= out["exit_levels"][0]
    assert frame["ask_low"].iloc[21] > out["exit_levels"][0]


def test_no_exit_before_the_position_exists():
    # The first 20 bars are flat inside the channel: no exit signal may fire
    # while the EA would be flat (the port's state machine tracks the fill).
    frame = make_frame(LONG_SETUP[:19])
    out = signals(frame, NO_FILTERS)
    assert out["exits"].sum() == 0


# ── D2: indicators on the last completed bar ──────────────────────────────────


def test_ema_is_sma_seeded_like_mql5_ima():
    from shared.indicators import presets

    close = pd.Series(np.arange(1.0, 12.0))
    ema = presets.ema(close, 4, seed="sma")
    seed = close.iloc[:4].mean()  # MQL5 iMA seeds the EMA with the SMA
    alpha = 2.0 / 5.0
    expected = [seed]
    for price in close.iloc[4:]:  # the recursion starts after the seed window
        expected.append(expected[-1] + alpha * (price - expected[-1]))
    assert ema.iloc[3:].tolist() == pytest.approx(expected)
    assert ema.iloc[:3].isna().all()


def test_ema_filter_reads_the_signal_bar_not_the_next_bar():
    # The port's long filter compares the bar's ask close against the EMA of
    # that SAME bar. On a rising series (no limit ever fills, so the state
    # stays flat) the signals must match ``ask_close[s] > ema[s]`` exactly —
    # and there are bars where the ask close is above the bar's own EMA but at
    # or below the NEXT bar's EMA: only a signal-bar rule can signal them (the
    # EA's forming-bar read would not).
    prices = [1.1000 + i * 0.0002 for i in range(30)]
    prices[25] = prices[20] + 0.0004  # a plateau: the next bar's EMA lifts
    bars = [(p - 0.0001, p + 0.0001, p - 0.0002, p) for p in prices]
    frame = make_frame(bars)
    params = {"require_sma_filter": False, "ema_period": 5, "atr_period": 1}
    entries, _, indicators, _ = generate_signals(frame, params)
    ema = indicators["ema"]
    ask_close = frame["ask_close"].astype(float)
    _, upper = rolling_bounds(frame)
    signalled = set(entries[entries].index)
    # The channel must be defined on every signalled bar.
    for i in signalled:
        assert pd.notna(upper.iloc[i])
    # Flat bars (EMA defined, channel defined): signal iff ask close > ema[s].
    for i in range(len(frame)):
        if i in signalled or pd.isna(upper.iloc[i]) or pd.isna(ema.iloc[i]):
            continue
        assert ask_close.iloc[i] <= ema.iloc[i], i
    # Discriminating bars: ask close above this bar's EMA but at/below the
    # NEXT bar's EMA. The EA's forming-bar read would refuse them.
    discriminating = [
        i
        for i in range(len(frame) - 1)
        if pd.notna(ema.iloc[i])
        and pd.notna(ema.iloc[i + 1])
        and ask_close.iloc[i] > ema.iloc[i]
        and ask_close.iloc[i] <= ema.iloc[i + 1]
    ]
    assert discriminating, "fixture must contain discriminating bars"
    assert discriminating[0] in signalled


def test_sma_filter_requires_a_rising_sma():
    # Flat closes keep the SMA constant → not rising → no long signal.
    warm = [(1.1002, 1.1008, 1.1000, 1.1004)]
    warm += [(1.1005, 1.1008, 1.1005, 1.1007)] * 19
    frame = make_frame(warm + [(1.1005, 1.1008, 1.1005, 1.1007)] * 5)
    out = signals(frame, {"require_ema_filter": False, "atr_period": 1})
    assert out["entries"].sum() == 0
    # With the filter disabled the same frame signals.
    out_off = signals(frame, NO_FILTERS)
    assert out_off["entries"].sum() > 0


# ── D3: forming-day D1 ATR, sizing-only ───────────────────────────────────────


def _day(day_open, high, low, day=0, hours=6):
    """Six 4-hour bars on UTC day ``2024-01-02 + day`` (00:00..20:00)."""
    bars = []
    for i in range(hours):
        base = day_open + (high - day_open) * (i + 1) / hours
        bars.append((base, high, low, base))
    bars[0] = (day_open, high, low, day_open)
    stamps = pd.date_range(
        f"2024-01-{2 + day:02d} 00:00", periods=hours, freq="4h", tz="UTC"
    )
    return stamps, bars


def test_atr_is_the_forming_day_average_over_existing_days():
    day_specs = [
        (100.0, 100.5, 99.0, 0),   # day 1: TR = 1.5 (no previous day)
        (100.0, 100.2, 99.8, 1),   # day 2: TR = max(.4, .3, .7) = 0.7
        (100.0, 100.3, 99.7, 2),   # day 3: TR = max(.6, .1, .5) = 0.6
        (100.0, 100.1, 99.9, 3),   # day 4 (partial): TR = max(.2, .2, .4) = 0.4
    ]
    bars, stamps = [], pd.DatetimeIndex([], tz="UTC")
    for day_open, high, low, offset in day_specs:
        _, day_bars = _day(day_open, high, low, day=offset)
        bars += day_bars
        stamps = stamps.append(
            pd.date_range(
                f"2024-01-{2 + offset:02d} 00:00", periods=6, freq="4h", tz="UTC"
            )
        )
    frame = make_frame(bars, stamps=stamps)
    _, _, indicators, _ = generate_signals(frame, {"atr_period": 2})
    atr = indicators["atr_d1"]
    # One day alone cannot fill a 2-day window.
    assert pd.isna(atr.iloc[5])
    # Day 2's bars (6..11) all carry mean(day1 TR, day2 partial TR).
    assert atr.iloc[6] == pytest.approx((1.5 + 0.7) / 2)   # day 2 opens
    assert atr.iloc[11] == pytest.approx((1.5 + 0.7) / 2)  # day 2 ends
    # Day 3's window rolls: mean(day2 TR, day3 partial TR) = 0.65.
    assert atr.iloc[12] == pytest.approx((0.7 + 0.6) / 2)
    # The partial day 4's own TR enters the forming-day average.
    assert atr.iloc[18] == pytest.approx((0.6 + 0.4) / 2)
    assert atr.iloc[23] == pytest.approx((0.6 + 0.4) / 2)


def test_atr_is_prefix_stable_no_lookahead():
    # The forming-day ATR must not read bars after the current one: the value
    # on the first 1400 bars of a long frame is identical when they are loaded
    # on their own (regression guard for the day-window shift).
    from shared import ohlcv_store
    from tests.helpers import resolve_ohlcv_root, resolve_store_data_root

    data_root = resolve_ohlcv_root(Path(__file__).parent.parent.parent / "tests" / "fixtures")
    if not (data_root / "dukascopy").is_dir():  # pragma: no cover - data-gated
        pytest.skip("no local OHLCV store (set TP_TEST_OHLCV_DIR)")
    df = ohlcv_store.read_frame(
        ohlcv_store.find_dataset(
            resolve_store_data_root(data_root), "EURUSD", "1h", data_source="dukascopy"
        ),
        start="2024-01-01",
        end="2024-04-01",
    )
    full = generate_signals(df, {})[2]["atr_sizing_distance"]
    part = generate_signals(df.iloc[:1400], {})[2]["atr_sizing_distance"]
    a = full.iloc[:1400].to_numpy()
    b = part.iloc[:1400].to_numpy()
    m = np.isfinite(a) & np.isfinite(b)
    assert m.sum() > 100
    assert np.max(np.abs(a[m] - b[m])) == 0.0


def test_atr_multiplier_scales_the_sizing_distance():
    # A non-degenerate range: a zero-range frame would leave every ATR at 0
    # and make the ratio assertion vacuously true.
    bars = [(1.1, 1.101, 1.099, 1.1)] * 40
    frame = make_frame(bars)
    _, _, plain, _ = generate_signals(frame, {"atr_period": 1})
    _, _, scaled, _ = generate_signals(
        frame, {"atr_period": 1, "atr_multiplier": 2.5}
    )
    assert plain["atr_sizing_distance"].abs().max() > 0
    ratio = scaled["atr_sizing_distance"] / plain["atr_sizing_distance"]
    finite = ratio.dropna()
    assert not finite.empty
    assert finite.eq(2.5).all()


def test_no_protective_stop_is_published():
    # D3: the ATR distance is sizing-only — the EA has no stop loss, so no
    # stop_loss/sl_price/stop_distance signal may exist.
    frame = make_frame([(1.1, 1.1, 1.1, 1.1)] * 40)
    _, _, indicators, _ = generate_signals(frame, {})
    forbidden = {"stop_loss", "sl_price", "stop_distance", "sizing_sl_price"}
    assert forbidden.isdisjoint(set(indicators))
    assert not any(str(key).startswith("stop") for key in indicators)


# ── D5: no usable ATR → no entry ──────────────────────────────────────────────


def test_no_entry_without_a_usable_atr_distance():
    # One single day only: a 14-period D1 ATR has no history. The EA would
    # fall back to InpLotSize; the port has no fixed-lot mode and skips.
    frame = make_frame(LONG_SETUP)
    params = dict(NO_FILTERS, atr_period=14)
    out = signals(frame, params)
    assert out["entries"].sum() == 0


# ── D6/D7: direction parameter and tie-breaks ─────────────────────────────────


def test_new_day_resets_the_running_range():
    day1 = [(100.0, 100.5, 99.5, 100.0)] * 3   # 2024-01-02 20:00..22:00 UTC
    day2 = [(100.2, 100.25, 100.1, 100.2)] * 3  # 2024-01-03 20:00..22:00 UTC
    stamps = pd.date_range("2024-01-02 20:00", periods=3, freq="h", tz="UTC").append(
        pd.date_range("2024-01-03 20:00", periods=3, freq="h", tz="UTC")
    )
    frame = make_frame(day1 + day2, stamps=stamps)
    _, _, indicators, _ = generate_signals(frame, {"atr_period": 1})
    # Day 1 TR = 1.0; day 2 TR = max(.15, |100.25-100.0|=.25, |100.1-100.0|=.1)
    # = 0.25 — the new day's range re-bases (it must not carry day 1's range).
    assert indicators["atr_d1"].iloc[2] == pytest.approx(1.0)
    assert indicators["atr_d1"].iloc[3] == pytest.approx(0.25)


def test_trade_direction_long_only_blocks_the_short_setup():
    # A strictly falling series (no spike): the short filter passes, the long
    # filter never does.
    prices = [1.1010 - i * 0.0003 for i in range(25)]
    bars = [
        (p, p + 0.0005, p - 0.0005, p) for p in prices
    ]
    frame = make_frame(bars)
    params = dict(SHORT_PARAMS, trade_direction="long_only")
    out = signals(frame, params)
    assert out["entries"].sum() == 0


def test_trade_direction_short_only_allows_the_short_setup():
    prices = [1.1010 - i * 0.0003 for i in range(25)]
    frame = make_frame([(p, p + 0.0005, p - 0.0005, p) for p in prices])
    params = dict(SHORT_PARAMS, trade_direction="short_only")
    out = signals(frame, params)
    assert out["entries"].sum() > 0
    assert set(out["entry_dirs"]) == {"SHORT"}


def test_numeric_direction_aliases_follow_the_ea_enum():
    # ENUM_TRADE_DIRECTION: LONG_ONLY = 0, SHORT_ONLY = 1, BOTH = 2.
    prices = [1.1010 - i * 0.0003 for i in range(25)]
    frame = make_frame([(p, p + 0.0005, p - 0.0005, p) for p in prices])
    assert signals(frame, dict(SHORT_PARAMS, trade_direction="0"))[
        "entries"
    ].sum() == 0
    short_only = signals(frame, dict(SHORT_PARAMS, trade_direction="1"))
    assert short_only["entries"].sum() > 0
    assert set(short_only["entry_dirs"]) == {"SHORT"}
    both = signals(frame, dict(SHORT_PARAMS, trade_direction="2"))
    assert set(both["entry_dirs"]) <= {"LONG", "SHORT"}


def test_long_signal_wins_when_both_sides_trigger_on_one_bar():
    # D7: with both filters disabled the long and the short condition hold on
    # the same bar; the EA's OnTick evaluates the LONG block first.
    frame = make_frame(LONG_SETUP)
    out = signals(frame, NO_FILTERS)
    assert out["entry_dirs"] == ["LONG"] * len(out["entry_dirs"])


# ── one position at a time ────────────────────────────────────────────────────


def test_no_entry_signal_while_the_position_is_open():
    frame = make_frame(LONG_SETUP)
    out = signals(frame, NO_FILTERS)
    # No signal on the fill bar: the EA never stacks a second position, so
    # while the (filled) order is open the port stays silent.
    assert 20 not in out["entry_positions"]
    assert 19 in out["entry_positions"]


def test_entry_signals_resume_after_the_exit():
    setup = list(LONG_SETUP) + [(1.1005, 1.1008, 1.1005, 1.1007)] * 3
    frame = make_frame(setup)
    out = signals(frame, NO_FILTERS)
    assert out["exits"].sum() == 1
    # Bar 22 (flat, inside the channel) is after the exit: it signals again.
    assert 22 in out["entry_positions"]


def test_position_open_at_the_end_of_frame_emits_no_phantom_exit():
    # A position still open at the last bar must not emit a phantom exit; the
    # engine's end-of-data close takes it (same guard as us100_scalper).
    frame = make_frame(LONG_OPEN_END)
    out = signals(frame, NO_FILTERS)
    assert out["exits"].sum() == 0


# ── day roll / weekend gap / DST ──────────────────────────────────────────────


def test_missing_calendar_day_takes_no_atr_window_slot():
    # Fri/Sat have no bars (weekend gap): the ATR window spans the last N
    # EXISTING days, so the Saturday hole must not consume a window slot.
    fri = [(100.0, 100.4, 99.6, 100.0), (100.0, 100.4, 99.6, 100.1)]
    sun = [(100.0, 100.2, 99.8, 100.0), (100.0, 100.2, 99.8, 100.1)]
    stamps = [
        "2024-01-05 10:00",
        "2024-01-05 11:00",
        "2024-01-08 10:00",
        "2024-01-08 11:00",
    ]
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(stamps, utc=True),
            "open": [b[0] for b in fri + sun],
            "high": [b[1] for b in fri + sun],
            "low": [b[2] for b in fri + sun],
            "close": [b[3] for b in fri + sun],
        }
    )
    frame["ask_open"] = frame["open"] + SPREAD
    frame["ask_high"] = frame["high"] + SPREAD
    frame["ask_low"] = frame["low"] + SPREAD
    frame["ask_close"] = frame["close"] + SPREAD
    _, _, indicators, _ = generate_signals(frame, {"atr_period": 2})
    # Friday TR = 0.8, Sunday TR = max(.4,.1,.3) = 0.4 → Sunday's ATR = 0.6.
    assert indicators["atr_d1"].iloc[2] == pytest.approx(0.6)
    assert indicators["atr_d1"].iloc[3] == pytest.approx(0.6)





def test_dst_switch_keeps_the_day_grouping_on_utc():
    # The EA has no clock-time logic, but the D1 ATR day grouping must stay on
    # the UTC clock across the US March switch (2024-03-10). Distinct daily
    # ranges plus a 2-day window make the assignment observable: a local-clock
    # grouping would fold the 02:00-05:00 UTC bars of 2024-03-09 (still
    # 2024-03-08 evening in America/New_York) into the previous day and shift
    # the window.
    def day(low, high, day_str, hours):
        return [
            (100.0, high, low, 100.0) if h == 0 else (100.0, high, low, high)
            for h in range(hours)
        ], pd.date_range(f"{day_str} 00:00", periods=hours, freq="h", tz="UTC")

    before, stamps_before = day(99.0, 101.0, "2024-03-09", 24)
    after, stamps_after = day(98.0, 102.0, "2024-03-11", 24)
    frame = make_frame(
        before + after, stamps=stamps_before.append(stamps_after)
    )
    _, _, indicators, _ = generate_signals(frame, {"atr_period": 2})
    atr = indicators["atr_d1"]
    # Day 1 (2024-03-09 UTC): TR = 2.0, no previous UTC day in the frame.
    assert pd.isna(atr.iloc[23])
    # Day 2 (2024-03-11 UTC, the switch day has no bars): the window is the
    # two existing UTC days, TR 2.0 and 4.0 → 3.0.
    assert atr.iloc[24] == pytest.approx(3.0)
    assert atr.iloc[-1] == pytest.approx(3.0)


# ── source-fidelity characterizations ─────────────────────────────────────────


def test_prev_close_guards_are_vacuous():
    # The EA's ``prevClose >= lowerBound`` / ``prevClose <= upperBound`` can
    # never fire: the previous bar is inside the 20-bar window, so its close
    # always sits inside [min low, max high]. The port keeps the same guards
    # for source fidelity; this pins that they never change the outcome.
    frame = make_frame(LONG_SETUP)
    lower, upper = rolling_bounds(frame)
    close = frame["close"].astype(float)
    valid = lower.notna()
    assert (close[valid] >= lower[valid]).all()
    assert (close[valid] <= upper[valid]).all()


def test_missing_timestamps_are_refused():
    frame = make_frame([(1.1, 1.1, 1.1, 1.1)] * 25)
    frame.loc[3, "timestamp"] = pd.NaT
    with pytest.raises(ValueError, match="UTC timestamps"):
        generate_signals(frame, {})


# ── parameters ────────────────────────────────────────────────────────────────


def test_every_source_input_is_a_parameter_with_the_ea_default():
    parameters = STRATEGY_META["parameters"]
    assert parameters["channel_period"] == 20
    assert parameters["trade_direction"] == "both"
    assert parameters["ema_period"] == 200
    assert parameters["require_ema_filter"] is True
    assert parameters["sma_period"] == 9
    assert parameters["require_sma_filter"] is True
    assert parameters["lot_size"] == 0.1
    assert parameters["magic_number"] == 13579
    assert parameters["use_money_management"] is True
    assert parameters["risk_percent"] == 1.0
    assert parameters["atr_period"] == 14
    assert parameters["atr_multiplier"] == 1.0
    assert parameters["slippage_points"] == 50
    assert parameters["debug_mode"] is False
    # The sizing bridge: 1% of the 100000 tester deposit.
    assert parameters["fixed_risk_amount"] == 1000.0


def test_first_atr_column_is_the_sizing_distance():
    frame = make_frame([(1.1, 1.1, 1.1, 1.1)] * 40)
    _, _, indicators, _ = generate_signals(frame, {})
    atr_columns = [key for key in indicators if str(key).lower().startswith("atr")]
    # The engine reads the FIRST atr* column for sizing: it must be the
    # sizing distance, not a different ATR publication.
    assert atr_columns[0] == "atr_sizing_distance"
