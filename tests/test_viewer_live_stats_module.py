"""Characterization tests for the viewer live-account stats public interface."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

import viewer.live_stats as live_stats


def _row(
    symbol: str,
    action: str,
    price: float,
    qty: float,
    minute: int,
    *,
    commission: float | None = 0.0,
    observed: str | None = "observed",
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "action": action,
        "actual_price": price,
        "actual_price_observed": observed,
        "filled_qty": qty,
        "commission": commission,
        "execution_timestamp": datetime(2026, 1, 1, 10, minute, tzinfo=timezone.utc),
    }


def test_partial_fills_realize_weighted_average_pnl_as_one_trade(monkeypatch):
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "buy", 105.0, 0.5, 5),
        _row("AAPL", "sell", 110.0, 1.5, 10),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)
    payload = live_stats.live_account_stats_payload("acc-partial")

    assert total_pnl == pytest.approx(12.5)
    assert (wins, losses) == (1, 0)
    assert payload["total_trades"] == 1
    assert payload["winning_trades"] == 1
    assert payload["win_rate"] == 100.0
    assert payload["total_pnl"] == pytest.approx(12.5)


def test_closed_round_trip_commission_releases_average_entry_fee_rate():
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=10.0),
        _row("AAPL", "buy", 100.0, 1.0, 1, commission=0.0),
        _row("AAPL", "sell", 110.0, 1.0, 5, commission=0.0),
    ]

    assert live_stats.closed_round_trip_commission(rows) == pytest.approx(5.0)


def test_live_account_stats_payload_uses_each_accounts_inputs(monkeypatch):
    def _load(account_id: str):
        if account_id == "acc-win":
            return [], [
                _row("AAPL", "buy", 100.0, 1.0, 0),
                _row("AAPL", "sell", 110.0, 1.0, 5),
            ]
        if account_id == "acc-loss":
            return [], [
                _row("MSFT", "buy", 200.0, 1.0, 0),
                _row("MSFT", "sell", 190.0, 1.0, 5),
            ]
        return [], []

    monkeypatch.setattr(live_stats, "load_live_account_stats_inputs", _load)

    win_payload = live_stats.live_account_stats_payload("acc-win")
    loss_payload = live_stats.live_account_stats_payload("acc-loss")
    empty_payload = live_stats.live_account_stats_payload("acc-empty")

    assert win_payload["account_id"] == "acc-win"
    assert win_payload["total_pnl"] == pytest.approx(10.0)
    assert win_payload["winning_trades"] == 1
    assert loss_payload["account_id"] == "acc-loss"
    assert loss_payload["total_pnl"] == pytest.approx(-10.0)
    assert loss_payload["losing_trades"] == 1
    assert empty_payload["account_id"] == "acc-empty"
    assert empty_payload["total_trades"] == 0


def test_unpriced_fill_marks_realized_stats_incomplete(monkeypatch):
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "sell", 0.0, 1.0, 5, observed="derived_unavailable"),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-unpriced")

    assert payload["pnl_complete"] is False
    assert payload["price_unknown_count"] == 1
    assert payload["total_pnl"] is None
    assert payload["total_trades"] is None
    assert payload["win_rate"] is None
