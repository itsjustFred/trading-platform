"""Cleanup 18-C slice 7 — live win rate counts closed trades, not executions.

`calculate_realized_live_pnl` counts wins/losses per round-trip close but the
denominator was `len(execution_rows)`, so every partial fill deflated win_rate.
"""

from __future__ import annotations

from datetime import datetime, timezone


def _row(symbol: str, action: str, price: float, qty: float, minute: int) -> dict:
    return {
        "symbol": symbol,
        "action": action,
        "actual_price": price,
        "filled_qty": qty,
        "execution_timestamp": datetime(2026, 1, 1, 10, minute, tzinfo=timezone.utc),
    }


def test_win_rate_denominator_is_closed_trades_not_executions(monkeypatch):
    import viewer.live_stats as live_stats

    # 3 executions: buy 1.0, buy 0.5 (partial add), sell 1.5 -> one closed trade.
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "buy", 105.0, 0.5, 5),
        _row("AAPL", "sell", 110.0, 1.5, 10),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: (None, rows)
    )

    payload = live_stats.live_account_stats_payload("acc-1")

    assert payload["total_trades"] == 1, "one closed round trip, three executions"
    assert payload["winning_trades"] == 1
    assert payload["losing_trades"] == 0
    assert payload["win_rate"] == 100.0


def test_win_rate_counts_each_closed_round_trip(monkeypatch):
    import viewer.live_stats as live_stats

    rows = [
        # Round trip 1: win
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "sell", 110.0, 1.0, 5),
        # Round trip 2: loss
        _row("MSFT", "buy", 200.0, 1.0, 10),
        _row("MSFT", "sell", 190.0, 1.0, 15),
        # Open position: not closed yet, must not count.
        _row("TSLA", "buy", 250.0, 1.0, 20),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: (None, rows)
    )

    payload = live_stats.live_account_stats_payload("acc-1")

    assert payload["total_trades"] == 2
    assert payload["winning_trades"] == 1
    assert payload["losing_trades"] == 1
    assert payload["win_rate"] == 50.0


def test_win_rate_unknown_when_no_closed_trades(monkeypatch):
    """Zero closed round trips: win_rate is null with a reason, not 0.0 (G22)."""
    import viewer.live_stats as live_stats

    rows = [_row("AAPL", "buy", 100.0, 1.0, 0)]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: (None, rows)
    )

    payload = live_stats.live_account_stats_payload("acc-1")

    assert payload["total_trades"] == 0
    assert payload["win_rate"] is None
    assert payload["missing_reasons"]["win_rate"]
    assert payload["total_pnl"] == 0.0


def test_max_drawdown_pct_is_percent_points_not_a_fraction(monkeypatch):
    """The live_account_stats payload serves drawdown in points (G22 pin).

    ``frontend/src/api/metricScale.ts`` declares ``max_drawdown_pct`` "points"
    for ``live_account_stats``; this pins the producer half so a drift to the
    canonical fraction renders a live drawdown 100x off.
    """
    import viewer.live_stats as live_stats
    from live_runner.ledger.store import LiveBalanceSummary

    summary = LiveBalanceSummary(
        balance=80.0, equity=80.0, max_drawdown=20.0, max_drawdown_pct=20.0
    )
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: (summary, [])
    )

    payload = live_stats.live_account_stats_payload("acc-1")

    # (100 - 80) / 100 * 100 = 20 percent points, not the 0.20 fraction.
    assert payload["max_drawdown_pct"] == 20.0
