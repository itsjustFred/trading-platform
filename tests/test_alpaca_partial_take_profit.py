"""Issue #920: Alpaca cancels the stop when the take-profit fills in part.

Seen three times on paper on 2026-12-24: the stop leg of a bracket reads ``canceled``
about a millisecond after the first partial fill of its take-profit, and the rest of the
take-profit keeps working and reserving the shares. The maintenance pass cancels that rest
and puts one ``oco`` over the shares still held.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.test_alpaca_adapter import (
    _class_text,
    _FakeOrder,
    _FakePosition,
    _FakeTradingClient,
    _patch_heal_ledger,
    _run_heal,
)

SYMBOL = "NVDA"
ENTRY_QTY = 100.0
FILLED = 29.0
HELD = ENTRY_QTY - FILLED


def _reasons(caplog) -> list[str]:
    return [str((getattr(r, "data", None) or {}).get("reason")) for r in caplog.records]


def _bare_remainder(monkeypatch, *, long: bool = True, oco: bool = False, **ledger):
    """The book as Alpaca leaves it: target partly filled, stop cancelled."""
    entry_id = str(uuid4())
    sign = 1 if long else -1
    exit_side = "sell" if long else "buy"
    stop_price, target_price = (141.0, 160.0) if long else (160.0, 141.0)
    order_class = "oco" if oco else "bracket"
    stop = _FakeOrder(
        "stop-1", SYMBOL, exit_side, order_type="stop", order_class=order_class,
        qty=ENTRY_QTY, stop_price=stop_price, status="canceled",
    )
    target = _FakeOrder(
        "target-1", SYMBOL, exit_side, order_type="limit", order_class=order_class,
        qty=ENTRY_QTY, limit_price=target_price, status="partially_filled",
        legs=[stop] if oco else None,
        client_order_id=f"{entry_id}-reprotect-x" if oco else str(uuid4()),
    )
    target.filled_qty = FILLED
    parent = target if oco else _FakeOrder(
        "entry-1", SYMBOL, "buy" if long else "sell", order_type="market",
        order_class="bracket", qty=ENTRY_QTY, status="filled",
        legs=[target, stop], client_order_id=entry_id,
    )
    ledger.setdefault("ledger_qty", sign * HELD)
    client = _FakeTradingClient(
        positions=[_FakePosition(SYMBOL, sign * HELD)],
        parents=[parent],
        orders=[target],
        submit_error=ledger.pop("submit_error", None),
    )
    audits, adapter = _patch_heal_ledger(monkeypatch, entry_signal_id=entry_id, **ledger)
    adapter._trading_client = client
    return client, adapter, audits, entry_id, target


@pytest.mark.parametrize("oco", [False, True])
@pytest.mark.parametrize("long", [True, False])
def test_the_rest_of_the_position_gets_its_stop_and_target_back(
    monkeypatch, long, oco
) -> None:
    client, adapter, audits, entry_id, _ = _bare_remainder(monkeypatch, long=long, oco=oco)

    _run_heal(adapter)

    # The rest of the target reserved the shares, so it has to go first.
    assert client.cancelled == ["target-1"]
    (request,) = client.submitted
    assert _class_text(request) == "oco"
    assert float(request.qty) == HELD
    assert float(request.stop_loss.stop_price) == (141.0 if long else 160.0)
    assert float(request.take_profit.limit_price) == (160.0 if long else 141.0)
    assert str(request.client_order_id).startswith(f"{entry_id}-reprotect-")
    outcomes = [a["detail"].get("outcome") for a in audits]
    assert "oco_replaced_after_partial_take_profit" in outcomes


def test_the_intent_names_the_lost_stop_before_the_target_is_cancelled(monkeypatch) -> None:
    """A crash after the cancel must leave a stop the next pass heals."""
    client, adapter, audits, _, _ = _bare_remainder(monkeypatch)
    seen: list[list[str]] = []
    real_cancel = client.cancel_order_by_id

    def _cancel(order_id: str) -> None:
        seen.append([str(a["target_id"]) for a in audits])
        real_cancel(order_id)

    client.cancel_order_by_id = _cancel
    _run_heal(adapter)
    assert seen and "stop-1" in seen[0]


def test_a_price_through_the_stop_closes_the_rest(monkeypatch) -> None:
    client, adapter, _, _, _ = _bare_remainder(monkeypatch, quote_bid=140.0, quote_ask=140.2)

    _run_heal(adapter)

    assert "target-1" in client.cancelled
    (request,) = client.submitted
    assert float(request.qty) == HELD
    assert getattr(request, "stop_loss", None) is None
    assert getattr(request, "stop_price", None) is None


def test_a_ledger_that_does_not_match_touches_nothing(monkeypatch, caplog) -> None:
    client, adapter, _, _, _ = _bare_remainder(monkeypatch, ledger_qty=ENTRY_QTY)

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.cancelled == []
    assert client.submitted == []
    assert any(reason.startswith("ledger_") for reason in _reasons(caplog))


def test_a_stop_cancelled_beside_an_untouched_target_is_still_only_reported(
    monkeypatch, caplog
) -> None:
    client, adapter, _, _, target = _bare_remainder(monkeypatch, ledger_qty=ENTRY_QTY)
    target.status = "new"
    target.filled_qty = 0.0
    client.positions = [_FakePosition(SYMBOL, ENTRY_QTY)]

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.cancelled == []
    assert client.submitted == []
    assert "canceled_stop_unproven" in _reasons(caplog)


@pytest.mark.parametrize(
    ("event", "order_type", "due"),
    [("partial_fill", "limit", True), ("partial_fill", "stop", False), ("fill", "limit", False)],
)
def test_a_partial_target_fill_makes_the_next_tick_act(
    monkeypatch, event, order_type, due
) -> None:
    _, adapter, _, entry_id, _ = _bare_remainder(monkeypatch)
    adapter._expired_stop_heal_last_run = 1.0

    async def _booked(*_args, **_kwargs) -> None:
        return None

    order = SimpleNamespace(id=str(uuid4()), order_type=order_type, client_order_id="x")
    monkeypatch.setattr(adapter, "_record_bracket_leg_fill", _booked)
    monkeypatch.setattr(adapter, "_maybe_watchdog_exit_reprotection", _booked)
    monkeypatch.setattr(adapter, "_trade_update_fill_order", lambda _d: (event, order, "x"))
    monkeypatch.setattr(adapter, "_parent_signal_id_for_broker_order", lambda _i: entry_id)
    asyncio.run(adapter._on_trade_update(SimpleNamespace()))
    assert (adapter._expired_stop_heal_last_run == float("-inf")) is due
