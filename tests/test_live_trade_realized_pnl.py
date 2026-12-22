"""Issue #799: per-fill realized PnL on the live trades payload.

The Live pages show the realized PnL of the closed part of each fill, computed
once by the server's round-trip walk (``viewer/live_stats.py``).  Opening fills
carry no realized PnL, broker-side closes are closing rows, and the sum of the
per-trade figures matches the stats endpoint's realized PnL for the same rows.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from viewer import http_helpers, live_stats

ACCOUNT = "acc-round-trip"
DEPLOYMENT = "dep-round-trip"


def _row(
    execution_id: str,
    symbol: str,
    action: str,
    price: float | None,
    qty: float,
    minute: int,
    *,
    source: str = "internal",
    theoretical_price: float | None = None,
    pip_value: float | None = None,
    observed: str | None = "observed",
    slippage: float | None = None,
    deployment: str = DEPLOYMENT,
    commission: float | None = 0.0,
) -> dict[str, Any]:
    stamp = datetime(2026, 1, 1, 10, minute, tzinfo=timezone.utc)
    return {
        "signal_id": f"signal-{execution_id}",
        "execution_id": execution_id,
        "deployment_id": deployment,
        "symbol": symbol,
        "action": action,
        "source": source,
        "theoretical_price": price if theoretical_price is None else theoretical_price,
        "actual_price": price,
        "actual_price_observed": observed,
        "slippage": slippage,
        "slippage_bps": None,
        "filled_qty": qty,
        "pip_value": pip_value,
        "commission": commission,
        "signal_timestamp": stamp,
        "execution_timestamp": stamp,
        "broker_order_id": f"order-{execution_id}",
        "signal_metadata": {},
    }


def _payload(monkeypatch, rows, *, broker: str = "alpaca") -> dict[str, Any]:
    monkeypatch.setattr(
        http_helpers,
        "list_live_deployments_for_account",
        lambda _account: [
            SimpleNamespace(id=DEPLOYMENT, strategy_name="s", account_id=ACCOUNT)
        ],
    )
    monkeypatch.setattr(
        http_helpers,
        "list_live_signal_executions_for_deployments",
        lambda _deployment_ids: rows,
    )
    monkeypatch.setattr(live_stats, "get_live_account_broker", lambda _account: broker)
    return asyncio.run(http_helpers._live_trades_payload(ACCOUNT))


def _stats(monkeypatch, rows, *, broker: str = "alpaca") -> dict[str, Any]:
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account: ([], rows)
    )
    monkeypatch.setattr(live_stats, "get_live_account_broker", lambda _account: broker)
    return live_stats.live_account_stats_payload(ACCOUNT)


def _by_execution(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {trade["execution_id"]: trade for trade in payload["trades"]}


def test_opening_fill_has_no_realized_pnl_and_closing_fill_carries_it(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 1.0, 0),
        _row("e2", "AAPL", "sell", 110.0, 1.0, 5),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))

    assert trades["e1"]["realized_pnl"] is None
    assert trades["e1"]["realized_pnl_missing_reason"] is None
    assert trades["e1"]["realized_outcome"] is None
    assert trades["e2"]["realized_pnl"] == pytest.approx(10.0)
    assert trades["e2"]["realized_pnl_missing_reason"] is None
    assert trades["e2"]["realized_outcome"] == "win"


def test_partial_close_add_and_reversal_realize_only_the_closed_quantity(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 2.0, 0),
        # Closes 1 of the 2 long -> 10.
        _row("e2", "AAPL", "sell", 110.0, 1.0, 5),
        # Adds 1 @ 120: average becomes (1*100 + 1*120) / 2 = 110, no realized PnL.
        _row("e3", "AAPL", "buy", 120.0, 1.0, 10),
        # Sells 3: closes 2 @ 110 (+20) and opens a short of 1 at 120.
        _row("e4", "AAPL", "sell", 120.0, 3.0, 15),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))

    assert trades["e1"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl"] == pytest.approx(10.0)
    assert trades["e3"]["realized_pnl"] is None
    assert trades["e4"]["realized_pnl"] == pytest.approx(20.0)
    assert trades["e4"]["realized_outcome"] == "win"
    assert round(
        sum(
            trade["realized_pnl"]
            for trade in trades.values()
            if trade["realized_pnl"] is not None
        ),
        2,
    ) == pytest.approx(30.0)


def test_broker_side_close_is_included_as_a_closing_row(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 10.0, 0, theoretical_price=100.0),
        _row(
            "e2",
            "AAPL",
            "sell",
            95.0,
            10.0,
            5,
            source="broker_close",
            theoretical_price=0.0,
            slippage=None,
        ),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))

    assert set(trades) == {"e1", "e2"}
    assert trades["e1"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl"] == pytest.approx(-50.0)
    assert trades["e2"]["realized_pnl_missing_reason"] is None
    assert trades["e2"]["realized_outcome"] == "loss"
    # A broker close has no signal price, so it carries no slippage either.
    assert trades["e2"]["slippage"] is None


def test_missing_pip_value_marks_closing_fill_unknown_with_reason(monkeypatch):
    rows = [
        _row("e1", "EURUSD", "buy", 1.1, 1.0, 0, pip_value=1000.0),
        _row("e2", "EURUSD", "sell", 1.2, 1.0, 5, pip_value=None),
    ]

    payload = _payload(monkeypatch, rows, broker="ctrader")
    trades = _by_execution(payload)

    assert trades["e1"]["realized_pnl"] is None
    assert trades["e1"]["realized_pnl_missing_reason"] is None
    assert trades["e2"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl_missing_reason"] == "pip_value"
    # The sign is still known: a positive pip value cannot flip a round trip.
    assert trades["e2"]["realized_outcome"] == "win"


def test_missing_pip_value_leaves_the_account_total_unknown(monkeypatch):
    rows = [
        _row("e1", "EURUSD", "buy", 1.1, 1.0, 0, pip_value=1000.0),
        _row("e2", "EURUSD", "sell", 1.2, 1.0, 5, pip_value=None),
    ]

    stats = _stats(monkeypatch, rows, broker="ctrader")

    assert stats["total_pnl"] is None
    assert stats["pip_value_complete"] is False
    assert "pip" in stats["missing_reasons"]["total_pnl"]


def test_missing_price_marks_fill_and_later_closes_unknown_with_reason(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 1.0, 0),
        _row("e2", "AAPL", "sell", 0.0, 1.0, 5, observed="derived_unavailable"),
        _row("e3", "AAPL", "buy", 100.0, 1.0, 10),
        _row("e4", "AAPL", "sell", 110.0, 1.0, 15),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))

    assert trades["e1"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl_missing_reason"] == "price"
    assert trades["e2"]["realized_outcome"] is None
    # The unpriced fill was skipped by the walk, so later closes on that symbol
    # cannot be priced from the stale average either.
    assert trades["e4"]["realized_pnl"] is None
    assert trades["e4"]["realized_pnl_missing_reason"] == "price"
    assert trades["e4"]["realized_outcome"] is None


def test_per_trade_pnl_sums_to_stats_endpoint_total(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 2.0, 0),
        _row("e2", "AAPL", "sell", 110.0, 1.0, 5),
        _row("e3", "AAPL", "sell", 105.0, 1.0, 10),
        _row("e4", "MSFT", "sell", 200.0, 1.0, 15),
        _row("e5", "MSFT", "buy", 190.0, 1.0, 20),
        _row(
            "e6",
            "TSLA",
            "buy",
            50.0,
            4.0,
            25,
            theoretical_price=50.0,
        ),
        _row(
            "e7",
            "TSLA",
            "sell",
            48.0,
            4.0,
            30,
            source="broker_close",
            theoretical_price=0.0,
        ),
    ]

    trades = _payload(monkeypatch, rows)["trades"]
    stats = _stats(monkeypatch, rows)

    realized = [
        trade["realized_pnl"]
        for trade in trades
        if trade["realized_pnl"] is not None
    ]
    assert len(realized) == 4
    assert round(sum(realized), 2) == stats["total_pnl"]
    wins = sum(1 for trade in trades if trade["realized_outcome"] == "win")
    losses = sum(1 for trade in trades if trade["realized_outcome"] == "loss")
    assert wins == stats["winning_trades"]
    assert losses == stats["losing_trades"]


def test_unpriced_opening_fill_marks_every_later_fill_of_the_symbol_unknown(monkeypatch):
    """The walk skips the unpriced buy, so it cannot tell what later fills close."""
    rows = [
        _row("e1", "AAPL", "buy", None, 1.0, 0, observed="derived_unavailable"),
        _row("e2", "AAPL", "sell", 110.0, 1.0, 5),
        _row("e3", "MSFT", "buy", 100.0, 1.0, 10),
        _row("e4", "MSFT", "sell", 101.0, 1.0, 15),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))

    assert trades["e2"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl_missing_reason"] == "price"
    assert trades["e4"]["realized_pnl"] == pytest.approx(1.0)


@pytest.mark.parametrize("bad_qty", [float("nan"), float("inf"), True, "junk"])
def test_unreadable_quantity_marks_the_symbol_unknown_like_the_stats(monkeypatch, bad_qty):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 1.0, 0),
        _row("e2", "AAPL", "buy", 100.0, bad_qty, 5),
        _row("e3", "AAPL", "sell", 110.0, 1.0, 10),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))
    stats = _stats(monkeypatch, rows)

    assert stats["total_pnl"] is None
    assert trades["e3"]["realized_pnl"] is None
    assert trades["e3"]["realized_pnl_missing_reason"] == "price"
    assert trades["e3"]["realized_outcome"] is None


@pytest.mark.parametrize(
    ("cover_price", "expected", "outcome"),
    [(100.0, 10.0, "win"), (120.0, -10.0, "loss"), (110.0, 0.0, "breakeven")],
)
def test_closing_a_short_realizes_the_inverted_price_move(
    monkeypatch, cover_price, expected, outcome
):
    rows = [
        _row("e1", "AAPL", "sell", 110.0, 1.0, 0),
        _row("e2", "AAPL", "buy", cover_price, 1.0, 5),
    ]

    trades = _by_execution(_payload(monkeypatch, rows))

    assert trades["e2"]["realized_pnl"] == pytest.approx(expected)
    assert trades["e2"]["realized_outcome"] == outcome


def _two_deployments_on_one_symbol() -> list[dict[str, Any]]:
    """A holds a long and B a short in one symbol at the same time."""
    return [
        _row("a-open", "EURUSD", "buy", 100.0, 1.0, 0, pip_value=1.0, deployment="a"),
        _row("b-open", "EURUSD", "sell", 110.0, 1.0, 1, pip_value=1.0, deployment="b"),
        _row(
            "a-close", "EURUSD", "sell", 120.0, 1.0, 2, pip_value=1.0,
            deployment="a", commission=1.0,
        ),
        _row(
            "b-close", "EURUSD", "buy", 120.0, 1.0, 3, pip_value=1.0,
            deployment="b", commission=2.0,
        ),
    ]


def test_deployments_sharing_a_symbol_realize_their_own_round_trips_when_hedged(
    monkeypatch,
):
    rows = _two_deployments_on_one_symbol()

    trades = _by_execution(_payload(monkeypatch, rows, broker="ctrader"))

    assert {key: trade["realized_pnl"] for key, trade in trades.items()} == {
        "a-open": None,
        "b-open": None,
        "a-close": pytest.approx(20.0),
        "b-close": pytest.approx(-10.0),
    }
    assert trades["b-open"]["realized_outcome"] is None

    stats = _stats(monkeypatch, rows, broker="ctrader")
    assert stats["total_pnl"] == pytest.approx(10.0)
    assert (stats["winning_trades"], stats["losing_trades"]) == (1, 1)


def test_net_pnl_nets_the_fees_of_the_same_per_deployment_round_trips(monkeypatch):
    """With A closed and B open, B's entry fee is not part of any closed trade."""
    rows = _two_deployments_on_one_symbol()[:3]
    rows[1]["commission"] = 7.0

    stats = _stats(monkeypatch, rows, broker="ctrader")

    assert stats["total_pnl"] == pytest.approx(20.0)
    assert stats["net_pnl"] == pytest.approx(19.0)


def test_deployments_sharing_a_symbol_share_one_position_on_a_netted_broker(
    monkeypatch,
):
    rows = _two_deployments_on_one_symbol()

    trades = _by_execution(_payload(monkeypatch, rows, broker="alpaca"))

    # The broker holds one position: B's sell closes what A bought.
    assert trades["b-open"]["realized_pnl"] == pytest.approx(10.0)
    assert trades["a-close"]["realized_pnl"] is None
    assert trades["b-close"]["realized_pnl"] == pytest.approx(0.0)


def test_unpriced_fill_leaves_another_deployments_position_known_when_hedged(
    monkeypatch,
):
    rows = _two_deployments_on_one_symbol()
    rows[1].update(actual_price=None, actual_price_observed="absent")

    trades = _by_execution(_payload(monkeypatch, rows, broker="ctrader"))

    assert trades["a-close"]["realized_pnl"] == pytest.approx(20.0)
    assert trades["b-close"]["realized_pnl"] is None
    assert trades["b-close"]["realized_pnl_missing_reason"] == "price"


def test_the_walks_net_by_account_unless_told_otherwise():
    """Both walks share the default, so net PnL never mixes two readings."""
    rows = _two_deployments_on_one_symbol()[:2]
    rows[1]["commission"] = 7.0

    realized = live_stats.calculate_realized_live_pnl(rows, pip_value_required=True)

    assert realized.total_pnl == pytest.approx(10.0)
    assert live_stats.closed_round_trip_commission(rows) == pytest.approx(7.0)
