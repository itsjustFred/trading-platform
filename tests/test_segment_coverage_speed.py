"""The segment coverage gate works on arrays and must answer like the loops did.

The ``_reference_*`` functions are the per-bar loops the gate used before. They
define the expected answer here and are not used by the application.
"""

from __future__ import annotations

from datetime import date
from itertools import pairwise
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data_tools import auto_download, session_model
from shared import ohlcv_store, venue_calendar

START = pd.Timestamp("2024-03-01", tz="UTC")
SESSION = (570, 960)
HOLIDAYS = frozenset({date(2024, 3, 6)})

CALENDARS = {
    "fx": venue_calendar.FxWeekCalendar,
    "crypto": venue_calendar.ContinuousCalendar,
    "fx-holidays": lambda: venue_calendar.FxHolidayCalendar("fx"),
    "nyse": venue_calendar.NyseCalendar,
    # Daily break of an hour, New York time, over the clock change of 10 March.
    "broker": lambda: venue_calendar.BrokerScheduleCalendar(
        {
            "schedule_timezone": "America/New_York",
            "schedule": [
                {"start_second": 86400 * d + 64800, "end_second": 86400 * (d + 1) + 61200}
                for d in range(5)
            ],
        }
    ),
    # A broken schedule: the windows of two days overlap by half an hour.
    "broker-overlap": lambda: venue_calendar.BrokerScheduleCalendar(
        {
            "schedule_timezone": "UTC",
            "schedule": [
                {"start_second": 86400 * d + 79200, "end_second": 86400 * (d + 1) + 81000}
                for d in range(5)
            ],
        }
    ),
}


def _reference_expected_bars(
    calendar: venue_calendar.VenueCalendar,
    start: pd.Timestamp,
    end: pd.Timestamp,
    step_minutes: float,
) -> int:
    epoch = pd.Timestamp(0, tz="UTC")
    step = pd.Timedelta(minutes=step_minutes)
    count = 0
    for index, iv in enumerate(calendar.trading_intervals(start, end)):
        last = min(end, iv.close - pd.Timedelta(microseconds=1))
        anchor = epoch
        if calendar.grid_anchor == "session_open":
            anchor = (
                calendar._session_open_anchor(iv.open)
                if index == 0 and iv.open == start
                else iv.open
            )
        instant = anchor + step * int(np.ceil((iv.open - anchor) / step))
        while instant <= last:
            count += 1
            instant += step
    return count


def _reference_measure(
    calendar: venue_calendar.VenueCalendar,
    stamps: pd.DatetimeIndex,
    end: pd.Timestamp,
    step_minutes: float,
) -> tuple[float, list[float]]:
    """Density and every bar-to-bar gap, in bar slots."""
    if step_minutes == 1440:
        expected = calendar.daily_bar_dates(START, end)
        days = [d for s in stamps if (d := calendar.daily_bar_date(s)) in expected]
        return len(set(days)) / len(expected), [
            sum(1 for day in expected if prev < day < cur) + 1 for prev, cur in pairwise(days)
        ]
    step = pd.Timedelta(minutes=step_minutes)
    intervals = calendar.trading_intervals(START, end)
    opens = [iv.open for iv in intervals]

    def minutes(lo: pd.Timestamp, hi: pd.Timestamp) -> float:
        return auto_download._interval_overlap_minutes(lo, hi, intervals, opens)

    present = [s for s in stamps if minutes(s, s + step) > 0]
    return len(present) / _reference_expected_bars(calendar, START, end, step_minutes), [
        minutes(prev, cur) / step_minutes for prev, cur in pairwise(present)
    ]


def _stamps(rng: np.random.Generator, end: pd.Timestamp, step: float) -> pd.DatetimeIndex:
    """Bars of the whole window with random holes, one longer hole and odd times."""
    stamps = pd.date_range(START, end, freq=pd.Timedelta(minutes=step)).as_unit("ns")
    stamps = stamps[rng.random(len(stamps)) >= rng.choice([0.0, 0.01, 0.05])]
    cut = int(rng.integers(1, len(stamps) - 5))
    stamps = stamps.delete(range(cut, cut + int(rng.integers(0, 5))))
    if rng.random() < 0.2:
        # Below a microsecond, where the measured minutes are rounded.
        stamps = stamps + pd.to_timedelta(rng.integers(-1500, 1500, len(stamps)), unit="ns")
    return stamps[stamps >= START].unique().sort_values()


@pytest.mark.filterwarnings("ignore:Discarding nonzero nanoseconds")
@pytest.mark.parametrize("step", [30.0, 60.0, 1440.0])
@pytest.mark.parametrize("name", CALENDARS)
def test_gate_answers_like_the_per_bar_loops(name: str, step: float) -> None:
    calendar = CALENDARS[name]()
    rng = np.random.default_rng(int(step))
    answers = set()
    for _ in range(8):
        days, minutes = int(rng.integers(8, 20)), int(rng.integers(0, 1440))
        end = START + pd.Timedelta(days=days, minutes=minutes)
        stamps = _stamps(rng, end, step)
        measured, gaps = _reference_measure(calendar, stamps, end, step)
        for density in (0.0, 0.6, 0.95):
            for gap in (1.0, 2.0, 3.0):
                expected = measured >= density and not any(g > gap for g in gaps)
                assert expected == auto_download._calendar_segment_coverage_passes(
                    calendar,
                    start_ts=START,
                    end_ts=end,
                    stamps=stamps,
                    step_minutes=step,
                    min_density=density,
                    max_gap_multiplier=gap,
                )
                answers.add(expected)
    assert answers == {True, False}


@pytest.mark.parametrize("step", [7.0, 60.0, 20 / 3])
@pytest.mark.parametrize("name", CALENDARS)
def test_expected_bars_equals_counting_them(name: str, step: float) -> None:
    calendar = CALENDARS[name]()
    for seconds in (0, 1, 59, 3_600, 52_200, 52_201, 180_000, 777_777):
        end = START + pd.Timedelta(days=11, seconds=seconds)
        start = START + pd.Timedelta(seconds=seconds // 2)
        assert calendar.expected_bars(start, end, step) == _reference_expected_bars(
            calendar, start, end, step
        )


@pytest.mark.parametrize("step", [30.0, 60.0, 240.0])
def test_session_window_gaps_and_counts_equal_the_loops(step: float) -> None:
    rng = np.random.default_rng(int(step))
    answers = set()
    for _ in range(15):
        end = START + pd.Timedelta(days=9, minutes=int(rng.integers(0, 1440)))
        stamps = _stamps(rng, end, step)
        for gap in (1.0, 3.0):
            limit = step * gap
            expected = any(
                session_model.session_trading_minutes_between(a, b, SESSION, HOLIDAYS) > limit
                for a, b in pairwise(stamps)
            )
            assert expected == auto_download._has_gap_above(
                stamps,
                auto_download._session_day_intervals(stamps, SESSION, HOLIDAYS),
                limit,
                lambda a, b: session_model.session_trading_minutes_between(
                    a, b, SESSION, HOLIDAYS
                ),
            )
            answers.add(expected)
        grid = [
            day + pd.Timedelta(minutes=SESSION[0] + k * step)
            for day in pd.date_range(START, end, freq="D")
            if day.weekday() < 5 and day.date() not in HOLIDAYS
            for k in range(int((SESSION[1] - SESSION[0] - 1) // step) + 1)
        ]
        assert session_model.expected_trading_bars(
            START, end, step, SESSION, HOLIDAYS
        ) == sum(1 for instant in grid if instant <= end)
    assert answers == {True, False}


def _store(
    root: Path, stamps: pd.DatetimeIndex, timeframe: str = "1m", segment: str = ""
) -> None:
    frame = pd.DataFrame({"timestamp": stamps})
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = 1.0
    ohlcv_store.write_frame(
        root, "yfinance", "BTCUSDT", timeframe, frame, asset_class="crypto", segment=segment
    )


@pytest.mark.parametrize("session", [None, ("08:00", "16:00")])
def test_no_work_per_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: tuple[str, str] | None
) -> None:
    """Thirty days of minutes: the measure is asked for a handful of pairs only."""
    end = START + pd.Timedelta(days=30)
    _store(tmp_path, pd.date_range(START, end, freq="min"))
    calls = {"n": 0}
    for name in ("_interval_overlap_minutes", "_session_trading_minutes_between"):
        real = getattr(auto_download, name)

        def counted(*args: object, _real=real) -> float:  # noqa: ANN001
            calls["n"] += 1
            return _real(*args)

        monkeypatch.setattr(auto_download, name, counted)
    window = {"symbol": "BTCUSDT", "timeframe": "1m", "data_dir": tmp_path, "session": session}
    assert auto_download.has_sufficient_segment_coverage(
        start=str(START), end=str(end), **window
    )
    assert calls["n"] < 10


def test_no_bars_in_the_window_is_refused(tmp_path: Path) -> None:
    _store(tmp_path, pd.date_range(START, periods=60, freq="min"))
    later = START + pd.Timedelta(days=5)
    assert not auto_download.has_sufficient_segment_coverage(
        symbol="BTCUSDT",
        timeframe="1m",
        start=str(later),
        end=str(later + pd.Timedelta(minutes=30)),
        data_dir=tmp_path,
        min_density=0.0,
    )


@pytest.mark.parametrize("measured", [3.0, 3.0 + 1e-9])
@pytest.mark.parametrize("side", [-1, 0, 1])
def test_the_measure_decides_at_the_edges_of_the_rounding_band(
    side: int, measured: float
) -> None:
    gap = pd.Timedelta(minutes=3) + side * pd.Timedelta(auto_download._ROUNDING_NS, unit="ns")
    stamps = pd.DatetimeIndex([START, START + gap]).as_unit("ns")
    open_all_day = [venue_calendar.TradingInterval(START, START + pd.Timedelta(days=1))]
    assert auto_download._has_gap_above(stamps, open_all_day, 3.0, lambda _a, _b: measured) == (
        measured > 3.0
    )


@pytest.mark.parametrize(("missing", "passes"), [(24, True), (25, False)])
def test_a_density_equal_to_the_limit_passes(missing: int, passes: bool) -> None:
    calendar = venue_calendar.ContinuousCalendar()
    end = START + pd.Timedelta(hours=480)
    stamps = pd.date_range(START, periods=480, freq="h").as_unit("ns")
    assert len(stamps) == calendar.expected_bars(START, end, 60.0) == 480
    # Every tenth bar, so that no gap is longer than the limit.
    stamps = stamps.delete(np.arange(1, missing + 1) * 10)
    assert passes == auto_download._calendar_segment_coverage_passes(
        calendar,
        start_ts=START,
        end_ts=end,
        stamps=stamps,
        step_minutes=60.0,
        min_density=0.95,
        max_gap_multiplier=3.0,
    )


def test_bars_at_both_ends_of_the_window_count(tmp_path: Path) -> None:
    stamps = pd.date_range(START, periods=50, freq="h").as_unit("ns")
    _store(tmp_path, stamps)
    entries = ohlcv_store.list_datasets(tmp_path)
    assert entries
    found = auto_download._timestamps_in_entries(entries, stamps[10], stamps[20])
    assert list(found) == list(stamps[10:21])


def test_unsorted_intervals_are_not_measured_with_arrays() -> None:
    end = START + pd.Timedelta(days=30)
    intervals = venue_calendar.NyseCalendar().trading_intervals(START, end)
    lo = pd.date_range(START, end, freq="h").as_unit("ns").asi8
    assert auto_download._open_ns_between(lo[:-1], lo[1:], intervals) is not None
    for wrong in (intervals[::-1], [intervals[1], intervals[0], *intervals[2:]]):
        assert auto_download._open_ns_between(lo[:-1], lo[1:], wrong) is None


def _covered(root: Path, end: pd.Timestamp, session: tuple[str, str] | None = None) -> bool:
    return auto_download.has_sufficient_segment_coverage(
        symbol="BTCUSDT",
        timeframe="1h",
        start=str(START),
        end=str(end),
        data_dir=root,
        session=session,
    )


def test_a_bar_stored_in_two_segments_counts_once(tmp_path: Path) -> None:
    grid = pd.date_range(START, periods=100, freq="h")
    nine_of_ten = grid[np.arange(100) % 10 != 5]
    for segment in ("", "again"):
        _store(tmp_path, nine_of_ten, "1h", segment)
    assert not _covered(tmp_path, grid[-1])


def test_segments_are_measured_together_in_time_order(tmp_path: Path) -> None:
    grid = pd.date_range(START, periods=100, freq="h")
    # Every segment holds each fifth bar, which alone is a gap above the limit.
    for number in range(5):
        _store(tmp_path, grid[number::5], "1h", f"s{number}")
    assert _covered(tmp_path, grid[-1])


@pytest.mark.parametrize("day", [0, 14, 29])
def test_a_hole_on_any_day_of_a_session_window_is_seen(tmp_path: Path, day: int) -> None:
    days = pd.date_range(START, periods=30, freq="B")
    grid = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in range(8, 16)])
    end = days[-1] + pd.Timedelta(hours=16)
    _store(tmp_path / "whole", grid, "1h")
    assert _covered(tmp_path / "whole", end, ("08:00", "16:00"))
    hole = (grid > days[day] + pd.Timedelta(hours=8)) & (grid < days[day] + pd.Timedelta(hours=15))
    _store(tmp_path / "hole", grid[~hole], "1h")
    assert not _covered(tmp_path / "hole", end, ("08:00", "16:00"))


def _passes(
    calendar: venue_calendar.VenueCalendar,
    stamps: pd.DatetimeIndex,
    end: pd.Timestamp,
    step: float,
) -> bool:
    return auto_download._calendar_segment_coverage_passes(
        calendar,
        start_ts=START,
        end_ts=end,
        stamps=stamps,
        step_minutes=step,
        min_density=0.0,
        max_gap_multiplier=3.0,
    )


def test_a_bar_outside_the_session_does_not_hide_a_hole() -> None:
    calendar = venue_calendar.FxWeekCalendar()
    end = START + pd.Timedelta(days=7)
    close, reopen = (
        calendar.trading_intervals(START, end)[0].close,
        calendar.trading_intervals(START, end)[1].open,
    )
    grid = pd.date_range(START, end, freq="h").as_unit("ns")
    grid = grid[(grid < close) | (grid >= reopen)]
    two_hours = pd.Timedelta(hours=2)
    # Two open hours are missing on each side of the weekend.
    holed = grid[(grid < close - two_hours) | (grid >= reopen + two_hours)]
    assert _passes(calendar, grid, end, 60.0)
    assert not _passes(calendar, holed, end, 60.0)
    saturday = pd.DatetimeIndex([close + pd.Timedelta(hours=20)])
    assert not _passes(calendar, holed.append(saturday).sort_values(), end, 60.0)


@pytest.mark.parametrize("first_missing", [1, 7, 15])
def test_a_daily_hole_next_to_either_end_is_seen(first_missing: int) -> None:
    calendar = venue_calendar.ContinuousCalendar()
    days = pd.date_range(START, periods=20, freq="D").as_unit("ns")
    for missing, passes in ((2, True), (3, False), (4, False)):
        if first_missing + missing > 19:
            continue
        holed = days.delete(range(first_missing, first_missing + missing))
        assert _passes(calendar, holed, days[-1], 1440.0) == passes


@pytest.mark.parametrize("name", ["crypto", "broker-overlap"])
@pytest.mark.parametrize("from_end", [False, True])
def test_an_hourly_hole_next_to_either_end_is_seen(name: str, from_end: bool) -> None:
    calendar = CALENDARS[name]()
    # Monday 23:00 to Wednesday 12:00, open all the time in both calendars.
    start, end = START + pd.Timedelta(hours=95), START + pd.Timedelta(hours=132)
    # A bar at the very end of the window has no open time left and is not measured.
    grid = pd.date_range(start, end, freq="h", inclusive="left").as_unit("ns")
    for missing, passes in ((1, True), (4, False)):
        first = len(grid) - 1 - missing if from_end else 1
        holed = grid.delete(range(first, first + missing))
        assert passes == auto_download._calendar_segment_coverage_passes(
            calendar,
            start_ts=start,
            end_ts=end,
            stamps=holed,
            step_minutes=60.0,
            min_density=0.0,
            max_gap_multiplier=3.0,
        )


@pytest.mark.parametrize(
    ("minute", "bars"), [(569, 0), (570, 1), (629, 1), (630, 2), (930, 7), (959, 7), (1000, 7)]
)
def test_a_window_ending_inside_a_session_counts_the_bars_until_then(
    minute: int, bars: int
) -> None:
    # Friday: seven hourly bars from 9:30 until the close at 16:00.
    end = START + pd.Timedelta(minutes=minute)
    assert session_model.expected_trading_bars(START, end, 60.0, SESSION, HOLIDAYS) == bars


def test_a_bar_with_less_than_a_millisecond_of_open_time_counts() -> None:
    end = START + pd.Timedelta(hours=10)
    late = pd.DatetimeIndex([end - pd.Timedelta(microseconds=500)])
    stamps = pd.date_range(START, periods=9, freq="h").append(late).as_unit("ns")
    assert auto_download._calendar_segment_coverage_passes(
        venue_calendar.ContinuousCalendar(),
        start_ts=START,
        end_ts=end,
        stamps=stamps,
        step_minutes=60.0,
        min_density=0.95,
        max_gap_multiplier=3.0,
    )


@pytest.mark.parametrize(("missing", "passes"), [(2, True), (3, False)])
def test_a_hole_in_a_session_window_is_measured_against_the_limit(
    tmp_path: Path, missing: int, passes: bool
) -> None:
    days = pd.date_range(START, periods=30, freq="B")
    grid = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in range(8, 16)])
    _store(tmp_path, grid.delete(range(82, 82 + missing)), "1h")
    assert _covered(tmp_path, days[-1] + pd.Timedelta(hours=16), ("08:00", "16:00")) == passes


def test_a_first_day_with_one_bar_is_a_hole_in_a_session_window(tmp_path: Path) -> None:
    days = pd.date_range(START, periods=30, freq="B")
    grid = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in range(8, 16)])
    _store(tmp_path, grid.delete(range(1, 8)), "1h")
    assert not _covered(tmp_path, days[-1] + pd.Timedelta(hours=16), ("08:00", "16:00"))


@pytest.mark.parametrize(("missing", "passes"), [(1, True), (2, False)])
def test_a_daily_density_equal_to_the_limit_passes(missing: int, passes: bool) -> None:
    days = pd.date_range(START, periods=20, freq="D").as_unit("ns")
    assert passes == auto_download._calendar_segment_coverage_passes(
        venue_calendar.ContinuousCalendar(),
        start_ts=START,
        end_ts=days[-1] + pd.Timedelta(hours=1),
        stamps=days.delete(np.arange(1, missing + 1) * 5),
        step_minutes=1440.0,
        min_density=0.95,
        max_gap_multiplier=3.0,
    )


def test_a_last_day_with_one_bar_is_a_hole_in_a_session_window(tmp_path: Path) -> None:
    days = pd.date_range(START, periods=30, freq="B")
    grid = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in range(8, 16)])
    _store(tmp_path, grid.delete(range(len(grid) - 8, len(grid) - 1)), "1h")
    assert not _covered(tmp_path, days[-1] + pd.Timedelta(hours=16), ("08:00", "16:00"))


@pytest.mark.parametrize(
    ("step", "density", "gap"), [(60, 0.4, 3.0), (30, 0.95, 2.0), (60, 0.95, 5.0)]
)
def test_a_session_window_answers_like_the_per_bar_loops(
    tmp_path: Path, step: int, density: float, gap: float
) -> None:
    window, timeframe = (480, 960), {30: "30m", 60: "1h"}[step]
    rng = np.random.default_rng(int(density * 100))
    outcomes = set()
    for number in range(40):
        days = pd.date_range(START, periods=int(rng.integers(2, 25)), freq="B")
        grid = pd.DatetimeIndex(
            [d + pd.Timedelta(minutes=m) for d in days for m in range(*window, step)]
        )
        keep = rng.random(len(grid)) >= rng.choice([0.0, 0.02, 0.5])
        # One run of missing bars, often next to the first or the last bar.
        size = int(rng.integers(0, 8))
        at = int(rng.choice([1, len(grid) - 1 - size, rng.integers(1, len(grid) - size)]))
        keep[at : at + size] = False
        keep[[0, -1]] = True
        stamps, end = grid[keep], days[-1] + pd.Timedelta(hours=16)
        _store(tmp_path / str(number), stamps, timeframe)
        dense = len(stamps) / len(grid) >= density
        no_hole = all(
            session_model.session_trading_minutes_between(a, b, window, frozenset()) <= step * gap
            for a, b in pairwise(stamps)
        )
        assert (dense and no_hole) == auto_download.has_sufficient_segment_coverage(
            symbol="BTCUSDT",
            timeframe=timeframe,
            start=str(START),
            end=str(end),
            data_dir=tmp_path / str(number),
            session=("08:00", "16:00"),
            min_density=density,
            max_gap_multiplier=gap,
        )
        outcomes.add((dense, no_hole))
    assert {(True, True), (True, False)} <= outcomes
    # Too few bars without a hole needs a strict density and a wide gap limit.
    assert ((False, True) in outcomes) == (gap == 5.0)


@pytest.mark.parametrize(("missing", "passes"), [(4, True), (5, False)])
def test_a_session_density_equal_to_the_limit_passes(
    tmp_path: Path, missing: int, passes: bool
) -> None:
    days = pd.date_range(START, periods=10, freq="B")
    grid = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in range(8, 16)])
    _store(tmp_path, grid.delete(np.arange(1, missing + 1) * 10), "1h")
    assert _covered(tmp_path, days[-1] + pd.Timedelta(hours=16), ("08:00", "16:00")) == passes


@pytest.mark.parametrize(
    ("missing", "passes"),
    [
        # Good Friday, 29 March, owes a US stock no bars. The Thursday before does.
        ((), True),
        (("03-28 14", "03-28 15", "03-28 16", "03-28 17", "03-28 18", "03-28 19"), False),
        # The open time around the closed day: exactly three hours, then four.
        (("03-28 19", "04-01 14"), True),
        (("03-28 18", "03-28 19", "04-01 14"), False),
    ],
)
def test_a_holiday_is_no_hole_in_a_session_window(
    tmp_path: Path, missing: tuple[str, ...], passes: bool
) -> None:
    days = [d for d in pd.date_range(START, periods=40, freq="B") if d.date() != date(2024, 3, 29)]
    stamps = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in range(14, 20)])
    stamps = stamps.drop([pd.Timestamp(f"2024-{hour}:00", tz="UTC") for hour in missing])
    frame = pd.DataFrame({"timestamp": stamps}).assign(
        open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0
    )
    ohlcv_store.write_frame(tmp_path, "yfinance", "AAPL", "1h", frame, asset_class="stock")
    assert passes == auto_download.has_sufficient_segment_coverage(
        symbol="AAPL",
        timeframe="1h",
        start=str(START),
        end=str(days[-1] + pd.Timedelta(hours=20)),
        data_dir=tmp_path,
        session=("14:00", "20:00"),
    )
