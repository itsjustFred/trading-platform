"""The file validator reads the daily trading window from arrays, not bar by bar."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data_tools import session_model, validate
from shared import ohlcv_store


def _day_by_day(stamps: pd.DatetimeIndex, step_minutes: float) -> tuple[int, int] | None:
    """The definition: the middle one of all first bars, and of all last bars."""
    days: dict[object, list[int]] = {}
    for stamp in stamps:
        days.setdefault(stamp.date(), []).append(stamp.hour * 60 + stamp.minute)
    start = sorted(min(minutes) for minutes in days.values())[len(days) // 2]
    end = sorted(max(minutes) for minutes in days.values())[len(days) // 2] + int(step_minutes)
    return (start, end) if end - start >= step_minutes * 2 and end > start else None


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", None])
@pytest.mark.parametrize("step", [1.0, 7.0, 60.0, 240.0])
def test_the_window_is_the_median_of_the_days(step: float, zone: str | None) -> None:
    rng = np.random.default_rng(int(step))
    answers = set()
    for _ in range(40):
        # Over the clock change of 10 March, sparse, unsorted and with repeats.
        grid = pd.date_range("2024-03-06", "2024-03-14", freq=f"{int(step)}min", tz=zone)
        first, last = sorted(rng.choice(grid.hour, 2))
        grid = grid[(grid.hour >= first) & (grid.hour <= last)]
        stamps = grid[rng.integers(0, len(grid), int(rng.integers(2, 60)))]
        # Seconds do not count.
        stamps = stamps + pd.to_timedelta(rng.integers(0, 60, len(stamps)), unit="s")
        expected = _day_by_day(stamps, step)
        assert session_model.observed_session_window_median_of_days(stamps, step) == expected
        assert session_model.observed_session_window_median_of_days(list(stamps), step) == expected
        answers.add(expected)
    assert len(answers) > 5


def test_no_work_per_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Twenty stock sessions of minutes with one hole, found without a Python step per bar."""
    days = pd.bdate_range("2024-04-01", periods=20, tz="UTC")
    stamps = pd.DatetimeIndex(
        [day + pd.Timedelta(minutes=m) for day in days for m in range(810, 1200)]
    )
    hole = (stamps >= days[12] + pd.Timedelta(minutes=900)) & (
        stamps < days[12] + pd.Timedelta(minutes=1000)
    )
    frame = pd.DataFrame({"timestamp": stamps[~hole]}).assign(
        open=1.0, high=2.0, low=0.5, close=1.5, volume=1.0
    )
    ohlcv_store.write_frame(tmp_path, "testsrc", "AAA", "1m", frame, asset_class="equity")
    calls = 0
    real = validate.as_utc_timestamp

    def counted(value: object) -> pd.Timestamp:
        nonlocal calls
        calls += 1
        return real(value)

    monkeypatch.setattr(validate, "as_utc_timestamp", counted)
    path = ohlcv_store.list_datasets(tmp_path)[0].path
    result = validate.validate_parquet(path, ohlcv_root=tmp_path / "ohlcv")
    assert result.total_rows == 7700
    assert [gap["gap_minutes"] for gap in result.gaps] == [101.0]
    assert calls < 200


@pytest.mark.parametrize(("timeframe", "found"), [("1h", True), ("1d", False), ("odd", False)])
def test_only_known_timeframes_below_a_day_have_a_window(timeframe: str, found: bool) -> None:
    hours = pd.date_range("2024-01-02 09:00", periods=8, freq="h", tz="UTC")
    window = validate._observed_session_window(hours, timeframe)
    assert window == ((540, 1020) if found else None)


def _hours(date: str, first: int, last: int) -> list[pd.Timestamp]:
    day = pd.Timestamp(date, tz="UTC")
    return [day + pd.Timedelta(hours=hour) for hour in range(first, last + 1)]


# The same ten days of April in three years; only the first year has long days.
_YEARS = [
    stamp
    for year, first, last in ((2022, 9, 20), (2023, 14, 16), (2024, 14, 16))
    for day in pd.bdate_range(f"{year}-04-04", periods=10)
    for stamp in _hours(str(day.date()), first, last)
]


@pytest.mark.parametrize(
    ("stamps", "gaps"),
    [
        pytest.param(_YEARS, 2, id="every-day-is-its-own-day"),
        # The hole is inside the session only if the bar before or after it counts.
        pytest.param(_hours("2024-04-01", 9, 9) + _hours("2024-04-01", 13, 16), 1, id="first-bar"),
        pytest.param(_hours("2024-04-01", 9, 13) + _hours("2024-04-01", 17, 17), 1, id="last-bar"),
    ],
)
def test_every_bar_of_a_file_counts_for_the_window(
    tmp_path: Path, stamps: list[pd.Timestamp], gaps: int
) -> None:
    frame = pd.DataFrame({"timestamp": stamps}).assign(
        open=1.0, high=2.0, low=0.5, close=1.5, volume=1.0
    )
    path = ohlcv_store.write_frame(tmp_path, "testsrc", "AAA", "1h", frame, asset_class="equity")
    result = validate.validate_parquet(path, ohlcv_root=tmp_path / "ohlcv")
    assert len(result.gaps) == gaps
