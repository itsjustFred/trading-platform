"""The trading dates of a window come from one pass over it, not one query per day."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from runner import stats
from shared import market_calendar
from shared.venue_calendar import (
    ContinuousCalendar,
    ExchangeSessionCalendar,
    NyseCalendar,
    VenueCalendar,
    exchange_sessions_payload,
)


def _sessions(first: str, last: str, hours: tuple[str, str], zone: str) -> ExchangeSessionCalendar:
    days = pd.bdate_range(first, last)
    return ExchangeSessionCalendar(
        exchange_sessions_payload(
            source="test",
            symbol="X",
            schedule_timezone=zone,
            sessions=[
                # Every seventh session is missing, like a holiday.
                {"date": str(day.date()), "open": hours[0], "close": hours[1]}
                for number, day in enumerate(days)
                if number % 7
            ],
            coverage_start=first,
            coverage_end=last,
        )
    )


CALENDARS = {
    "nyse": NyseCalendar(),
    "crypto": ContinuousCalendar(),
    "exchange": _sessions("2023-12-01", "2024-04-30", ("09:30", "16:00"), "America/New_York"),
    # These sessions run past midnight UTC, or end exactly on it.
    "two-dates": _sessions("2023-12-01", "2024-04-30", ("09:00", "17:00"), "Pacific/Auckland"),
    "to-midnight": _sessions("2023-12-01", "2024-04-30", ("16:00", "19:00"), "America/New_York"),
}


def _asked_day_by_day(
    calendar: VenueCalendar, start: pd.Timestamp, end: pd.Timestamp
) -> set[dt.date]:
    """The definition: a date counts when its UTC day has any trading time."""
    days = pd.date_range(start.normalize(), end.normalize(), freq="D")
    return {
        day.date()
        for day in days
        if calendar.trading_minutes_between(day, day + pd.Timedelta(days=1)) > 0
    }


@pytest.mark.parametrize("name", CALENDARS)
@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2023-12-20T00:00", "2024-01-20T23:59:59"),  # Christmas, New Year, MLK Day
        ("2024-03-05T15:00", "2024-04-03T03:00"),  # DST in New York and Auckland, Good Friday
        ("2024-01-02T22:00", "2024-01-05T01:00"),  # starts after the close, ends before the open
        ("2024-01-05T09:00", "2024-01-05T09:00"),  # one instant
        ("2024-01-05T20:00", "2024-01-05T10:00"),  # reversed inside one day
        ("2024-01-08T00:00", "2024-01-05T00:00"),  # reversed
        ("2024-01-06T00:00", "2024-01-07T23:00"),  # only a weekend
    ],
)
def test_the_dates_are_those_with_trading_time(name: str, start: str, end: str) -> None:
    calendar = CALENDARS[name]
    first, last = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")
    expected = _asked_day_by_day(calendar, first, last)
    assert calendar.daily_bar_dates(first, last) == expected
    assert calendar.daily_bar_dates(first.tz_localize(None), last.tz_localize(None)) == expected


@pytest.mark.parametrize("name", ["crypto", "exchange"])
def test_a_long_window_is_one_query(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calendar = CALENDARS[name]
    queries: list[object] = []
    real = calendar.trading_intervals

    def counted(start: pd.Timestamp, end: pd.Timestamp) -> object:
        queries.append((start, end))
        return real(start, end)

    monkeypatch.setattr(calendar, "trading_intervals", counted)
    dates = calendar.daily_bar_dates(
        pd.Timestamp("2023-12-01", tz="UTC"), pd.Timestamp("2024-04-30", tz="UTC")
    )
    assert len(dates) > 90
    assert len(queries) == 1


def test_stocks_share_one_look_at_the_holidays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The trading dates of a backtest are the same for all of its US stocks."""
    queries: list[object] = []
    real = market_calendar.holidays

    def counted(start: dt.date, end: dt.date) -> frozenset[dt.date]:
        queries.append((start, end))
        return real(start, end)

    monkeypatch.setattr(market_calendar, "holidays", counted)
    market_calendar.sessions_in_range.cache_clear()
    curve = [
        SimpleNamespace(time=day.isoformat(), equity=1.0)
        for day in pd.date_range("2024-01-02", "2024-03-29", freq="D", tz="UTC")
    ]
    _periods, dates = stats._resolve_return_convention(
        equity_curve=curve,
        symbols=[f"SYM{number}" for number in range(5)],
        data_source="yfinance",
        asset_class="equity",
        data_dir=tmp_path,
    )
    assert dates is not None
    assert len(dates) == 61  # 64 weekdays less MLK Day, Presidents' Day and Good Friday
    assert len(queries) == 1
