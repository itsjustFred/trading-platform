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

import live_runner.alpaca_adapter as alpaca_module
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
    async def _booked(*_args, **_kwargs) -> None:
        return None

    order = SimpleNamespace(
        id=str(uuid4()), order_type=order_type, client_order_id="x", symbol=SYMBOL
    )
    monkeypatch.setattr(adapter, "_record_bracket_leg_fill", _booked)
    monkeypatch.setattr(adapter, "_maybe_watchdog_exit_reprotection", _booked)
    monkeypatch.setattr(adapter, "_trade_update_fill_order", lambda _d: (event, order, "x"))
    monkeypatch.setattr(adapter, "_parent_signal_id_for_broker_order", lambda _i: entry_id)
    asyncio.run(adapter._on_trade_update(SimpleNamespace()))
    assert adapter._partial_target_pending == ({SYMBOL} if due else set())


def test_a_slow_cancel_does_not_delay_the_close(monkeypatch) -> None:
    """The close waits for the target to leave the book instead of giving up."""
    client, adapter, _, _, target = _bare_remainder(
        monkeypatch, quote_bid=140.0, quote_ask=140.2
    )
    reads = 0
    real_book = adapter._working_book_on_symbol

    async def _book(*args):
        nonlocal reads
        if client.cancelled:
            reads += 1
            if reads < 3:
                return [target]
        return await real_book(*args)

    monkeypatch.setattr(adapter, "_working_book_on_symbol", _book)
    _run_heal(adapter)
    assert [float(request.qty) for request in client.submitted] == [HELD]


@pytest.mark.parametrize(("qty", "alerted"), [(HELD, False), (10.0, True)])
def test_nothing_is_placed_beside_a_stop_that_is_done_for_the_day(
    monkeypatch, caplog, qty, alerted
) -> None:
    client, adapter, _, _, _ = _bare_remainder(monkeypatch)
    client.parents.append(
        _FakeOrder(
            "resumes-1", SYMBOL, "sell", order_type="stop", qty=qty, stop_price=141.0,
            status="done_for_day",
        )
    )
    with caplog.at_level("ERROR"):
        _run_heal(adapter)
    assert client.cancelled == []
    assert client.submitted == []
    assert ("stop_already_working" in _reasons(caplog)) is alerted


def test_a_small_stop_of_another_bracket_does_not_hide_the_bare_shares(
    monkeypatch, caplog
) -> None:
    client, adapter, _, entry_id, _ = _bare_remainder(monkeypatch)
    client.orders.append(
        _FakeOrder(
            "other-1", SYMBOL, "sell", order_type="stop", qty=10.0, stop_price=141.0,
            client_order_id=f"{entry_id}-reprotect-other",
        )
    )
    with caplog.at_level("ERROR"):
        _run_heal(adapter)
    assert client.cancelled == []
    assert "partial_target_uncovered" in _reasons(caplog)


@pytest.mark.parametrize("status", ["new", "done_for_day"])
def test_the_target_counts_by_its_fill_not_by_its_status(monkeypatch, status) -> None:
    client, adapter, _, _, target = _bare_remainder(monkeypatch)
    target.status = status
    _run_heal(adapter)
    assert client.cancelled == ["target-1"]
    (request,) = client.submitted
    assert float(request.qty) == HELD
    assert float(request.take_profit.limit_price) == 160.0


def test_a_small_attributed_stop_done_for_the_day_does_not_hide_the_bare_shares(
    monkeypatch, caplog
) -> None:
    client, adapter, _, entry_id, _ = _bare_remainder(monkeypatch)
    client.parents.append(
        _FakeOrder(
            "resumes-1", SYMBOL, "sell", order_type="stop", qty=10.0, stop_price=141.0,
            status="done_for_day", client_order_id=f"{entry_id}-reprotect-other",
        )
    )
    with caplog.at_level("ERROR"):
        _run_heal(adapter)
    assert client.cancelled == []
    assert "partial_target_uncovered" in _reasons(caplog)


def test_a_blocked_remainder_is_tried_again_on_the_next_tick(monkeypatch) -> None:
    """The ledger can lag the fill; five minutes without a stop is too long."""
    client, adapter, _, _, _ = _bare_remainder(monkeypatch, ledger_qty=ENTRY_QTY)
    _run_heal(adapter)
    assert client.submitted == []
    monkeypatch.setattr(
        "live_runner.alpaca_adapter.get_account_net_filled_qty_by_deployment",
        lambda _account, _symbol: {"dep-1": HELD},
    )
    asyncio.run(adapter.maintain_protective_stops())
    assert [float(request.qty) for request in client.submitted] == [HELD]
    assert adapter._partial_target_pending == set()


def test_a_fill_during_a_pass_is_not_forgotten(monkeypatch) -> None:
    client, adapter, _, _, _ = _bare_remainder(monkeypatch)
    real_submit = client.submit_order

    def _submit(*args, **kwargs):
        adapter._partial_target_pending.add("OTHER")
        return real_submit(*args, **kwargs)

    client.submit_order = _submit
    _run_heal(adapter)
    assert len(client.submitted) == 1
    assert adapter._partial_target_pending == {"OTHER"}


def test_a_busy_account_lock_keeps_the_symbol_due(monkeypatch) -> None:
    client, adapter, _, _, _ = _bare_remainder(monkeypatch)

    def _busy(*_args, **_kwargs):
        raise alpaca_module.AccountOrderLockTimeoutError("busy")

    monkeypatch.setattr(alpaca_module, "account_order_placement", _busy)
    _run_heal(adapter)
    assert client.submitted == []
    assert adapter._partial_target_pending == {SYMBOL}


def test_a_failed_scan_keeps_the_symbol_due(monkeypatch) -> None:
    _, adapter, _, _, _ = _bare_remainder(monkeypatch)
    adapter._partial_target_pending = {SYMBOL}

    async def _fails(_client):
        raise RuntimeError("listing failed")

    monkeypatch.setattr(adapter, "_scan_protective_maintenance", _fails)
    _run_heal(adapter)
    assert adapter._partial_target_pending == {SYMBOL}


def test_a_target_whose_id_cannot_be_read_is_reported(monkeypatch, caplog) -> None:
    client, adapter, _, _, target = _bare_remainder(monkeypatch)
    target.id = None
    with caplog.at_level("ERROR"):
        _run_heal(adapter)
    assert client.cancelled == []
    assert client.submitted == []
    assert "partial_target_unreadable" in _reasons(caplog)
