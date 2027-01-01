"""The mark-to-market curve parses and formats its times in batches.

Every case spells out the expected points, so a batch that shifts, drops or
re-spells one fails here.
"""

from __future__ import annotations

import pandas as pd
import pytest

from runner.engines import mtm_equity
from runner.engines.mtm_equity import build_mark_to_market_curve
from shared.models import Trade, TradeExit

DAY = "2026-03-02T"
UTC = "+00:00"


def _closes(times: list[str], values: list[float]) -> dict[str, pd.Series]:
    index = pd.DatetimeIndex(pd.to_datetime(times, utc=True, format="mixed"))
    return {"X": pd.Series(values, index=index, dtype=float)}


def _long(trade_id: int, entry: str, price: float, exits: list[tuple[str, float]]) -> Trade:
    legs = [
        TradeExit(time=time, price=leg, quantity=1.0, pnl=leg - price, reason="signal")
        for time, leg in exits
    ]
    pnl = sum(leg.pnl for leg in legs)
    return Trade(
        id=trade_id, symbol="X", direction="LONG", entry_time=entry, entry_price=price,
        quantity=float(len(legs)), exits=legs, pnl=pnl, fees=0.0, net_pnl=pnl,
    )


def _points(trades, closes, start) -> list[tuple[str, float]]:
    curve, unmarked = build_mark_to_market_curve(
        trades, closes, 100.0, start_time=start, thin=False
    )
    assert unmarked == []
    return [(point.time, point.equity) for point in curve]


def test_each_trade_keeps_its_own_exit_times():
    """Trades with one, two and no exit legs share one parsed batch."""
    minutes = [f"{DAY}10:0{m}:00{UTC}" for m in range(6)]
    trades = [
        _long(1, minutes[0], 10.0, [(minutes[1], 11.0)]),
        _long(2, minutes[1], 11.0, [(minutes[2], 13.0), (minutes[4], 15.0)]),
        Trade(
            id=3, symbol="X", direction="LONG", entry_time=minutes[5], entry_price=15.0,
            quantity=1.0, exits=[], pnl=2.0, fees=0.0, net_pnl=2.0,
        ),
    ]
    closes = _closes(minutes, [10.0, 11.0, 13.0, 14.0, 15.0, 15.0])

    assert _points(trades, closes, f"{DAY}09:00:00{UTC}") == [
        (f"{DAY}09:00:00{UTC}", 100.0),
        (minutes[0], 100.0),
        (minutes[1], 101.0),
        (minutes[2], 105.0),
        (minutes[3], 106.0),
        (minutes[4], 107.0),
        (minutes[5], 109.0),
    ]


def test_times_in_other_spellings_land_on_the_same_bar():
    bars = [f"{DAY}10:00:00{UTC}", f"{DAY}10:01:00{UTC}", f"{DAY}10:02:00{UTC}"]
    trade = _long(1, "2026-03-02 11:00:00+01:00", 10.0, [("2026-03-02T10:02:00Z", 12.0)])

    assert _points([trade], _closes(bars, [10.0, 11.0, 12.0]), bars[0]) == [
        (bars[0], 100.0), (bars[1], 101.0), (bars[2], 102.0),
    ]


@pytest.mark.parametrize("fraction", ["", ".250000", ".000001"])
def test_point_times_are_spelled_like_isoformat(fraction):
    """One sub-second time changes only its own spelling."""
    bars = [f"{DAY}10:00:00{UTC}", f"{DAY}10:01:00{fraction}{UTC}", f"{DAY}10:02:00{UTC}"]

    points = _points([], _closes(bars, [1.0, 1.0, 1.0]), f"{DAY}09:00:00{UTC}")

    assert [time for time, _ in points[1:]] == bars
    assert [time for time, _ in points[1:]] == [pd.Timestamp(b).isoformat() for b in bars]


def test_nanoseconds_are_not_cut_off():
    index = pd.DatetimeIndex([pd.Timestamp("2026-03-02T10:00:00.000000001Z")])
    assert mtm_equity._iso_times(index) == ["2026-03-02T10:00:00.000000001+00:00"]


def test_observation_at_the_start_replaces_the_opening_point():
    """A loss on the very first instant is the first point, in the given spelling."""
    start = "2026-03-02 10:00:00Z"
    trade = _long(1, f"{DAY}10:00:00{UTC}", 10.0, [(f"{DAY}10:00:00{UTC}", 7.0)])

    assert _points([trade], _closes([f"{DAY}10:00:00{UTC}"], [7.0]), start) == [(start, 97.0)]


def test_times_of_a_run_are_parsed_in_one_batch(monkeypatch):
    calls = []
    parse = mtm_equity._to_utc
    monkeypatch.setattr(mtm_equity, "_to_utc", lambda v: calls.append(len(v)) or parse(v))
    minutes = [f"{DAY}10:0{m}:00{UTC}" for m in range(9)]
    trades = [_long(i, minutes[i], 10.0, [(minutes[i + 1], 11.0)]) for i in range(8)]

    build_mark_to_market_curve(trades, _closes(minutes, [10.0] * 9), 100.0, start_time=minutes[0])

    assert calls == [16]


def test_points_are_rounded_to_cents():
    bars = [f"{DAY}10:00:00{UTC}", f"{DAY}10:01:00{UTC}", f"{DAY}10:02:00{UTC}"]
    trade = _long(1, bars[0], 10.0, [(bars[2], 10.12345)])

    points = _points([trade], _closes(bars, [10.0, 10.03789, 10.12345]), bars[0])

    assert [equity for _, equity in points] == [100.0, 100.04, 100.12]
