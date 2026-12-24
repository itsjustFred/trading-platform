"""Issue #632: an exit also releases a protection order that is ``done_for_day``.

Such an order is out for the session and resumes with the next one. An exit that skipped it
sold part of the position and left the full-size stop to resume over the remainder, where it
would sell more than is held.

Two things about real Alpaca are not documented and are therefore both simulated: whether the
order still reserves its shares, and whether the open listing still shows it (the fake hides
it, the harder case). That it can be cancelled is documented: "An order may be canceled
through the API up until the point it reaches a state of either filled, canceled, or expired."
"""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderClass, OrderStatus, OrderType

import live_runner.alpaca_adapter as alpaca_module
import tests.fakes.alpaca as fake_module
from tests.conftest import seed_live_deployments
from tests.fakes.alpaca import FakeAlpacaOrder
from tests.test_alpaca_stop_through_market import (
    DEP,
    OTHER_DEP,
    QTY,
    STOP,
    SYMBOL,
    TARGET,
    _api_error,
    _pages,
    _text,
    _World,
)

EXIT = 100.0
REST = QTY - EXIT
_GONE = {"filled", "canceled", "expired", "rejected", "replaced"}


@pytest.fixture(autouse=True)
def _no_broker_settle_waits(monkeypatch):
    monkeypatch.setattr(alpaca_module, "_EXIT_MARKER_REREAD_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.0)


@pytest.fixture(params=[False, True], ids=["reserves_nothing", "reserves_shares"])
def world(request, isolated_db, monkeypatch):
    """Both answers to "does a ``done_for_day`` order still reserve its shares?"."""
    if request.param:
        monkeypatch.setattr(
            fake_module,
            "_RESERVING_ORDER_STATUSES",
            fake_module._RESERVING_ORDER_STATUSES | {"done_for_day"},
        )
    database = isolated_db[0]
    seed_live_deployments(database, [DEP, OTHER_DEP])
    world = _World(database, monkeypatch, long=True)
    # The real account refuses what is reserved, and never sells into a short.
    world.broker.allow_shorting = False
    return world


def _bracket(world: _World) -> list[FakeAlpacaOrder]:
    """A filled bracket whose stop leg is out for the day."""
    world.rest_bracket()
    stop, target = world.broker.orders[-1].legs
    stop.status = OrderStatus.DONE_FOR_DAY
    return [stop, target]


def _rest(world: _World, order_type: OrderType, order_class: OrderClass, **levels) -> FakeAlpacaOrder:
    order = FakeAlpacaOrder(
        id=str(uuid4()),
        client_order_id=f"{world.entry_id}-reprotect-{uuid4()}",
        symbol=SYMBOL,
        side=world.exit_side,
        order_type=order_type,
        order_class=order_class,
        qty=QTY,
        status=OrderStatus.DONE_FOR_DAY,
        submitted_at=world.broker.now,
        **levels,
    )
    world.broker.orders.append(order)
    return order


def _lone_stop(world: _World) -> list[FakeAlpacaOrder]:
    return [_rest(world, OrderType.STOP, OrderClass.SIMPLE, stop_price=STOP)]


def _oco(world: _World) -> list[FakeAlpacaOrder]:
    """What an earlier partial exit put back; only the parent went out for the day."""
    parent = _rest(world, OrderType.LIMIT, OrderClass.OCO, limit_price=TARGET)
    leg = _rest(world, OrderType.STOP, OrderClass.OCO, stop_price=STOP)
    world.broker.orders.remove(leg)
    leg.status = OrderStatus.HELD
    leg.parent_order_id = parent.id
    parent.legs.append(leg)
    return [parent, leg]


SHAPES = pytest.mark.parametrize("shape", [_bracket, _lone_stop, _oco])


def _exit(world: _World, qty: float) -> None:
    asyncio.run(world.adapter.submit_order(world.exit_signal(qty), qty=qty))


def _resting_stops(world: _World) -> list[float]:
    """The quantity of every stop that can still trigger, now or next session."""
    return [
        float(order.qty)
        for order in world.broker.book()
        if order.stop_price is not None and _text(order.status) not in _GONE
    ]


@SHAPES
def test_a_partial_exit_replaces_a_done_for_day_stop_over_the_remainder(
    world, shape, caplog
) -> None:
    released = shape(world)

    with caplog.at_level(logging.INFO):
        _exit(world, EXIT)
        world.broker.advance(5.0)

    assert world.position == REST
    assert {_text(order.status) for order in released} == {"canceled"}
    assert _resting_stops(world) == [REST]
    placed = world.broker.submissions[-1]
    stop = placed.legs[0] if placed.legs else placed
    assert stop.stop_price == STOP
    assert placed.limit_price == (None if shape is _lone_stop else TARGET)
    assert _pages(caplog) == []


@SHAPES
def test_a_full_exit_leaves_no_done_for_day_stop_behind(world, shape) -> None:
    released = shape(world)

    _exit(world, QTY)
    world.broker.advance(5.0)

    assert world.position == 0.0
    assert {_text(order.status) for order in released} == {"canceled"}
    assert _resting_stops(world) == []


@SHAPES
@pytest.mark.parametrize("answer", ["refused", "never_settles"])
def test_a_done_for_day_stop_that_stays_stops_the_exit(
    world, shape, answer, monkeypatch, caplog
) -> None:
    """Nothing is sold, and the full position keeps exactly its full-size stop."""
    released = shape(world)
    stop = next(order for order in released if order.stop_price is not None)
    real_cancel = world.broker._cancel

    def _cancel(order_id: str) -> None:
        if order_id != stop.id:
            real_cancel(order_id)
        stop.status = OrderStatus.DONE_FOR_DAY
        if order_id == stop.id and answer == "refused":
            raise _api_error(42210000, "order is not cancelable", 422)

    monkeypatch.setattr(world.broker, "_cancel", _cancel)

    with caplog.at_level(logging.INFO), pytest.raises(
        alpaca_module._ExitProtectionCancelPendingError, match=stop.id
    ):
        _exit(world, EXIT)

    assert world.broker.submissions == []
    assert _resting_stops(world) == [QTY]
    assert any("still working" in record.getMessage() for record in _pages(caplog))

    # Neither the maintenance tick nor a restart puts a second stop beside it.
    world.tick()
    world.restart()
    assert world.position == QTY
    assert _resting_stops(world) == [QTY]


def test_a_refused_exit_puts_the_done_for_day_stop_back(world) -> None:
    _bracket(world)
    world.broker.refuse_market.append(_api_error(40310000, "trade denied", 403))

    with pytest.raises(APIError, match="trade denied"):
        _exit(world, EXIT)

    assert world.position == QTY
    assert _resting_stops(world) == [QTY]


def test_a_replacement_done_for_day_on_arrival_counts_as_placed(
    world, monkeypatch, caplog
) -> None:
    """#763, for the exit's own re-placement: no page, and no second stop later."""
    _bracket(world)
    real_submit = world.broker.submit_order

    def _submit(order_data=None):
        order = real_submit(order_data)
        if _text(order.order_type) != "market":
            order.status = OrderStatus.DONE_FOR_DAY
            for leg in order.legs:
                leg.status = OrderStatus.DONE_FOR_DAY
        return order

    monkeypatch.setattr(world.broker, "submit_order", _submit)

    with caplog.at_level(logging.INFO):
        _exit(world, EXIT)
        world.broker.advance(5.0)
        world.restart()
        world.tick()

    assert world.position == REST
    assert _resting_stops(world) == [REST]
    assert _pages(caplog) == []


def test_an_exit_that_is_done_for_day_gets_no_stop_over_its_open_shares(world) -> None:
    """It resumes and sells them: topping up now leaves the stop too large then."""
    # A broker that would take the extra stop, so only the adapter can prevent it.
    world.broker.allow_shorting = True
    _bracket(world)
    signal = world.exit_signal(EXIT)
    asyncio.run(world.adapter.submit_order(signal, qty=EXIT))
    order = next(o for o in world.broker.submissions if _text(o.order_type) == "market")
    # 40 of the 100 are sold; the other 60 follow next session.
    order.status = OrderStatus.DONE_FOR_DAY
    order.filled_qty = 40.0
    world.broker.positions[SYMBOL].qty = QTY - 40.0
    # As after a maintenance replace: otherwise the broker refuses the top-up for its
    # reused client order id, and the test would pass whatever the adapter decides.
    resting = next(o for o in world.broker.submissions if o.legs)
    resting.client_order_id = f"{world.entry_id}-reprotect-{resting.id}"
    row = {
        "signal_id": str(signal.id),
        "symbol": SYMBOL,
        "deployment_id": DEP,
        "broker_order_id": order.id,
        "marker": {
            "side": "sell",
            "stop_price": STOP,
            "stop_limit_price": None,
            "take_profit_price": TARGET,
            "entry_signal_id": world.entry_id,
        },
    }

    assert asyncio.run(world.adapter._recover_exit_reprotection(row)) == "pending"
    assert _resting_stops(world) == [REST]
    # Once it is over, the shares it did not sell do get their stop.
    order.status = OrderStatus.EXPIRED
    assert asyncio.run(world.adapter._recover_exit_reprotection(row)) == "resolved"
    assert sorted(_resting_stops(world)) == [60.0, REST]


def _lost_stop(world: _World) -> None:
    """The position's only recorded stop expired without firing."""
    lost = _rest(world, OrderType.STOP, OrderClass.SIMPLE, stop_price=STOP)
    lost.status = OrderStatus.EXPIRED


def _stop_beside_it(world: _World, *, qty: float | str) -> None:
    """A second stop, out for the day, that nothing ties to our entry."""
    order = _rest(world, OrderType.STOP, OrderClass.SIMPLE, stop_price=STOP - 5.0)
    order.client_order_id = str(uuid4())
    order.qty = qty  # type: ignore[assignment]


@pytest.mark.parametrize(
    ("beside", "placed", "reasons"),
    [
        (None, 1, set()),
        (QTY, 0, set()),
        # Recognised by nothing: too small, or a quantity nobody can read. It still
        # resumes, so a full-size stop beside it would sell more than is held.
        (10.0, 0, {"stop_already_working"}),
        ("n/a", 0, {"stop_already_working"}),
    ],
    ids=["none", "covering", "too_small", "unreadable"],
)
def test_a_lost_stop_beside_a_done_for_day_one(
    world, caplog, beside, placed, reasons
) -> None:
    """Healed only while no other stop rests, as with a working stop."""
    # A broker that would take a second stop, so only the adapter can prevent it.
    world.broker.allow_shorting = True
    _lost_stop(world)
    if beside is not None:
        _stop_beside_it(world, qty=beside)

    with caplog.at_level(logging.INFO):
        world.tick()

    assert len(world.broker.submissions) == placed
    alerts = {
        str(record.data.get("reason"))
        for record in caplog.records
        if (getattr(record, "data", None) or {}).get("alert") == "expired_entry_stop_heal"
    }
    assert alerts == reasons


@pytest.mark.parametrize("rests", [True, False])
def test_a_canceled_stop_is_only_reported_when_no_done_for_day_stop_rests(
    world, caplog, rests
) -> None:
    canceled = _rest(world, OrderType.STOP, OrderClass.SIMPLE, stop_price=STOP)
    canceled.status = OrderStatus.CANCELED
    if rests:
        _lone_stop(world)

    with caplog.at_level(logging.INFO):
        world.tick()

    assert ("canceled_stop_unproven" in caplog.text) is not rests
    assert world.broker.submissions == []
