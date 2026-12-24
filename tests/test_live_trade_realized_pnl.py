"""Issue #799: per-fill realized PnL on the live trades payload.

The Live pages show the realized PnL of the closed part of each fill, computed
once by the server's round-trip walk (``viewer/live_stats.py``).  Opening fills
carry no realized PnL, broker-side closes are closing rows, and where
the stats endpoint reports a total, it is the rounded sum of the per-trade figures.
"""

from __future__ import annotations

import asyncio
import random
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
    position: int | None = None,
    metadata: dict[str, Any] | None = None,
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
        "broker_position_id": position,
        "signal_metadata": metadata or {},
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
        live_stats, "load_live_account_stats_inputs", lambda _account: (None, rows)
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


def test_a_zero_price_is_never_walked_as_a_fill_price(monkeypatch):
    """Even a row whose price verdict reads as usable: nothing fills at 0."""
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 1.0, 0),
        _row("e2", "AAPL", "sell", 0.0, 1.0, 5),
        _row("e3", "AAPL", "sell", 110.0, 1.0, 10),
    ]

    realized = live_stats.calculate_realized_live_pnl(rows, pip_value_required=False)

    assert realized.total_pnl == pytest.approx(10.0)
    trades = _by_execution(_payload(monkeypatch, rows))
    assert trades["e2"]["realized_pnl"] is None
    assert trades["e2"]["realized_pnl_missing_reason"] == "price"
    assert _stats(monkeypatch, rows)["total_pnl"] is None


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


EXIT_ONLY = {"exit_only": True}


def _fx(execution_id, action, price, minute, position, **kwargs) -> dict[str, Any]:
    qty = kwargs.pop("qty", 1.0)
    return _row(
        execution_id, "EURUSD", action, price, qty, minute,
        pip_value=1.0, position=position, **kwargs,
    )


def _realized(monkeypatch, rows) -> dict[str, float | None]:
    trades = _by_execution(_payload(monkeypatch, rows, broker="ctrader"))
    return {key: trade["realized_pnl"] for key, trade in trades.items()}


def test_lots_of_one_deployment_realize_their_own_broker_positions(monkeypatch):
    """Two longs in one symbol: each close is measured from its own entry."""
    rows = [
        _fx("open-1", "buy", 100.0, 0, 11),
        _fx("open-2", "buy", 110.0, 1, 12),
        _fx("close-2", "sell", 105.0, 2, 12, metadata=EXIT_ONLY),
        _fx("close-1", "sell", 120.0, 3, 11, metadata=EXIT_ONLY),
    ]

    assert _realized(monkeypatch, rows) == {
        "open-1": None,
        "open-2": None,
        "close-2": pytest.approx(-5.0),
        "close-1": pytest.approx(20.0),
    }
    stats = _stats(monkeypatch, rows, broker="ctrader")
    assert stats["total_pnl"] == pytest.approx(15.0)
    assert (stats["winning_trades"], stats["losing_trades"]) == (1, 1)
    # While the first lot is still open, only the second one's loss is realized.
    assert _stats(monkeypatch, rows[:3], broker="ctrader")["total_pnl"] == pytest.approx(-5.0)


def test_an_opposite_lot_of_one_deployment_opens_its_own_position(monkeypatch):
    rows = [
        _fx("open-long", "buy", 100.0, 0, 11),
        _fx("open-short", "sell", 110.0, 1, 12, commission=7.0),
        _fx("close-long", "sell", 120.0, 2, 11, source="broker_close"),
        _fx("close-short", "buy", 120.0, 3, 12, source="broker_close"),
    ]

    assert _realized(monkeypatch, rows) == {
        "open-long": None,
        "open-short": None,
        "close-long": pytest.approx(20.0),
        "close-short": pytest.approx(-10.0),
    }
    # The open short's entry fee belongs to no closed round trip yet.
    assert _stats(monkeypatch, rows[:3], broker="ctrader")["net_pnl"] == pytest.approx(20.0)


def test_deployments_sharing_one_netted_broker_position_share_its_round_trip(monkeypatch):
    """The broker's position id also tells a netted cTrader account apart."""
    rows = _two_deployments_on_one_symbol()[:2]
    for row in rows:
        row["broker_position_id"] = 11

    assert _realized(monkeypatch, rows) == {"a-open": None, "b-open": pytest.approx(10.0)}


def test_an_unpriced_fill_leaves_the_deployments_other_position_known(monkeypatch):
    rows = [
        _fx("open-1", "buy", None, 0, 11, observed="absent"),
        _fx("open-2", "buy", 110.0, 1, 12),
        _fx("close-2", "sell", 105.0, 2, 12, metadata=EXIT_ONLY),
        _fx("close-1", "sell", 120.0, 3, 11, metadata=EXIT_ONLY),
    ]

    trades = _by_execution(_payload(monkeypatch, rows, broker="ctrader"))

    assert trades["close-2"]["realized_pnl"] == pytest.approx(-5.0)
    assert trades["close-1"]["realized_pnl_missing_reason"] == "price"


@pytest.mark.parametrize("target_key", ["exit_target_signal_id", "parent_signal_id"])
@pytest.mark.parametrize("missing_on", ["open-1", "close-1"])
def test_a_close_that_names_its_entry_supplies_a_missing_position_id(
    monkeypatch, target_key, missing_on
):
    """Fills stored before the id was recorded, or delivered without a deal."""
    rows = [
        _fx("open-1", "buy", 100.0, 0, 11),
        _fx("open-2", "buy", 110.0, 1, 12),
        _fx(
            "close-1", "sell", 120.0, 2, 11,
            metadata={**EXIT_ONLY, target_key: "signal-open-1"},
        ),
    ]
    next(row for row in rows if row["execution_id"] == missing_on)["broker_position_id"] = None

    assert _realized(monkeypatch, rows)["close-1"] == pytest.approx(20.0)


@pytest.mark.parametrize("closing", [{"metadata": EXIT_ONLY}, {"source": "broker_close"}])
def test_an_untargeted_close_reduces_the_position_opened_before_ids_were_stored(
    monkeypatch, closing
):
    rows = [
        _fx("open", "buy", 100.0, 0, None, qty=2.0),
        _fx("close-half", "sell", 110.0, 1, 11, **closing),
        _fx("close-rest", "sell", 120.0, 2, 11, **closing),
        _fx("next-open", "sell", 130.0, 3, 12),
        _fx("next-close", "buy", 125.0, 4, 12, **closing),
    ]

    assert _realized(monkeypatch, rows) == {
        "open": None,
        "close-half": pytest.approx(10.0),
        "close-rest": pytest.approx(20.0),
        "next-open": None,
        "next-close": pytest.approx(5.0),
    }


def test_both_ledger_loaders_carry_the_broker_position_id():
    from live_runner.ledger.store import _serialize_live_signal_execution_rows
    from shared.db.live_models import LiveExecutionModel, LiveSignalModel

    stamp = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    signal = LiveSignalModel(
        id="s", deployment_id="d", symbol="EURUSD", action="buy", timestamp=stamp
    )
    execution = LiveExecutionModel(
        id="e", signal_id="s", broker_order_id="o", actual_price=1.1, filled_qty=1.0,
        timestamp=stamp, broker_position_id=11,
    )

    [row] = _serialize_live_signal_execution_rows([(signal, execution)])

    assert row["broker_position_id"] == 11


def test_named_closes_keep_lots_apart_without_any_position_id(monkeypatch):
    def close(name: str) -> dict[str, Any]:
        return {"metadata": {**EXIT_ONLY, "exit_target_signal_id": f"signal-{name}"}}

    rows = [
        _fx("open-1", "buy", 100.0, 0, None),
        _fx("open-2", "buy", 110.0, 1, None),
        _fx("close-2", "sell", 105.0, 2, None, **close("open-2")),
        _fx("close-1", "sell", 120.0, 3, None, **close("open-1")),
    ]

    realized = _realized(monkeypatch, rows)

    assert realized["close-2"] == pytest.approx(-5.0)
    assert realized["close-1"] == pytest.approx(20.0)


def test_a_close_without_id_or_target_hits_the_only_open_position(monkeypatch):
    """A fill delivered without a deal has no position id."""
    rows = [
        _fx("open-1", "buy", 100.0, 0, 11),
        _fx("close-1", "sell", 120.0, 1, None, metadata=EXIT_ONLY),
        _fx("open-2", "sell", 130.0, 2, 12),
        _fx("close-2", "buy", 125.0, 3, None, metadata=EXIT_ONLY),
    ]

    assert _realized(monkeypatch, rows) == {
        "open-1": None,
        "close-1": pytest.approx(20.0),
        "open-2": None,
        "close-2": pytest.approx(5.0),
    }


def _unmatched_cases() -> dict[str, tuple[list[dict[str, Any]], str]]:
    """Rows, and the fill from which the round trip cannot be told."""
    named = {**EXIT_ONLY, "parent_signal_id": "signal-old"}
    return {
        "closes more than the known position": (
            [
                _fx("old", "buy", 100.0, 0, None),
                _fx("add", "buy", 110.0, 1, 11),
                _fx("close", "sell", 120.0, 2, 11, qty=2.0, metadata=EXIT_ONLY),
            ],
            "close",
        ),
        "closes more than the entry it names": (
            [
                _fx("old", "buy", 100.0, 0, None),
                _fx("add", "buy", 110.0, 1, None),
                _fx("close", "sell", 120.0, 2, 11, qty=2.0, metadata=named),
            ],
            "close",
        ),
        "another deployment closes a netted position": (
            [
                _fx("old", "buy", 100.0, 0, None, deployment="a"),
                _fx("close", "sell", 120.0, 1, 11, deployment="b", metadata=EXIT_ONLY),
            ],
            "close",
        ),
        "an opposite entry nets or opens": (
            [
                _fx("old", "buy", 100.0, 0, None),
                _fx("close", "sell", 120.0, 1, 11),
            ],
            "close",
        ),
        "an opposite entry without an id nets or opens": (
            [
                _fx("old", "buy", 100.0, 0, 11),
                _fx("close", "sell", 120.0, 1, None),
            ],
            "close",
        ),
        "two positions could be meant": (
            [
                _fx("open-1", "buy", 100.0, 0, 11),
                _fx("open-2", "buy", 110.0, 1, 12),
                _fx("close", "sell", 120.0, 2, None, metadata=EXIT_ONLY),
            ],
            "close",
        ),
        "nothing was open": (
            [_fx("close", "sell", 120.0, 0, 11, source="broker_close")],
            "close",
        ),
    }


@pytest.mark.parametrize("case", _unmatched_cases())
def test_a_close_that_cannot_be_matched_is_unknown_and_never_an_opening(monkeypatch, case):
    rows, unmatched = _unmatched_cases()[case]

    trades = _by_execution(_payload(monkeypatch, rows, broker="ctrader"))
    stats = _stats(monkeypatch, rows, broker="ctrader")

    assert trades[unmatched]["realized_pnl"] is None
    assert trades[unmatched]["realized_pnl_missing_reason"] == "position"
    assert trades[unmatched]["realized_outcome"] is None
    for key in ("total_pnl", "net_pnl", "winning_trades", "losing_trades", "win_rate"):
        assert stats[key] is None
        assert "cannot be matched" in stats["missing_reasons"][key]
    assert stats["pnl_complete"] is False


def test_an_unmatched_close_leaves_new_positions_known(monkeypatch):
    rows = [
        *_unmatched_cases()["closes more than the known position"][0],
        _fx("open-new", "buy", 100.0, 10, 21),
        _fx("close-new", "sell", 103.0, 11, 21, metadata=EXIT_ONLY),
    ]

    assert _realized(monkeypatch, rows)["close-new"] == pytest.approx(3.0)


def test_the_walk_itself_reports_no_total_for_an_unmatched_close():
    rows, _unmatched = _unmatched_cases()["nothing was open"]

    realized = live_stats.calculate_realized_live_pnl(
        rows, pip_value_required=True, per_deployment=True
    )

    assert realized.total_pnl is None
    assert realized.unmatched_count == 1


def test_a_close_naming_an_entry_with_two_positions_is_not_guessed(monkeypatch):
    """The entry filled into two positions, so its name does not tell which one closed."""
    rows = [
        _fx("part-1", "buy", 100.0, 0, 11),
        _fx("part-2", "buy", 110.0, 1, 12),
        _fx(
            "close", "sell", 120.0, 2, None,
            metadata={**EXIT_ONLY, "exit_target_signal_id": "entry"},
        ),
    ]
    for row in rows[:2]:
        row["signal_id"] = "entry"

    trades = _by_execution(_payload(monkeypatch, rows, broker="ctrader"))

    assert trades["close"]["realized_pnl"] is None
    assert trades["close"]["realized_pnl_missing_reason"] == "position"


# ── Netted accounts: an exit whose opening is not in the ledger (#903) ──────────

EXIT = {"exit_only": True}


def _reasons(monkeypatch, rows) -> dict[str, str | None]:
    return {
        key: trade["realized_pnl_missing_reason"]
        for key, trade in _by_execution(_payload(monkeypatch, rows)).items()
    }


@pytest.mark.parametrize(
    "exit_fields",
    [
        {"metadata": {"exit_only": True}},
        {"metadata": {"risk_sizing_mode": "exit_only"}},
        {"source": "broker_close"},
    ],
    ids=["exit_only", "risk_sizing_mode", "broker_close"],
)
def test_a_netted_exit_without_its_opening_is_unknown_not_an_opening(monkeypatch, exit_fields):
    """The stats used to report +10 here; the only complete round trip made +1."""
    rows = [
        _row("e1", "AAPL", "sell", 110.0, 1.0, 0, **exit_fields),
        _row("e2", "AAPL", "buy", 100.0, 1.0, 1),
        _row("e3", "AAPL", "sell", 101.0, 1.0, 2, metadata=EXIT),
        _row("m1", "MSFT", "buy", 50.0, 1.0, 3),
        _row("m2", "MSFT", "sell", 55.0, 1.0, 4, metadata=EXIT),
    ]

    stats = _stats(monkeypatch, rows)
    for key in ("total_pnl", "net_pnl", "total_trades", "winning_trades", "win_rate"):
        assert stats[key] is None, key
        assert "cannot be matched" in stats["missing_reasons"][key]
    assert _reasons(monkeypatch, rows) == {
        "e1": "position",
        "e2": "position",
        "e3": "position",
        "m1": None,
        "m2": None,
    }
    assert _by_execution(_payload(monkeypatch, rows))["m2"]["realized_pnl"] == 5.0


def test_a_netted_exit_larger_than_the_open_quantity_is_unknown(monkeypatch):
    rows = [
        _row("a1", "AAPL", "buy", 100.0, 1.0, 0),
        _row("a2", "AAPL", "sell", 105.0, 1.0, 1, metadata=EXIT),
        _row("e1", "AAPL", "buy", 100.0, 1.0, 2),
        _row("e2", "AAPL", "sell", 110.0, 3.0, 3, metadata=EXIT),
        _row("e3", "AAPL", "buy", 100.0, 1.0, 4),
    ]

    assert _reasons(monkeypatch, rows) == {
        "a1": None,
        "a2": None,
        "e1": None,
        "e2": "position",
        "e3": "position",
    }
    assert _stats(monkeypatch, rows)["total_pnl"] is None


def test_a_netted_short_exit_without_its_opening_is_unknown(monkeypatch):
    rows = [_row("e1", "AAPL", "buy", 110.0, 1.0, 0, metadata=EXIT)]
    assert _reasons(monkeypatch, rows) == {"e1": "position"}


def test_the_doubt_does_not_end_when_the_ledger_reads_flat(monkeypatch):
    """The missing opening can be larger than the exit: the rest is then still held.

    5 bought at 90 and not recorded, 2 of them sold, 1 bought at 100 and sold at 101:
    that last sale realized 8.50 at average cost, not the 1.00 the ledger suggests.
    """
    rows = [
        _row("e1", "AAPL", "sell", 110.0, 2.0, 0, metadata=EXIT),
        _row("e2", "AAPL", "buy", 100.0, 1.0, 1),
        _row("e3", "AAPL", "sell", 101.0, 1.0, 2, metadata=EXIT),
        _row("e4", "AAPL", "buy", 100.0, 1.0, 3),
        _row("e5", "AAPL", "sell", 102.0, 1.0, 4, metadata=EXIT),
    ]
    assert set(_reasons(monkeypatch, rows).values()) == {"position"}


def test_a_plain_opposite_order_stays_a_reversal(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, 1.0, 0),
        _row("e2", "AAPL", "sell", 110.0, 3.0, 1),
        _row("e3", "AAPL", "buy", 105.0, 2.0, 2, metadata=EXIT),
    ]
    assert _stats(monkeypatch, rows)["total_pnl"] == 20.0
    assert set(_reasons(monkeypatch, rows).values()) == {None}


@pytest.mark.parametrize(
    ("bought", "sold"),
    [(1.0, 1.0 + 5e-7), (0.1 + 0.2, 0.3), (0.3, 0.1 + 0.2), (4e10, 4e10 + 2e-5)],
)
def test_rounding_above_the_open_quantity_is_no_doubt(monkeypatch, bought, sold):
    rows = [
        _row("e1", "AAPL", "buy", 100.0, bought, 0),
        _row("e2", "AAPL", "sell", 110.0, sold, 1, metadata=EXIT),
    ]
    assert _stats(monkeypatch, rows)["total_pnl"] == pytest.approx(10.0 * bought)


def test_an_exit_in_several_fills_is_matched_as_a_whole(monkeypatch):
    rows = [_row("e0", "AAPL", "buy", 100.0, 1.0, 0)] + [
        _row(f"e{index}", "AAPL", "sell", 110.0, 0.1, index, metadata=EXIT)
        for index in range(1, 11)
    ]
    assert _stats(monkeypatch, rows)["total_pnl"] == pytest.approx(10.0)


def test_fills_of_one_moment_are_matched_in_any_order(monkeypatch):
    """Rows of one timestamp are sorted by a random id, so an exit can come first."""
    rows = [
        _row("a-exit", "AAPL", "sell", 110.0, 1.0, 0, metadata=EXIT),
        _row("b-exit", "AAPL", "sell", 110.0, 1.0, 0, metadata=EXIT),
        _row("c-entry", "AAPL", "buy", 100.0, 2.0, 0),
    ]
    assert _stats(monkeypatch, rows)["total_pnl"] == 20.0
    assert set(_reasons(monkeypatch, rows).values()) == {None}
    # One of them too many for everything that happened at that moment.
    rows.insert(2, _row("bb-exit", "AAPL", "sell", 110.0, 1.0, 0, metadata=EXIT))
    assert _stats(monkeypatch, rows)["total_pnl"] is None


def test_a_cover_of_the_same_moment_is_no_opening_for_an_exit(monkeypatch):
    """Buying back a short opens no long, so the exit has nothing to close."""
    rows = [
        _row("s1", "AAPL", "sell", 100.0, 5.0, 0),
        _row("b1", "AAPL", "buy", 98.0, 5.0, 1),
        _row("e1", "AAPL", "sell", 99.0, 3.0, 1, metadata=EXIT),
    ]
    assert _reasons(monkeypatch, rows)["e1"] == "position"
    assert _stats(monkeypatch, rows)["total_pnl"] is None

    # Bought far enough beyond the short, or the short closed by its own exit.
    rows[1] = _row("b1", "AAPL", "buy", 98.0, 8.0, 1)
    assert _stats(monkeypatch, rows)["pnl_complete"] is True
    rows[1] = _row("b1", "AAPL", "buy", 98.0, 3.0, 1)
    rows.append(_row("b2", "AAPL", "buy", 98.0, 5.0, 1, metadata=EXIT))
    assert _stats(monkeypatch, rows)["pnl_complete"] is True


def test_an_exit_covered_by_its_own_deployment_is_known_against_the_net(monkeypatch):
    """One deployment is short, the other sells its own long: the account's net grows short."""
    rows = [
        _row("s1", "AAPL", "sell", 100.0, 3.0, 0, deployment="short"),
        _row("l1", "AAPL", "buy", 98.0, 1.0, 1, deployment="long"),
        _row("l2", "AAPL", "sell", 99.0, 1.0, 2, deployment="long", metadata=EXIT),
        _row("s2", "AAPL", "buy", 97.0, 3.0, 3, deployment="short", metadata=EXIT),
    ]
    assert set(_reasons(monkeypatch, rows).values()) == {None}
    assert _stats(monkeypatch, rows)["total_pnl"] == 10.0


def test_an_unpriced_opening_is_still_an_opening(monkeypatch):
    rows = [
        _row("e1", "AAPL", "buy", None, 1.0, 0, observed="absent"),
        _row("e2", "AAPL", "sell", 110.0, 1.0, 1, metadata=EXIT),
    ]
    assert _reasons(monkeypatch, rows) == {"e1": "price", "e2": "price"}


def _complete_netted_ledger(seed: int) -> list[dict[str, Any]]:
    """Entries, adds, exits and reversals of three deployments; no fill is missing."""
    rng = random.Random(seed)
    held: dict[tuple[str, str], float] = {}
    rows: list[dict[str, Any]] = []
    minute = 0
    for _ in range(30):
        deployment, symbol = rng.choice("abc"), rng.choice(["AAPL", "BTC/USD"])
        minute += rng.choice([0, 1, 1])
        own = held.get((deployment, symbol), 0.0)
        metadata, source = {}, "internal"
        if abs(own) > 1e-6 and rng.random() < 0.6:
            action = "sell" if own > 0 else "buy"
            quantity = abs(own) if rng.random() < 0.6 else abs(own) * rng.random()
            if rng.random() < 0.3:
                source = "broker_close"
            else:
                metadata = rng.choice([EXIT, {"risk_sizing_mode": "exit_only"}])
        else:
            # Only deployment c may go short, and its opposite orders can reverse.
            action = rng.choice(["buy", "sell"]) if deployment == "c" else "buy"
            quantity = rng.choice([1.0, 0.1, 0.123456789, 7.0])
        parts = rng.choice([1, 1, 3])
        rows.extend(
            _row(
                f"{rng.random():.12f}",
                symbol,
                action,
                rng.uniform(90.0, 110.0),
                quantity / parts,
                minute,
                deployment=deployment,
                metadata=metadata,
                source=source,
            )
            for _ in range(parts)
        )
        held[deployment, symbol] = own + (quantity if action == "buy" else -quantity)
    return rows


def test_complete_netted_ledgers_are_never_in_doubt(monkeypatch):
    for seed in range(150):
        rows = _complete_netted_ledger(seed)
        assert _stats(monkeypatch, rows)["pnl_complete"] is True, seed
