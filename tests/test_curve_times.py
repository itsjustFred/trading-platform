"""``curve_times`` returns what ``pd.to_datetime(times, utc=True, …)`` returns."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from runner import curve_times as module
from runner import daily_equity, stats
from runner.curve_times import curve_times
from shared.models import EquityPoint

ENGINE = "2026-04-06T13:30:00+00:00"
#: Each one alone, and once among engine timestamps.
OTHER_SHAPES = [
    "2026-04-06T13:30:00Z", "2026-04-06T13:30:00", "2026-04-06 13:30:00+00:00", "2026-04-06",
    "2026-04-06T13:30:00.000001+00:00", "2026-04-06T13:30:00+02:00", "2026-04-06T13:30:00-00:00",
    "2026-13-06T13:30:00+00:00", "2026-02-29T13:30:00+00:00", "2026-04-06T24:00:00+00:00",
    "2026-04-06T13:60:00+00:00", "2026-04-06T13:30:60+00:00", "0000-04-06T13:30:00+00:00",
    "0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00", "2024-02-29T23:59:59+00:00",
    "+026-04-06T13:30:00+00:00", "2026-04-06T13:30:0٣+00:00", "2026-04-06T13:30:00+00:0\x00",
    "2026-04-06t13:30:00+00:00", "", "x" * 25, "NaT", None, 5, 1.5, float("nan"),
    datetime(2026, 4, 6, tzinfo=timezone.utc), pd.Timestamp("2026-04-06", tz="UTC"),
]


def _outcome(call):
    try:
        return call()
    except Exception as error:  # except-kind: the error type and text are the outcome compared
        return type(error), str(error)


def _assert_same(times, **kwargs):
    expected = _outcome(lambda: pd.DatetimeIndex(pd.to_datetime(times, utc=True, **kwargs)))
    actual = _outcome(lambda: curve_times(times, **kwargs))
    if isinstance(expected, tuple):
        assert actual == expected
    else:
        pd.testing.assert_index_equal(actual, expected, exact=True)
        assert actual.dtype == expected.dtype
        assert actual.freq == expected.freq


@pytest.mark.parametrize("errors", ["raise", "coerce"])
@pytest.mark.parametrize("format", ["ISO8601", "mixed"])
@pytest.mark.parametrize("other", OTHER_SHAPES, ids=repr)
def test_every_shape_gives_what_pandas_gives(other, format, errors):
    for times in ([other], [ENGINE, other], [other, ENGINE], [ENGINE, other, ENGINE]):
        _assert_same(times, format=format, errors=errors)


@pytest.mark.parametrize("format", ["ISO8601", "mixed"])
def test_engine_timestamps_are_read_in_one_step(format, monkeypatch):
    rng = random.Random(4)
    start = datetime(1700, 1, 1, tzinfo=timezone.utc)
    times = [(start + timedelta(seconds=rng.randrange(2 * 10**10))).isoformat() for _ in range(3000)]
    expected = pd.to_datetime(times, utc=True, format=format)

    def refuse(*args, **kwargs):
        raise AssertionError("pandas parsed the strings")

    monkeypatch.setattr(module.pd, "to_datetime", refuse)
    pd.testing.assert_index_equal(curve_times(times, format=format), expected, exact=True)


@pytest.mark.parametrize("format", ["ISO8601", "mixed"])
def test_no_timestamps(format):
    _assert_same([], format=format)


def test_out_of_order_points_are_still_sorted_stably():
    clock = ["2026-04-06T13:32:00+00:00", ENGINE, "2026-04-06T13:31:00+00:00", ENGINE]
    curve = [EquityPoint(time=time, equity=float(i)) for i, time in enumerate(clock)]
    assert [p.equity for p in stats._equity_curve_in_time_order(curve)] == [1.0, 3.0, 2.0, 0.0]
    assert [p.equity for p in stats._equity_curve_in_time_order(curve[1:3])] == [1.0, 2.0]


def test_a_curve_in_reverse_order_is_sorted():
    """Ordered the wrong way round is not ordered: ruin must be first in time."""
    curve = [
        EquityPoint(time=f"2026-04-06T13:3{minute}:00+00:00", equity=equity)
        for minute, equity in ((3, 120.0), (2, 0.0), (1, 90.0), (0, 100.0))
    ]
    ordered = stats._equity_curve_in_time_order(curve)
    assert [p.equity for p in ordered] == [100.0, 90.0, 0.0, 120.0]
    kept, ruined, when = stats._truncate_at_ruin(curve)
    assert [p.equity for p in kept] == [100.0, 90.0, 0.0]
    assert (ruined, when) == (True, "2026-04-06T13:32:00+00:00")


def test_stats_and_daily_curve_do_not_parse_an_engine_curve_with_pandas(monkeypatch):
    begin = datetime(2026, 4, 6, tzinfo=timezone.utc)
    curve = [
        EquityPoint(time=(begin + timedelta(minutes=i)).isoformat(), equity=100.0 + i % 7)
        for i in range(500)
    ]
    original, sizes = pd.to_datetime, []

    def record(value, *args, **kwargs):
        sizes.append(len(value) if isinstance(value, list) else 1)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(pd, "to_datetime", record)
    stats._truncate_at_ruin(curve)
    stats._duplicate_timestamp_count(curve)
    stats._daily_returns_series_from_equity_curve(curve)
    assert daily_equity._engine_curve_rejection(curve, curve, [], []) is None
    daily_equity._curve_frequency(curve)
    assert max(sizes, default=0) <= 1


def _closed(number: int, *exit_times) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"t{number:03d}",
        exits=list(exit_times),
        last_exit_time=exit_times[-1] if exit_times else None,
        pnl=random.Random(number).uniform(-900.0, 900.0),
    )


def _drawdown_parsing_every_exit(trades, capital):
    """The definition: net PnL replayed by (parsed exit time, id), exit-less trades last."""
    def key(trade):
        if not trade.exits:
            return pd.Timestamp.max.tz_localize("UTC"), trade.id
        parsed = pd.to_datetime(trade.last_exit_time, utc=True, format="mixed", errors="coerce")
        return parsed, trade.id

    balances = [capital]
    for trade in sorted(trades, key=key):
        balances.append(balances[-1] + trade.pnl)
    return round(-stats._max_drawdown_pct_manual(balances), 6)


def _exits(count: int) -> list[str]:
    """Shuffled, across several years, every time shared by two trades."""
    start = datetime(2019, 12, 30, 23, 58, tzinfo=timezone.utc)
    times = [(start + timedelta(hours=37 * (i // 2))).isoformat() for i in range(count)]
    random.Random(8).shuffle(times)
    return times


@pytest.mark.parametrize("odd", [None, *OTHER_SHAPES[:16], ()], ids=repr)
def test_realized_drawdown_replays_exits_in_time_order(odd, monkeypatch):
    monkeypatch.setattr(stats, "net_trade_pnl", lambda trade: trade.pnl)
    trades = [_closed(i, "2030-01-01T00:00:00+00:00", time) for i, time in enumerate(_exits(300))]
    if odd is not None:
        trades.insert(150, _closed(999, *([odd] if odd else [])))
    expected = _drawdown_parsing_every_exit(trades, 10_000.0)
    assert stats._realized_max_drawdown_pct(trades, 10_000.0) == expected


def test_realized_drawdown_does_not_parse_engine_exits(monkeypatch):
    monkeypatch.setattr(stats, "net_trade_pnl", lambda trade: trade.pnl)
    trades = [_closed(i, time) for i, time in enumerate(_exits(300))]
    expected = _drawdown_parsing_every_exit(trades, 10_000.0)
    ascending = [_closed(i, f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00") for i in range(300)]
    in_list_order = _drawdown_parsing_every_exit(ascending, 10_000.0)
    assert expected != in_list_order  # the order matters for these trades

    def refuse(*args, **kwargs):
        raise AssertionError("pandas parsed an exit time")

    monkeypatch.setattr(pd, "to_datetime", refuse)
    assert stats._realized_max_drawdown_pct(trades, 10_000.0) == expected
