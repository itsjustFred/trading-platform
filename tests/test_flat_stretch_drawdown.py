"""A long stretch without a position must not cost the per-bar drawdown (#960).

The engine drops bars that carry no information: no open position, equity unchanged at its peak.
The daily aggregation read such a gap as missing data once it was longer than four days, replaced
the curve with daily closes, and an intraday drawdown disappeared from the stats.
"""

from __future__ import annotations

import pandas as pd
import pytest

from runner.daily_equity import attach_daily_equity
from runner.engines.mtm_equity import build_mark_to_market_curve
from runner.stats import compute_stats_for_result
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit

CAPITAL = 100_000.0
START, END = "2025-01-01", "2025-02-28"
BARS = pd.date_range(START, "2025-02-28 23:00", freq="1h", tz="UTC")
REJECTED = "engine_curve_rejected"


def _trade(number: int, entry: pd.Timestamp, exit_: pd.Timestamp, price: float = 101.0) -> Trade:
    pnl = (price - 100.0) * 1000.0
    return Trade(
        id=number,
        symbol="AAA",
        direction="LONG",
        entry_time=entry.isoformat(),
        entry_price=100.0,
        quantity=1000.0,
        exits=[TradeExit(time=exit_.isoformat(), price=price, quantity=1000.0, pnl=pnl)],
        pnl=pnl,
        net_pnl=pnl,
    )


def _run(entry_days: list[int], *, thin: bool = True, bars: pd.DatetimeIndex = BARS):
    """One trade of ten hours per entry day; the first one falls 30 % and recovers."""
    closes = pd.Series(100.0, index=BARS)
    trades = []
    for number, day in enumerate(entry_days, start=1):
        entry = BARS[0] + pd.Timedelta(days=day, hours=2)
        trades.append(_trade(number, entry, entry + pd.Timedelta(hours=10)))
    crash = pd.Timestamp(trades[0].entry_time) + pd.Timedelta(hours=4)
    closes[crash] = 70.0
    curve, _ = build_mark_to_market_curve(
        trades, {"AAA": closes.reindex(bars)}, CAPITAL, start_time=BARS[0].isoformat(), thin=thin
    )
    return BacktestResult(
        meta=BacktestMeta(
            id="flat",
            created_at="2025-03-01T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            initial_capital=CAPITAL,
            backtest_start=START,
            backtest_end=END,
        ),
        trades=trades,
        equity_curve=curve,
        stats={},
    )


def _stats(result: BacktestResult, start: str = START, end: str = END) -> dict:
    attach_daily_equity(result, start=start, end=end)
    return compute_stats_for_result(result)


def _assert_same_ratios(stats: dict, reference: dict) -> None:
    for key in ("max_drawdown_pct", "calmar_ratio"):
        assert stats[key] == pytest.approx(reference[key]), key
    # Not exact: a first day thinned to one point has no return, whatever the length of the stretch.
    assert stats["sharpe_ratio"] == pytest.approx(reference["sharpe_ratio"], rel=0.03)


@pytest.mark.parametrize(
    "entry_days",
    [
        pytest.param(list(range(3, 58, 2)), id="short-lead-in"),
        pytest.param(list(range(8, 58, 2)), id="long-lead-in"),
        pytest.param([1, 3, 5, 20, 22, 24], id="long-stretch-between-trades"),
        pytest.param([2], id="one-trade-in-two-months"),
        pytest.param([56], id="almost-only-lead-in"),
    ],
)
def test_a_flat_stretch_keeps_the_per_bar_drawdown(entry_days):
    thinned, full = _run(entry_days), _run(entry_days, thin=False)

    stats, reference = _stats(thinned), _stats(full)

    assert stats["max_drawdown_pct"] == pytest.approx(-0.30, abs=0.01)
    assert REJECTED not in thinned.meta.data
    _assert_same_ratios(stats, reference)
    assert thinned.stats["daily_returns"] == full.stats["daily_returns"]


@pytest.mark.parametrize(
    ("entry_days", "start", "end"),
    [
        pytest.param([1, 30, 32], "2025-01-15", END, id="starts-inside"),
        pytest.param([10, 12, 40], START, "2025-01-31", id="ends-inside"),
    ],
)
def test_a_window_edge_inside_a_flat_stretch(entry_days, start, end):
    """The end point of the stretch lies outside the window; the curve still covers it."""
    thinned, full = _run(entry_days), _run(entry_days, thin=False)
    if start != START:  # the loss belongs to the first trade in the window
        for result in (thinned, full):
            low = pd.Timestamp(result.trades[1].entry_time) + pd.Timedelta(hours=4)
            for point in result.equity_curve:
                if pd.Timestamp(point.time) == low:
                    point.equity = 71_000.0

    stats, reference = _stats(thinned, start, end), _stats(full, start, end)

    assert stats["max_drawdown_pct"] == pytest.approx(-0.30, abs=0.01)
    assert REJECTED not in thinned.meta.data
    _assert_same_ratios(stats, reference)


@pytest.mark.parametrize(("offset", "kept"), [(-0.01, True), (0.004, True), (0.02, False)])
@pytest.mark.parametrize(
    ("entry_days", "start", "end"),
    [
        pytest.param([1, 30, 32], "2025-01-15", END, id="starts-inside"),
        pytest.param([10, 12, 40], START, "2025-01-31", id="ends-inside"),
    ],
)
def test_a_window_edge_tolerates_one_cent_of_rounding(entry_days, start, end, offset, kept):
    """Engine and ledger round separately, so the same equity can differ by a cent."""
    result = _run(entry_days)
    entry, last_exit = result.trades[1].entry_time, result.trades[1].exits[0].time
    edge_points = [
        point
        for point in result.equity_curve
        if (start <= point.time < entry if start != START else last_exit <= point.time < end)
    ]
    assert edge_points
    for point in edge_points:
        point.equity += offset

    attach_daily_equity(result, start=start, end=end)

    assert (REJECTED not in result.meta.data) is kept
    if kept:
        edge = result.equity_curve[0 if start != START else -1]
        assert edge.equity == edge_points[0].equity


def _without(result: BacktestResult, first: str, last: str) -> BacktestResult:
    low, high = pd.Timestamp(first, tz="UTC"), pd.Timestamp(last, tz="UTC")
    result.equity_curve = [
        point for point in result.equity_curve if not low < pd.Timestamp(point.time) < high
    ]
    return result


def _long_hold(exit_: str = "2025-01-30") -> BacktestResult:
    """One position for most of January; every bar while it is open is observed."""
    result = _run([2])
    trade = _trade(1, pd.Timestamp("2025-01-03", tz="UTC"), pd.Timestamp(exit_, tz="UTC"))
    result.trades = [trade]
    result.equity_curve, _ = build_mark_to_market_curve(
        [trade], {"AAA": pd.Series(100.0, index=BARS)}, CAPITAL, start_time=BARS[0].isoformat()
    )
    return result


def test_missing_bars_of_an_open_position_are_still_rejected(caplog):
    """Equal equity at both ends proves nothing while a position is open."""
    complete, holed = _long_hold(), _without(_long_hold(), "2025-01-10", "2025-01-16")

    attach_daily_equity(complete, start=START, end=END)
    with caplog.at_level("INFO"):
        attach_daily_equity(holed, start=START, end=END)

    assert REJECTED not in complete.meta.data
    assert holed.meta.data[REJECTED] == "gap"
    (record,) = [r for r in caplog.records if "max drawdown" in r.getMessage()]
    assert "(gap)" in record.getMessage()


def test_a_gap_over_changed_equity_is_still_rejected():
    result = _run([1, 3, 20])
    exit_time = pd.Timestamp(result.trades[1].exits[0].time)
    for point in result.equity_curve:
        if exit_time <= pd.Timestamp(point.time) < pd.Timestamp("2025-01-10", tz="UTC"):
            point.equity += 5.0

    attach_daily_equity(result, start=START, end=END)

    assert result.meta.data[REJECTED] == "gap"


def test_a_position_that_exits_after_the_window_counts_as_open():
    """It is not among the window's trades, but its bars must not be missing."""
    result = _run([1, 40])
    result.trades[1].entry_time = "2025-01-10T00:00:00+00:00"
    result.trades[1].exits[0].time = "2025-02-25T00:00:00+00:00"
    result.equity_curve = [
        EquityPoint(time=bar.isoformat(), equity=CAPITAL if bar < BARS[36] else 101_000.0)
        for bar in BARS
        if not pd.Timestamp("2025-01-10", tz="UTC") < bar < pd.Timestamp("2025-01-16", tz="UTC")
    ]

    attach_daily_equity(result, start=START, end="2025-01-31")

    assert result.meta.data[REJECTED] == "gap"


@pytest.mark.parametrize("field", ["entry", "exit", "no-exit"])
def test_a_trade_without_readable_times_never_proves_a_flat_stretch(field):
    result = _run([1, 3, 20])
    broken = _trade(9, BARS[30], BARS[31], price=100.0)
    if field == "entry":
        broken.entry_time = "unknown"
        broken.exits[0].time = "2025-02-20T00:00:00+00:00"
    elif field == "exit":
        broken.exits[0].time = "unknown"
    else:
        broken.exits = []
    result.trades.append(broken)

    attach_daily_equity(result, start=START, end=END)

    assert result.meta.data[REJECTED] in {"gap", "too_few_days"}


def test_a_window_that_the_curve_does_not_reach_is_still_rejected():
    """The position is open when the curve stops, so the rest of the window is unknown."""
    result = _long_hold("2025-02-27")
    last = pd.Timestamp("2025-02-10", tz="UTC")
    result.equity_curve = [p for p in result.equity_curve if pd.Timestamp(p.time) < last]
    result.trades[0].pnl = result.trades[0].net_pnl = 0.0

    attach_daily_equity(result, start=START, end=END)

    assert result.meta.data[REJECTED] == "window_not_covered"


def test_a_late_start_with_other_equity_is_not_extended():
    result = _run([8, 10, 12])
    result.equity_curve = [
        point for point in result.equity_curve
        if pd.Timestamp(point.time) > pd.Timestamp("2025-01-09T06:00", tz="UTC")
    ]

    attach_daily_equity(result, start=START, end=END)

    assert result.meta.data[REJECTED] == "window_not_covered"


def test_attaching_again_drops_the_old_reason():
    result = _run([8, 10, 12])
    result.meta.data = {REJECTED: "gap"}

    attach_daily_equity(result, start=START, end=END)

    assert REJECTED not in result.meta.data


def test_a_result_without_an_engine_curve_reports_no_rejection():
    result = _run([8, 10, 12])
    result.equity_curve = []

    attach_daily_equity(result, start=START, end=END)

    assert REJECTED not in result.meta.data
