"""The matcher only compares trades whose entries can match, with the same result."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from shared.models import Trade, TradeExit
from validation.comparison import matcher
from validation.comparison.matcher import TradeMatcher

START = datetime(2024, 1, 1, tzinfo=timezone.utc)


def _trades(rng: np.random.Generator, count: int, span_seconds: int) -> list[Trade]:
    trades = []
    for number in range(count):
        entry = START + timedelta(seconds=int(rng.integers(0, span_seconds)))
        if rng.random() < 0.2:
            entry += timedelta(microseconds=int(rng.choice([1, 999_999])))
        leave = entry + timedelta(seconds=int(rng.integers(0, 4)))
        zone = timezone(timedelta(hours=int(rng.integers(-5, 6))))
        prices = [100.0, 101.0, rng.normal(100, 1), float("nan")]
        price = float(rng.choice(prices, p=[0.4, 0.3, 0.28, 0.02]))
        trades.append(
            Trade(
                id=number,
                symbol=str(rng.choice(["A", "B"])),
                direction=str(rng.choice(["LONG", "SHORT"])),
                entry_time=entry.astimezone(zone).isoformat(),
                entry_price=price,
                quantity=float(rng.integers(1, 3)),
                exits=[]
                if rng.random() < 0.1
                else [TradeExit(time=leave.isoformat(), price=price, quantity=1.0, reason="x")],
                pnl=0.0,
            )
        )
    return trades


def _all_pairs(refs: list[Trade], acts: list[Trade], tolerance: int, match_symbol: bool) -> dict:
    """What the matcher did before: look at every reference with every actual."""
    ref_data, act_data = (
        [
            {
                "trade": t,
                "entry": matcher.parse_utc_timestamp(t.entry_time),
                "exit": matcher._exit_timestamp(t),
            }
            for t in side
        ]
        for side in (refs, acts)
    )
    ref_data.sort(key=matcher._canonical_key)
    act_data.sort(key=matcher._canonical_key)
    feasible = []
    for r, ref in enumerate(ref_data):
        for a, act in enumerate(act_data):
            if ref["trade"].direction != act["trade"].direction:
                continue
            if match_symbol and ref["trade"].symbol != act["trade"].symbol:
                continue
            if ref["exit"] is None or act["exit"] is None:
                continue
            if any(
                abs((ref[side] - act[side]).total_seconds()) > tolerance
                for side in ("entry", "exit")
            ):
                continue
            cost = matcher._match_cost(ref, act, tolerance)
            if np.isfinite(cost):
                feasible.append((r, a, cost))
    pairs = matcher._solve_assignment(len(refs), len(acts), feasible)
    return {ref_data[r]["trade"].id: act_data[a]["trade"].id for r, a in pairs.items()}


@pytest.mark.parametrize("match_symbol", [True, False])
@pytest.mark.parametrize("tolerance", [0, 1, 5, 60, 10**15])
def test_same_pairs_as_comparing_everything(tolerance: int, match_symbol: bool) -> None:
    rng = np.random.default_rng(tolerance % 1000)
    span = min(300, 10 + 4 * tolerance)
    matched = 0
    # Equal to the microsecond is rare, so that case needs more lists to say anything.
    for _ in range(100 if tolerance == 0 else 25):
        refs = _trades(rng, int(rng.integers(0, 40)), span)
        acts = _trades(rng, int(rng.integers(0, 40)), span)
        result = TradeMatcher.match(
            refs, acts, time_tolerance_seconds=tolerance, match_symbol=match_symbol
        )
        pairs = {ref.id: act.id for ref, act, _key in result.matched}
        assert pairs == _all_pairs(refs, acts, tolerance, match_symbol)
        assert {t.id for t in result.missing} == {t.id for t in refs} - set(pairs)
        assert {t.id for t in result.extra} == {t.id for t in acts} - set(pairs.values())
        matched += len(pairs)
    assert matched > 50


@pytest.mark.parametrize("side", [-1, 1])
@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        (timedelta(seconds=5), 1),
        (timedelta(seconds=5, microseconds=1), 0),
        (timedelta(seconds=7), 0),
    ],
)
def test_the_window_ends_exactly_at_the_tolerance(
    side: int, offset: timedelta, expected: int
) -> None:
    def trade(entry: datetime) -> Trade:
        leave = TradeExit(time=(START + timedelta(minutes=5)).isoformat(), price=1.0, quantity=1.0)
        return Trade(
            id=1,
            symbol="A",
            direction="LONG",
            entry_time=entry.isoformat(),
            entry_price=1.0,
            quantity=1.0,
            exits=[leave],
            pnl=0.0,
        )

    result = TradeMatcher.match(
        [trade(START)], [trade(START + side * offset)], time_tolerance_seconds=5
    )
    assert len(result.matched) == expected
    assert len(result.missing) == len(result.extra) == 1 - expected


def test_trades_are_ordered_by_entry_time_first() -> None:
    # The entry window is a slice of the canonical order, so nothing may come before it.
    trades = _trades(np.random.default_rng(3), 60, 300)
    keys = [
        matcher._canonical_key(
            {
                "trade": trade,
                "entry": matcher.parse_utc_timestamp(trade.entry_time),
                "exit": matcher._exit_timestamp(trade),
            }
        )
        for trade in trades
    ]
    entries = [key[0] for key in sorted(keys)]
    assert entries == sorted(matcher.parse_utc_timestamp(trade.entry_time) for trade in trades)


def test_far_away_trades_are_not_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    trades = [
        Trade(
            id=n,
            symbol="A",
            direction="LONG",
            entry_time=(START + timedelta(hours=n)).isoformat(),
            entry_price=1.0,
            quantity=1.0,
            exits=[
                TradeExit(
                    time=(START + timedelta(hours=n, minutes=5)).isoformat(),
                    price=1.0,
                    quantity=1.0,
                    reason="x",
                )
            ],
            pnl=0.0,
        )
        for n in range(300)
    ]
    compared = 0
    real = matcher._time_diff_seconds

    def counted(a: datetime, b: datetime) -> float:
        nonlocal compared
        compared += 1
        return real(a, b)

    monkeypatch.setattr(matcher, "_time_diff_seconds", counted)
    result = TradeMatcher.match(trades, trades, time_tolerance_seconds=60)
    assert len(result.matched) == 300
    assert compared <= 3 * 300
