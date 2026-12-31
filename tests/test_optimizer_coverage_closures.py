"""The optimizer's segment gate knows the exchange closures of the coverage gate (#878).

``analyze_ohlcv_coverage`` accepts a Christmas or New Year closure of a 24x5
CFD; ``has_sufficient_segment_coverage`` counted the same days as missing bars.
Every "accepted" case has a counterpart with a real hole that must be refused.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from data_tools import validate
from data_tools.auto_download import (
    DataRequirement,
    analyze_ohlcv_coverage,
    has_sufficient_segment_coverage,
)
from data_tools.validate import validate_parquet
from runner import optimizer
from shared import ohlcv_store, venue_calendar

FREQ = {"15m": "15min", "1h": "1h", "4h": "4h", "1d": "1D"}

#: The published XAUUSD week (New York time): 18:00-17:00 with a daily break.
_METALS_WEEK = [
    {"start_second": day * 86_400 + 18 * 3600, "end_second": (day + 1) * 86_400 + 17 * 3600}
    for day in range(5)
]


def _bars(
    first: str,
    last: str,
    timeframe: str,
    group: venue_calendar.ClosureGroup | None,
    holes: tuple[tuple[str, str], ...] = (),
) -> pd.DatetimeIndex:
    """Bars of a 24x5 feed that closes on ``group``'s days, minus ``holes``."""
    calendar = (
        venue_calendar.FxHolidayCalendar(group)
        if group is not None
        else venue_calendar.FxWeekCalendar()
    )
    start = pd.Timestamp(first, tz="UTC")
    end = pd.Timestamp(last, tz="UTC") + pd.Timedelta(days=1)
    grid = pd.date_range(start, end, freq=FREQ[timeframe], inclusive="left")
    if timeframe == "1d":
        labels = calendar.daily_bar_dates(start, end + pd.Timedelta(days=2))
        grid = grid[[stamp.date() in labels for stamp in grid]]
    else:
        step = pd.Timedelta(FREQ[timeframe])
        is_open = np.zeros(len(grid), dtype=bool)
        for iv in calendar.trading_intervals(start, end + step):
            is_open |= (grid < iv.close) & (grid + step > iv.open)
        grid = grid[is_open]
    for lo, hi in holes:
        grid = grid[(grid < pd.Timestamp(lo, tz="UTC")) | (grid >= pd.Timestamp(hi, tz="UTC"))]
    return grid


def _store(
    root: Path,
    symbol: str,
    timeframe: str,
    asset_class: str,
    stamps: pd.DatetimeIndex,
    source: str = "dukascopy",
) -> None:
    frame = pd.DataFrame({"timestamp": stamps})
    for column, value in (("open", 1.0), ("high", 1.1), ("low", 0.9), ("close", 1.0)):
        frame[column] = value
    frame["volume"] = 10
    ohlcv_store.write_frame(root, source, symbol, timeframe, frame, asset_class=asset_class)


def _cache_metals_schedule(root: Path, symbol: str = "XAUUSD") -> None:
    path = root / "venue_calendars" / "ctrader" / f"{symbol}.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "kind": "broker_schedule",
                "name": f"ctrader-{symbol}",
                "source": "ctrader",
                "symbol": symbol,
                "schedule_timezone": "America/New_York",
                "schedule": _METALS_WEEK,
                "holidays": [],
            }
        ),
        encoding="utf-8",
    )


def _cache_utc_schedule(root: Path, symbol: str = "XAUUSD") -> None:
    """A venue whose trading day runs from midnight to midnight UTC."""
    week = {"start_second": 86_400, "end_second": 6 * 86_400}
    path = root / "venue_calendars" / "ctrader" / f"{symbol}.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "kind": "broker_schedule",
                "name": f"ctrader-{symbol}",
                "source": "ctrader",
                "symbol": symbol,
                "schedule_timezone": "UTC",
                "schedule": [week],
                "holidays": [],
            }
        ),
        encoding="utf-8",
    )


def _passes(root: Path, symbol: str, timeframe: str, start: str, end: str, **kwargs) -> bool:
    return has_sufficient_segment_coverage(
        symbol=symbol, timeframe=timeframe, start=start, end=end, data_dir=root, **kwargs
    )


# ── FX: the reported case ────────────────────────────────────────────────────


@pytest.mark.parametrize("timeframe", ["15m", "1h", "4h"])
def test_both_gates_accept_the_christmas_and_new_year_closure(tmp_path, timeframe):
    start, end = "2023-12-01", "2024-01-31"
    _store(tmp_path, "EURUSD", timeframe, "forex", _bars(start, end, timeframe, "fx"))
    report = analyze_ohlcv_coverage(
        tmp_path, DataRequirement(symbol="EURUSD", timeframe=timeframe, start=start, end=end)
    )
    assert report["status"] == "warning"
    assert _passes(tmp_path, "EURUSD", timeframe, start, end)


def test_daily_bars_do_not_owe_the_closure_days(tmp_path):
    """Two closed weekdays in three weeks are far more than 5% of the bars."""
    start, end = "2023-12-18", "2024-01-06"
    _store(tmp_path, "EURUSD", "1d", "forex", _bars(start, end, "1d", "fx"))
    assert _passes(tmp_path, "EURUSD", "1d", start, end)


@pytest.mark.parametrize("timeframe", ["15m", "1h", "4h"])
@pytest.mark.parametrize(
    "hole",
    [
        # As long as the closure, on an ordinary trading day.
        ("2024-01-09T22:00", "2024-01-10T22:00"),
        # The trading day right after, and right before, a closure.
        ("2024-01-01T22:00", "2024-01-02T22:00"),
        ("2023-12-21T22:00", "2023-12-22T22:00"),
        # Sixteen open hours beside the closure.
        ("2024-01-01T22:00", "2024-01-02T14:00"),
    ],
)
def test_a_real_hole_is_still_refused(tmp_path, timeframe, hole):
    start, end = "2023-12-01", "2024-01-31"
    _store(tmp_path, "EURUSD", timeframe, "forex", _bars(start, end, timeframe, "fx", (hole,)))
    assert not _passes(tmp_path, "EURUSD", timeframe, start, end)


@pytest.mark.parametrize(
    ("resumes", "accepted"), [("2024-01-02T00:00", True), ("2024-01-02T01:00", False)]
)
def test_the_gap_limit_beside_a_closure_is_unchanged(tmp_path, resumes, accepted):
    """Trading resumes on 2024-01-01 at 22:00 UTC. The last bar before the
    closure opens one hour before the close, so 1h bars may resume at 00:00
    (3 open hours) but not later. The 12 hours of the coverage gate do not
    apply here."""
    start, end = "2023-12-01", "2024-01-31"
    stamps = _bars(start, end, "1h", "fx", (("2024-01-01T22:00", resumes),))
    _store(tmp_path, "EURUSD", "1h", "forex", stamps)
    assert _passes(tmp_path, "EURUSD", "1h", start, end) is accepted


def test_daily_hole_beside_the_closure_is_refused(tmp_path):
    start, end = "2023-12-18", "2024-01-06"
    stamps = _bars(start, end, "1d", "fx", (("2023-12-26", "2023-12-27"),))
    _store(tmp_path, "EURUSD", "1d", "forex", stamps)
    assert not _passes(tmp_path, "EURUSD", "1d", start, end)


def test_forex_gets_no_good_friday(tmp_path):
    """Good Friday closes metals and indices, but forex trades."""
    start, end = "2024-03-15", "2024-04-15"
    stamps = _bars(start, end, "1h", "us_holidays")
    _store(tmp_path, "EURUSD", "1h", "forex", stamps)
    assert not _passes(tmp_path, "EURUSD", "1h", start, end)


def test_a_feed_that_trades_through_the_closure_still_passes(tmp_path):
    start, end = "2023-12-01", "2024-01-31"
    _store(tmp_path, "EURUSD", "1h", "forex", _bars(start, end, "1h", None))
    assert _passes(tmp_path, "EURUSD", "1h", start, end)


# ── Venues on a cached broker schedule ───────────────────────────────────────


@pytest.mark.parametrize(
    ("start", "end"),
    [("2023-12-01", "2024-01-10"), ("2024-03-15", "2024-04-15")],
)
def test_metals_closure_on_a_broker_schedule(tmp_path, start, end):
    """The closure runs 17:00-17:00 New York, not midnight to midnight."""
    _cache_metals_schedule(tmp_path)
    _store(tmp_path, "XAUUSD", "1h", "metals", _bars(start, end, "1h", "us_holidays"))
    assert _passes(tmp_path, "XAUUSD", "1h", start, end)


def test_metals_daily_bars_do_not_owe_the_closure_days(tmp_path):
    start, end = "2023-12-18", "2024-01-06"
    _cache_metals_schedule(tmp_path)
    _store(tmp_path, "XAUUSD", "1d", "metals", _bars(start, end, "1d", "us_holidays"))
    assert _passes(tmp_path, "XAUUSD", "1d", start, end)


@pytest.mark.parametrize(
    "hole",
    [
        ("2023-12-25T22:00", "2023-12-26T22:00"),
        # The evening after Christmas, up to midnight in New York. The full
        # local day of the US-holiday tolerance must not hide it.
        ("2023-12-25T22:00", "2023-12-26T05:00"),
        ("2023-12-12T22:00", "2023-12-13T22:00"),
    ],
)
def test_metals_hole_is_still_refused_on_a_broker_schedule(tmp_path, hole):
    start, end = "2023-12-01", "2024-01-10"
    _cache_metals_schedule(tmp_path)
    _store(
        tmp_path, "XAUUSD", "1h", "metals", _bars(start, end, "1h", "us_holidays", (hole,))
    )
    assert not _passes(tmp_path, "XAUUSD", "1h", start, end)


@pytest.mark.parametrize(("missing", "accepted"), [(None, True), ("2024-12-24", False)])
def test_a_utc_venue_owes_every_day_the_closure_covers_only_partly(
    tmp_path, missing, accepted
):
    """Christmas 2024 is closed from 24 December 22:00 to 25 December 22:00 UTC.
    On a midnight-UTC schedule both days keep open hours and thus a daily bar."""
    start, end = "2024-12-16", "2024-12-28"
    _cache_utc_schedule(tmp_path)
    grid = pd.date_range(start, end, freq="1D", tz="UTC", inclusive="left")
    grid = grid[[t.weekday() < 5 and t.date().isoformat() != missing for t in grid]]
    _store(tmp_path, "XAUUSD", "1d", "metals", grid)
    assert _passes(tmp_path, "XAUUSD", "1d", start, end) is accepted


def test_a_one_minute_schedule_offset_does_not_keep_a_closed_day(tmp_path):
    """Published gold schedule: Sunday opens at 18:01, other days at 18:00, so
    the daily window ends one minute after trading resumes."""
    start, end = "2023-12-18", "2024-01-06"
    _cache_metals_schedule(tmp_path)
    path = tmp_path / "venue_calendars" / "ctrader" / "XAUUSD.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["schedule"][0]["start_second"] += 60
    path.write_text(json.dumps(payload), encoding="utf-8")
    _store(tmp_path, "XAUUSD", "1d", "metals", _bars(start, end, "1d", "us_holidays"))
    assert _passes(tmp_path, "XAUUSD", "1d", start, end)


@pytest.mark.parametrize("venue", ["fx-week", "broker-schedule"])
def test_a_bar_on_a_closed_day_has_no_daily_date(tmp_path, venue):
    """``daily_bar_date`` and ``daily_bar_dates`` name the same days."""
    calendar: venue_calendar.VenueCalendar = venue_calendar.FxHolidayCalendar("us_holidays")
    if venue == "broker-schedule":
        _cache_metals_schedule(tmp_path)
        schedule = venue_calendar.load_cached_calendar(
            data_dir=tmp_path, source="ctrader", symbol="XAUUSD"
        )
        assert isinstance(schedule, venue_calendar.BrokerScheduleCalendar)
        calendar = venue_calendar.ClosedVenueCalendar(
            schedule, venue_calendar.FxHolidayCalendar("us_holidays")
        )
    assert calendar.daily_bar_date(pd.Timestamp("2024-12-25T12:00", tz="UTC")) is None
    assert calendar.daily_bar_date(pd.Timestamp("2024-12-24T12:00", tz="UTC")) == date(2024, 12, 24)
    noons = pd.date_range("2024-12-02T12:00", "2025-01-10T12:00", freq="1D", tz="UTC")
    named = {day for noon in noons if (day := calendar.daily_bar_date(noon)) is not None}
    assert named == calendar.daily_bar_dates(
        pd.Timestamp("2024-12-02", tz="UTC"), pd.Timestamp("2025-01-11", tz="UTC")
    )


@pytest.mark.parametrize(
    ("symbol", "asset_class", "group"),
    [("EURUSD", "forex", "fx"), ("XAUUSD", "metals", "us_holidays")],
)
@pytest.mark.parametrize(
    ("missing", "accepted"),
    [
        # Away from closures: two trading days in a row, then three.
        (("2024-12-10", "2024-12-11"), True),
        (("2024-12-10", "2024-12-11", "2024-12-12"), False),
        # The same around Christmas, a Wednesday: the closure counts as neither.
        (("2024-12-24", "2024-12-26"), True),
        (("2024-12-24", "2024-12-26", "2024-12-27"), False),
        (("2024-12-23", "2024-12-24", "2024-12-26"), False),
    ],
)
def test_daily_limit_around_a_closure_equals_the_ordinary_one(
    tmp_path, symbol, asset_class, group, missing, accepted
):
    start, end = "2024-11-01", "2025-01-31"
    _cache_metals_schedule(tmp_path)
    stamps = _bars(start, end, "1d", group)
    days = {date.fromisoformat(day) for day in missing}
    kept = stamps[[stamp.date() not in days for stamp in stamps]]
    assert len(stamps) - len(kept) == len(missing)
    _store(tmp_path, symbol, "1d", asset_class, kept)
    assert _passes(tmp_path, symbol, "1d", start, end) is accepted


# ── Symbols without a closure list ───────────────────────────────────────────


def test_a_symbol_without_a_list_stays_strict(tmp_path):
    """Gas has a broker schedule but no closure list, so only the existing
    midnight-to-midnight tolerance applies and the segment is refused."""
    start, end = "2023-12-01", "2024-01-10"
    _cache_metals_schedule(tmp_path, "GASCMDUSD")
    _store(tmp_path, "GASCMDUSD", "1h", "energy", _bars(start, end, "1h", "us_holidays"))
    assert not _passes(tmp_path, "GASCMDUSD", "1h", start, end)


def test_crypto_gets_no_closure(tmp_path):
    start, end = "2023-12-20", "2024-01-10"
    grid = pd.date_range(start, "2024-01-11", freq="1h", tz="UTC", inclusive="left")
    closed = {date(2023, 12, 25), date(2024, 1, 1)}
    _store(
        tmp_path, "BTCUSD", "1h", "crypto",
        grid[[stamp.date() not in closed for stamp in grid]],
    )
    assert not _passes(tmp_path, "BTCUSD", "1h", start, end)


# ── Explicit session window ──────────────────────────────────────────────────


def test_session_window_does_not_owe_the_closure_days(tmp_path):
    start, end = "2023-12-01", "2024-01-31"
    _store(tmp_path, "EURUSD", "1h", "forex", _bars(start, end, "1h", "fx"))
    assert _passes(tmp_path, "EURUSD", "1h", start, end, session=("08:00", "16:00"))


@pytest.mark.parametrize("day", ["2023-12-26", "2024-01-10"])
def test_session_window_hole_is_still_refused(tmp_path, day):
    start, end = "2023-12-01", "2024-01-31"
    stamps = _bars(start, end, "1h", "fx", ((f"{day}T00:00", f"{day}T22:00"),))
    _store(tmp_path, "EURUSD", "1h", "forex", stamps)
    assert not _passes(tmp_path, "EURUSD", "1h", start, end, session=("08:00", "16:00"))


def test_session_open_during_the_closure_day_is_not_excused(tmp_path):
    """Trading resumes on 25 December at 22:00 UTC, inside this window, so the
    date as a whole is not closed and its missing bars count."""
    start, end = "2023-12-18", "2023-12-29"
    session = ("18:00", "24:00")
    stamps = _bars(start, end, "1h", "fx", (("2023-12-25T22:00", "2023-12-26T00:00"),))
    _store(tmp_path, "EURUSD", "1h", "forex", stamps)
    assert not _passes(tmp_path, "EURUSD", "1h", start, end, session=session)


# ── The optimizer itself ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("holes", "match"),
    [
        ((), "study reached"),
        # One midweek trading day: under three days, so only this gate sees it.
        ((("2024-01-09T22:00", "2024-01-10T22:00"),), "insufficient OHLCV coverage"),
    ],
)
def test_optimizer_starts_over_a_closure_but_not_over_a_hole(
    tmp_path, monkeypatch, holes, match
):
    start, end = "2023-12-01", "2024-01-31"
    _store(tmp_path, "EURUSD", "1h", "forex", _bars(start, end, "1h", "fx", holes))
    base = SimpleNamespace(
        meta=SimpleNamespace(
            engine="native",
            data={"symbols": ["EURUSD"], "timeframes": ["1h"], "data_dir": str(tmp_path)},
            backtest_start=start,
            backtest_end=end,
            parameters={},
            initial_capital=100_000.0,
        )
    )
    monkeypatch.setattr(optimizer, "_load_base_backtest", lambda _id: base)
    monkeypatch.setattr(optimizer, "_runtime_config_from_base_result", lambda _r: {})
    monkeypatch.setattr(
        optimizer, "_resolve_strategy_reference", lambda _r: ("s", tmp_path / "s.py", "s")
    )

    def _study(**_kwargs):
        raise RuntimeError("study reached")

    monkeypatch.setattr(optimizer.optuna, "create_study", _study)
    config = optimizer.OptimizationConfig(
        base_backtest_id="base",
        target_metric="sharpe",
        n_trials=1,
        train_split_pct=0.7,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
    )
    with pytest.raises((RuntimeError, ValueError), match=match):
        optimizer.run_optimization(config)


# ── The stored-file validator ────────────────────────────────────────────────


@pytest.mark.parametrize("timeframe", ["1h", "4h", "1d"])
@pytest.mark.parametrize(
    ("holes", "reported"),
    [((), 0), ((("2024-12-25T22:00", "2024-12-26T22:00"),), 1)],
)
def test_validator_reports_a_hole_but_not_a_closure(tmp_path, timeframe, holes, reported):
    """Christmas 2024 is a Wednesday: no weekend hides the closure. A daily
    gap is only looked at from three days on, so 1d reports nothing."""
    stamps = _bars("2024-12-16", "2025-01-10", timeframe, "fx", holes)
    _store(tmp_path, "EURUSD", timeframe, "forex", stamps)
    result = validate_parquet(
        ohlcv_store.data_path(tmp_path, "dukascopy", "EURUSD", timeframe),
        ohlcv_root=tmp_path / "ohlcv",
    )
    assert len(result.gaps) == (0 if timeframe == "1d" else reported)


@pytest.mark.parametrize(("symbol", "gaps"), [("XAUUSD", 0), ("GASCMDUSD", 1)])
def test_validator_daily_closure_needs_a_list(tmp_path, symbol, gaps):
    """Good Friday 2024 beside its weekend, on daily bars."""
    stamps = _bars("2024-03-18", "2024-04-12", "1d", "us_holidays")
    asset_class = "metals" if symbol == "XAUUSD" else "energy"
    _store(tmp_path, symbol, "1d", asset_class, stamps)
    result = validate_parquet(
        ohlcv_store.data_path(tmp_path, "dukascopy", symbol, "1d"),
        ohlcv_root=tmp_path / "ohlcv",
    )
    assert len(result.gaps) == gaps


def test_validator_resolves_the_calendar_only_for_a_reportable_gap(tmp_path, monkeypatch):
    """A full run covers 20,000 files; one store scan per file cost hours."""
    full = _bars("2024-06-03", "2024-06-07", "1h", "fx")
    holed = full[(full.day != 5)]
    for symbol in ("EURUSD", "GBPUSD"):
        _store(tmp_path, symbol, "1h", "forex", full)
    for symbol in ("USDJPY", "USDCHF"):
        _store(tmp_path, symbol, "1h", "forex", holed)

    looked_up: list[str] = []
    resolve = validate.entry_closure_calendar
    monkeypatch.setattr(
        validate,
        "entry_closure_calendar",
        lambda entry: looked_up.append(entry.symbol) or resolve(entry),
    )
    scans: list[str] = []
    # Listings of the whole store and of one symbol both go through this one.
    scan = ohlcv_store._dataset_entries_of_symbols
    monkeypatch.setattr(
        ohlcv_store,
        "_dataset_entries_of_symbols",
        lambda root, source, wanted: scans.append(source) or scan(root, source, wanted),
    )

    results = {result.symbol: result for result in validate.validate_all(tmp_path)}

    assert sorted(looked_up) == ["USDCHF", "USDJPY"]
    assert len(results["USDJPY"].gaps) == 1
    assert len(results["EURUSD"].gaps) == 0
    assert scans == ["dukascopy"]  # the one listing validate_all starts from


def test_good_friday_is_computed_once_per_year(monkeypatch):
    """The validator asks for closure dates once per gap, over ever new ranges."""
    asked: list[int] = []
    rule = venue_calendar.GoodFriday

    def _dates(start, end):
        asked.append(start.year)
        return rule.dates(start, end)

    monkeypatch.setattr(venue_calendar, "GoodFriday", SimpleNamespace(dates=_dates))
    for first in range(1, 29):
        venue_calendar.fx_week_closure_dates(
            date(1987, 3, first), date(1987, 4, 30), "us_holidays"
        )
    assert sorted(asked) == [1986, 1987, 1988]
