"""Differential test: volatility_breakout generate_signals, old vs new.

The strategy's per-bar loop was re-pointed from pandas ``.iloc`` scalar access
to NumPy arrays (same loop, same state machine). ``tests/strategies/frozen/
old_volatility_breakout.py`` holds the pre-change implementation; every output
(entries, exits, all indicators, drawings) must stay bit-identical.

The scripted coverage frame is built so the default parameters really trade:
it must produce entries and exits of every ``exit_reason`` the strategy can
emit (``force_close``, ``stop_loss``, ``session_exit``) — a frame without
trades would prove nothing.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from tests.strategies import parity_common as pc

OLD = pc.load_frozen("old_volatility_breakout")
NEW_FN = pc.load_live("volatility_breakout")

# Every parameter the strategy reads, in on/off and value variants.
PARAM_GRID = [
    {},
    {"exit_on_session_close": False},
    {"force_close_in_min": 0},
    {"force_close_in_min": 120},
    {
        "start_time": "09:30",
        "end_time": "14:00",
        "atr_mult": 0.6,
        "daily_atr_period": 3,
    },
    {"atr_period": 8, "ATRMulti": 0.4},
    {
        "ExitOnSessionClose": False,
        "StartTime": "10:00",
        "EndTime": "15:30",
        "ForceCloseInMin": 30,
    },
]

COVERAGE_REASONS = {"force_close", "stop_loss", "session_exit"}


def _segment_closes(
    timestamps: pd.DatetimeIndex, segments: dict[str, list[tuple[int, int, float]]], default: float = 100.0
) -> np.ndarray:
    """Close per bar: the price of the ``[start, end)`` NY-minute segment of its date."""
    ny = timestamps.tz_convert("America/New_York")
    out = np.empty(len(timestamps))
    for i, ts in enumerate(ny):
        price = default
        for start, end, value in segments.get(ts.strftime("%Y-%m-%d"), ()):
            minute = ts.hour * 60 + ts.minute
            if start <= minute < end:
                price = value
                break
        out[i] = price
    return out


def _coverage_days() -> list[str]:
    return pc.weekdays("2024-01-02", 14)


def _coverage_segments(days: list[str]) -> dict[str, list[tuple[int, int, float]]]:
    """Per-date price scripts (NY minutes) covering every exit reason.

    - idx5/idx8/idx11: ramp to 104 and hold -> LONG entry, force_close.
    - idx6: ramp to 104 (LONG entry) then dump to 98 -> stop_loss, then a
      SHORT re-entry held to force_close.
    - idx7: dump to 96 (SHORT entry) then rally to 102 -> stop_loss SHORT,
      then a LONG re-entry held to force_close.
    - idx9 is a HALF DAY (bars end 13:00): ramp to 104 -> LONG entry that
      survives the truncated session.
    - idx10 prices stay at 101 (above the carried stop) so the first bar —
      outside the session and on a new date — raises ``session_exit``.
    """
    up = lambda d: [(540, 1020, 104.0)]  # noqa: E731
    segs = {
        days[5]: up(days[5]),
        days[6]: [(540, 660, 104.0), (660, 1020, 98.0)],
        days[7]: [(540, 660, 96.0), (660, 1020, 102.0)],
        days[8]: up(days[8]),
        days[9]: [(540, 780, 104.0)],
        days[10]: [(0, 1020, 101.0)],
        days[11]: [(540, 1020, 103.0)],
    }
    return segs


def coverage_frame(freq: str = "5min") -> pd.DataFrame:
    days = _coverage_days()
    half = days[9]
    ts = pc.session_timestamps(days, freq=freq, day_end={half: "13:00"})
    closes = _segment_closes(ts, _coverage_segments(days))
    return pc.make_ohlcv_frame(ts, closes)


def _random_frame(freq: str, n_days: int, seed: int) -> pd.DataFrame:
    days = pc.weekdays("2024-02-05", n_days)
    ts = pc.session_timestamps(days, freq=freq)
    rng = np.random.default_rng(seed)
    closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.004, len(ts))))
    return pc.make_ohlcv_frame(ts, closes, seed=seed)


def _run_both(df: pd.DataFrame, params: dict):
    return OLD.generate_signals(df, params), NEW_FN(df, params)


class TestCoverageFrame:
    """The scripted frame must really produce every exit reason (default params)."""

    @pytest.mark.parametrize("freq", ["5min", "30min", "1h"])
    def test_all_exit_reasons_and_parity(self, freq):
        df = coverage_frame(freq)
        old, new = _run_both(df, {})
        pc.assert_has_trades_and_reasons(new, COVERAGE_REASONS)
        pc.assert_signal_outputs_equal(old, new)


class TestParityFrames:
    @pytest.mark.parametrize("freq,n_days,seed", [("5min", 6, 1), ("30min", 8, 2), ("1h", 10, 3)])
    @pytest.mark.parametrize("params", PARAM_GRID)
    def test_random_session_frames(self, freq, n_days, seed, params):
        df = _random_frame(freq, n_days, seed)
        old, new = _run_both(df, params)
        pc.assert_signal_outputs_equal(old, new)

    @pytest.mark.parametrize("params", [({},), ({"exit_on_session_close": False},)])
    def test_dst_transition_days(self, params):
        # US DST changes 2024-03-10 and 2024-11-03: session clock must follow NY time.
        days = pc.weekdays("2024-03-04", 12) + pc.weekdays("2024-10-28", 12)
        ts = pc.session_timestamps(days, freq="30min")
        rng = np.random.default_rng(11)
        closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.004, len(ts))))
        df = pc.make_ohlcv_frame(ts, closes, seed=11)
        old, new = _run_both(df, params[0])
        pc.assert_signal_outputs_equal(old, new)

    @pytest.mark.parametrize("params", [{}, {"force_close_in_min": 0}])
    def test_missing_days(self, params):
        # Two scattered missing days plus a full missing week.
        gap = {"2024-03-13", "2024-03-14", "2024-03-15", "2024-03-18", "2024-03-19",
               "2024-03-20", "2024-03-21", "2024-03-22", "2024-04-02"}
        days = pc.weekdays("2024-03-04", 25, skip=gap)
        ts = pc.session_timestamps(days, freq="30min")
        rng = np.random.default_rng(12)
        closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.004, len(ts))))
        df = pc.make_ohlcv_frame(ts, closes, seed=12)
        old, new = _run_both(df, params)
        pc.assert_signal_outputs_equal(old, new)


class TestEdgeFrames:
    """Frame-shape edge cases: NaN prices/volume, no volume, non-default index,
    warm-up attr, empty and tiny frames."""

    @pytest.mark.parametrize(
        "mutate",
        [
            "nan_prices",
            "nan_volume",
            "no_volume",
            "string_index",
            "datetime_index_no_timestamp_col",
            "no_timestamp",
            "trading_start",
        ],
    )
    @pytest.mark.parametrize("params", [{}, {"exit_on_session_close": False}])
    def test_edge_variants(self, mutate, params):
        days = pc.weekdays("2024-03-04", 8)
        ts = pc.session_timestamps(days, freq="30min")
        rng = np.random.default_rng(5)
        closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.004, len(ts))))
        kwargs = {}
        if mutate == "nan_volume":
            kwargs["volume_nan"] = True
        if mutate == "no_volume":
            kwargs["volume"] = False
        if mutate == "trading_start":
            kwargs["trading_start"] = "2024-03-11T00:00:00+00:00"
        df = pc.make_ohlcv_frame(ts, closes, seed=5, **kwargs)
        if mutate == "nan_prices":
            idx = np.arange(0, len(df), 37)
            df.loc[df.index[idx], ["high", "low", "close"]] = np.nan
        elif mutate == "string_index":
            df.index = [f"bar-{i}" for i in range(len(df))]
        elif mutate == "datetime_index_no_timestamp_col":
            df = df.drop(columns=["timestamp"])
            df.index = pd.DatetimeIndex(ts.tz_convert("UTC"))
        elif mutate == "no_timestamp":
            df = df.drop(columns=["timestamp"])
        old, new = _run_both(df, params)
        pc.assert_signal_outputs_equal(old, new)

    @pytest.mark.parametrize("size", [0, 1, 3])
    def test_tiny_frames(self, size):
        days = pc.weekdays("2024-03-04", 2)
        ts = pc.session_timestamps(days, freq="30min")
        df = pc.make_ohlcv_frame(ts, np.full(len(ts), 100.0)).iloc[:size]
        pc.assert_same_outcome(lambda: OLD.generate_signals(df, {}), lambda: NEW_FN(df, {}))

    def test_daily_bars_in_session(self):
        # 1d bars stamped inside the NY session still take the entry path.
        ts = pd.date_range("2024-01-02", periods=260, freq="D", tz="UTC") + pd.Timedelta(hours=14, minutes=30)
        rng = np.random.default_rng(21)
        closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, len(ts))))
        df = pc.make_ohlcv_frame(ts, closes, seed=21)
        old, new = _run_both(df, {})
        pc.assert_signal_outputs_equal(old, new)
