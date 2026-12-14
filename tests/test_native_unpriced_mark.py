"""An open position on an unpriced bar keeps the last valid close as its mark (#704).

``docs/cross-engine-backtest-contract.md`` §4b: "a NaN close is not an
observation: the last valid close stays the mark". The native engine marked
the open position at ``bar_price(row, "close")`` on every bar, so an
all-NaN bar (the missing-bar convention) recorded a NaN equity point, which
poisoned Sharpe, drawdown and the daily equity curve, and the breaker's
pre-entry mark read NaN too.

Every test drives the engine end to end on a hand-built frame, entering on
bar 1 (signal on bar 0, next-bar-open model) and holding the position
through the unpriced bar to the end-of-data close.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engines.base import BacktestConfig
from tests.helpers import with_zero_fees

NAN = float("nan")
SPREAD = 0.5

# Bar 0 carries the signal, bar 1 the entry fill (open 100), bars 2.. mark it.
# Close path 100 -> 102 -> 104 -> 103 -> 106: every bar moves, so a carried
# mark is distinguishable from a fresh one.
BARS = [
    (100.0, 100.5, 99.5, 100.0),
    (100.0, 101.0, 99.5, 101.0),
    (101.0, 102.5, 100.5, 102.0),
    (102.0, 104.5, 101.5, 104.0),
    (104.0, 104.5, 102.5, 103.0),
    (103.0, 106.5, 102.5, 106.0),
]
UNPRICED = 3  # the bar blanked in most tests


def _frame(
    *, two_sided: bool = False, bars: list[tuple[float, float, float, float]] = BARS
) -> pd.DataFrame:
    data: dict[str, Any] = {
        "timestamp": pd.date_range("2024-01-01", periods=len(bars), freq="h", tz="UTC"),
        "open": [b[0] for b in bars],
        "high": [b[1] for b in bars],
        "low": [b[2] for b in bars],
        "close": [b[3] for b in bars],
        "volume": [1000.0] * len(bars),
    }
    if two_sided:
        for index, name in enumerate(("open", "high", "low", "close")):
            data[f"ask_{name}"] = [b[index] + SPREAD for b in bars]
    return pd.DataFrame(data)


def _blank(frame: pd.DataFrame, index: int, columns: tuple[str, ...]) -> pd.DataFrame:
    out = frame.copy()
    for column in columns:
        out.loc[index, column] = NAN
    return out


def _config(**overrides: Any) -> BacktestConfig:
    payload: dict[str, Any] = {
        "strategy_name": "unpriced_mark",
        "symbols": ["EURUSD"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {},
    }
    payload.update(overrides)
    return BacktestConfig(**with_zero_fees(payload))


def _strategy(direction: str, n: int, *, stop: float | None = None):
    def generate(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series([False] * n, index=df.index)
        exits = pd.Series([False] * n, index=df.index)
        entries.iloc[0] = True
        indicators: dict[str, Any] = {
            "direction": pd.Series([direction] + [None] * (n - 1), dtype=object)
        }
        if stop is not None:
            indicators["stop_loss"] = pd.Series([stop] + [NAN] * (n - 1))
        return entries, exits, indicators, []

    return generate


def _run(
    frame: pd.DataFrame,
    direction: str,
    *,
    intrabar: pd.DataFrame | None = None,
    with_stop: bool = False,
    **cfg: Any,
):
    engine = TradeEngine(_config(**cfg), symbol="EURUSD", intrabar_data=intrabar)
    stop = (95.0 if direction == "LONG" else 108.0) if with_stop else None
    return engine.run(frame, _strategy(direction, len(frame), stop=stop))


def _equities(result) -> list[float]:
    return [point.equity for point in result.equity_curve]


def _assert_clean_carry(result, index: int = UNPRICED) -> list[float]:
    """No NaN anywhere, and the bar at ``index`` carries the bar before it."""
    curve = _equities(result)
    # One point per bar, plus the end-of-data close's re-mark of the last bar.
    assert len(curve) == len(BARS) + 1
    assert all(math.isfinite(value) for value in curve), curve
    assert curve[index] == curve[index - 1], curve
    # The carry is not vacuous: the neighbouring marks moved.
    assert curve[index - 1] != curve[index - 2], curve
    return curve


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_all_nan_bar_carries_the_previous_mark(direction: str) -> None:
    frame = _blank(_frame(), UNPRICED, ("open", "high", "low", "close"))
    result = _run(frame, direction)

    curve = _assert_clean_carry(result)
    # Recovery: the next priced bar marks fresh again, off the carried one.
    assert curve[UNPRICED + 1] != curve[UNPRICED]
    (trade,) = result.trades
    assert math.isfinite(trade.pnl)
    # The last point is the realised result of the end-of-data close.
    assert curve[-1] == pytest.approx(100_000.0 + trade.pnl)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_nan_close_alone_carries_the_previous_mark(direction: str) -> None:
    frame = _blank(_frame(), UNPRICED, ("close",))
    _assert_clean_carry(_run(frame, direction))


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_nan_high_low_only_keeps_the_priced_close_mark(direction: str) -> None:
    """A priced close is an observation even when high/low are missing."""
    frame = _blank(_frame(), UNPRICED, ("high", "low"))
    clean = _equities(_run(_frame(), direction))
    gapped = _equities(_run(frame, direction))
    assert all(math.isfinite(value) for value in gapped)
    assert gapped == clean


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_two_sided_frame_with_only_the_bid_side_unpriced(direction: str) -> None:
    """Bid close NaN, ask side fully priced: the mark is the bid close."""
    frame = _blank(_frame(two_sided=True), UNPRICED, ("open", "high", "low", "close"))
    _assert_clean_carry(_run(frame, direction))


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_two_sided_frame_with_only_the_ask_side_unpriced(direction: str) -> None:
    """Ask side NaN, bid priced: the bid close still marks, nothing is NaN."""
    clean = _equities(_run(_frame(two_sided=True), direction))
    frame = _blank(
        _frame(two_sided=True),
        UNPRICED,
        ("ask_open", "ask_high", "ask_low", "ask_close"),
    )
    gapped = _equities(_run(frame, direction))
    assert all(math.isfinite(value) for value in gapped), gapped
    assert gapped == clean


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_two_sided_frame_with_every_cell_unpriced(direction: str) -> None:
    columns = tuple(
        f"{prefix}{name}"
        for prefix in ("", "ask_")
        for name in ("open", "high", "low", "close")
    )
    frame = _blank(_frame(two_sided=True), UNPRICED, columns)
    _assert_clean_carry(_run(frame, direction))


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_intrabar_frame_with_an_unpriced_bar(direction: str) -> None:
    """With sub-bar data and a stop resting, an unpriced bar still carries."""
    frame = _blank(_frame(), UNPRICED, ("open", "high", "low", "close"))
    sub_rows = [
        {
            "timestamp": bar["timestamp"] + pd.Timedelta(minutes=15 * step),
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "volume": 250.0,
        }
        for _, bar in _frame().iterrows()
        for step in range(4)
    ]
    intrabar = pd.DataFrame(sub_rows)
    result = _run(
        frame,
        direction,
        intrabar=intrabar,
        modeling_resolution="15m",
        with_stop=True,
    )
    _assert_clean_carry(result)


def test_two_consecutive_unpriced_bars_keep_carrying() -> None:
    frame = _blank(_frame(), 2, ("open", "high", "low", "close"))
    frame = _blank(frame, 3, ("open", "high", "low", "close"))
    curve = _equities(_run(frame, "LONG"))
    assert all(math.isfinite(value) for value in curve), curve
    assert curve[2] == curve[3] == curve[1]


def test_the_curve_stays_finite_on_an_all_nan_bar() -> None:
    frame = _blank(_frame(), UNPRICED, ("open", "high", "low", "close"))
    result = _run(frame, "LONG")
    assert all(
        math.isfinite(point.equity) for point in result.equity_curve
    )


def test_a_nan_close_on_the_entry_bar_carries_the_close_from_before_entry() -> None:
    """#713 verify: the last valid close is tracked on every bar, flat or
    not, as ``build_mark_to_market_curve``'s ffill does. The position opens
    at 100 on bar 1, whose close is NaN. Its mark is bar 0's close of 99,
    seen while the book was still flat. It is not the entry price, which is
    the fallback only when no close has been seen at all."""
    bars = [(100.0, 100.5, 98.5, 99.0), *BARS[1:]]
    frame = _blank(_frame(bars=bars), 1, ("close",))
    curve = _equities(_run(frame, "LONG"))
    assert all(math.isfinite(value) for value in curve), curve
    assert curve[1] < 100_000.0, curve


def _engine_with_position(direction: str = "LONG") -> TradeEngine:
    from runner.engine import Position

    engine = TradeEngine(_config(), symbol="EURUSD")
    engine.positions = [
        Position(
            symbol="EURUSD",
            direction=direction,
            entry_index=0,
            entry_time="2024-01-01T00:00:00+00:00",
            entry_price=100.0,
            order_type="market",
            quantity=10.0,
            remaining_qty=10.0,
            stop_loss=None,
            take_profit_levels=[],
            exits=[],
            mae=0.0,
            mfe=0.0,
            meta={},
        )
    ]
    return engine


def _row(close: float, ts: str = "2024-01-01T01:00:00+00:00") -> pd.Series:
    return pd.Series(
        {
            "timestamp": pd.Timestamp(ts),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
        }
    )


@pytest.mark.parametrize(
    "direction, expected", [("LONG", 100_000.0 + 20.0), ("SHORT", 100_000.0 - 20.0)]
)
def test_breaker_pre_entry_mark_shares_the_carried_mark(
    direction: str, expected: float
) -> None:
    """``_mark_to_market_equity`` and ``_update_equity`` read ONE mark."""
    engine = _engine_with_position(direction)
    engine._update_equity(_row(102.0), 0)
    assert engine.equity == pytest.approx(expected)

    unpriced = _row(NAN, "2024-01-01T02:00:00+00:00")
    assert engine._mark_to_market_equity(unpriced) == pytest.approx(expected)
    engine._update_equity(unpriced, 1)
    assert engine.equity == pytest.approx(expected)
    assert [p.equity for p in engine.equity_curve] == pytest.approx([expected, expected])


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_no_valid_close_yet_marks_the_position_at_entry(direction: str) -> None:
    """Nothing to carry: unrealized is zero (what ``build_mark_to_market_curve``
    does), never NaN."""
    engine = _engine_with_position(direction)
    unpriced = _row(NAN)
    engine._update_equity(unpriced, 0)
    assert engine.equity == 100_000.0
    assert engine._mark_to_market_equity(unpriced) == 100_000.0
    assert np.isfinite(engine.equity_curve[0].equity)


def test_pd_na_close_is_unpriced_too() -> None:
    engine = _engine_with_position("LONG")
    engine._update_equity(_row(102.0), 0)
    engine._update_equity(_row(pd.NA, "2024-01-01T02:00:00+00:00"), 1)
    assert [p.equity for p in engine.equity_curve] == pytest.approx([100_020.0] * 2)
