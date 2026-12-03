"""Tests for runner/trade_stats.py — stats from a normalised trade list (#476).

The parity contract: both sides of an MT5-vs-native run reduce to the same
trade-list rows and this module is the single stats definition. Pinned here:

- trade-derived metrics equal ``runner.stats.compute_stats`` on the same
  ``Trade`` objects (no second definition of win rate / profit factor / PnL),
- the Sharpe path equals the realized-exit Sharpe
  ``validation.statistics.cross_platform`` already publishes for MT5 parity,
- the same rows always produce the same stats dict.
"""

from __future__ import annotations

import pandas as pd
import pytest

from runner.stats import compute_stats
from runner.trade_stats import (
    compute_trade_list_stats,
    realized_exit_equity_curve,
    trades_from_rows,
)
from shared.models import Trade, TradeExit
from validation.statistics.cross_platform import _realized_exit_sharpe_ratio


def _row(
    trade_id: int,
    direction: str = "LONG",
    entry: str = "2026-01-05 10:00",
    exit_: str = "2026-01-05 12:00",
    entry_price: float = 100.0,
    exit_price: float = 101.0,
    quantity: float = 1.0,
    pnl: float = 100.0,
    net_pnl: float | None = 90.0,
    fees: float = 10.0,
) -> dict:
    return {
        "trade_id": trade_id,
        "symbol": "EURUSD",
        "direction": direction,
        "entry_time": entry,
        "entry_price": entry_price,
        "quantity": quantity,
        "exit_time": exit_,
        "exit_price": exit_price,
        "exit_count": 1,
        "pnl": pnl,
        "net_pnl": net_pnl,
        "fees": fees,
        "exit_reason": "signal",
        "holding_bars": 4,
    }


def _rows() -> list[dict]:
    return [
        _row(1, pnl=100.0, net_pnl=90.0),
        _row(2, direction="SHORT", entry="2026-01-06 10:00", exit_="2026-01-06 11:00",
             entry_price=101.0, exit_price=100.0, pnl=-50.0, net_pnl=-60.0, fees=10.0),
        _row(3, entry="2026-01-07 10:00", exit_="2026-01-07 15:00",
             pnl=200.0, net_pnl=190.0, fees=10.0),
    ]


def _trades() -> list[Trade]:
    return trades_from_rows(_rows())


def test_trades_from_rows_builds_trade_objects() -> None:
    trades = _trades()
    assert len(trades) == 3
    first = trades[0]
    assert first.direction == "LONG"
    assert first.entry_time.startswith("2026-01-05T10:00")
    assert first.exits[0].time.startswith("2026-01-05T12:00")
    assert first.net_pnl == pytest.approx(90.0)
    assert first.fees == pytest.approx(10.0)
    assert first.holding_bars == 4


def test_trades_from_rows_rejects_bad_direction() -> None:
    row = _row(1, direction="SIDEWAYS")
    with pytest.raises(ValueError, match="direction"):
        trades_from_rows([row])


def test_trades_from_rows_rejects_missing_pnl() -> None:
    row = _row(1)
    row["pnl"] = None
    with pytest.raises(ValueError, match="pnl"):
        trades_from_rows([row])


def test_trades_from_rows_accepts_dataframe_and_trade_list() -> None:
    frame = pd.DataFrame(_rows())
    assert len(trades_from_rows(frame)) == 3
    trades = _trades()
    assert trades_from_rows(trades) == trades


def test_trade_metrics_match_compute_stats() -> None:
    """Same trades -> identical trade-derived numbers, pinned against the
    canonical compute_stats so the shared module cannot drift into a second
    definition of the same metric."""
    trades = _trades()
    canonical = compute_stats(trades, initial_capital=100_000.0)
    shared = compute_trade_list_stats(_rows(), initial_capital=100_000.0)
    for key in (
        "total_trades",
        "winners",
        "losers",
        "win_rate",
        "profit_factor",
        "total_pnl",
        "avg_winner",
        "avg_loser",
        "max_consecutive_wins",
        "max_consecutive_losses",
        "max_drawdown_realized_pct",
    ):
        assert shared[key] == canonical[key], key


def test_sharpe_matches_cross_platform_realized_sharpe() -> None:
    """The shared module's curve-derived Sharpe must equal the number the
    existing MT5 parity audit publishes for the same trade list."""
    trades = _trades()
    shared = compute_trade_list_stats(_rows(), initial_capital=100_000.0)
    expected = _realized_exit_sharpe_ratio(
        trades, initial_capital=100_000.0, fallback_symbols=["EURUSD"]
    )
    assert shared["sharpe_ratio"] == expected


def test_same_rows_same_stats() -> None:
    first = compute_trade_list_stats(_rows(), initial_capital=100_000.0)
    second = compute_trade_list_stats(_rows(), initial_capital=100_000.0)
    assert first == second


def test_empty_trade_list() -> None:
    stats = compute_trade_list_stats([], initial_capital=100_000.0)
    assert stats["total_trades"] == 0
    # _empty_stats keeps the 0.0 default but names the metric undefined.
    assert "sharpe_ratio" in stats["undefined_metrics"]


def test_single_trade_has_no_curve_metrics() -> None:
    stats = compute_trade_list_stats([_row(1)], initial_capital=100_000.0)
    assert stats["total_trades"] == 1
    assert stats["sharpe_ratio"] is None
    assert "sharpe_ratio" in stats["undefined_metrics"]


def test_realized_curve_calendar_filled() -> None:
    trades = _trades()
    points = realized_exit_equity_curve(trades, 100_000.0)
    assert points is not None
    # 2026-01-05 .. 2026-01-07 daily points plus the initial point.
    assert len(points) == 4
    assert points[-1].equity == pytest.approx(100_000.0 + 90.0 - 60.0 + 190.0)


def test_realized_curve_fails_closed_on_single_exit() -> None:
    assert realized_exit_equity_curve([_trades()[0]], 100_000.0) is None


def test_realized_curve_fails_closed_on_nonfinite_pnl() -> None:
    """A non-finite net PnL must thin the whole curve to None — a silently
    dropped exit would compare a different strategy."""
    bad = Trade(
        id=99,
        symbol="EURUSD",
        direction="LONG",
        entry_time="2026-01-08T10:00:00+00:00",
        entry_price=1.0,
        quantity=1.0,
        pnl=float("nan"),
        exits=[
            TradeExit(
                time="2026-01-08T12:00:00+00:00", price=1.0, quantity=1.0
            )
        ],
        net_pnl=float("nan"),
    )
    assert realized_exit_equity_curve([*_trades(), bad], 100_000.0) is None


def test_net_pnl_falls_back_to_pnl_minus_fees() -> None:
    row = _row(1, net_pnl=None, pnl=100.0, fees=10.0)
    trades = trades_from_rows([row])
    assert trades[0].net_pnl is None
    stats = compute_trade_list_stats([row], initial_capital=100_000.0)
    assert stats["total_pnl"] == pytest.approx(90.0)
