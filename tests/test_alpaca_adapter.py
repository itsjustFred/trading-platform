"""Alpaca control-plane behaviour, against a fake trading client.

The ordering tested here is the whole point of the STOPPED path: attached SL/TP
legs must survive the entry-cancel sweep, because the flatten runs afterwards and
a failed flatten must not leave a naked position.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from alpaca.common.exceptions import APIError

import live_runner.daemon as daemon
from live_runner import alpaca_adapter as alpaca_module
from live_runner.account_order_lock import ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS
from live_runner.alpaca_adapter import (
    _ALPACA_HELD_LEG_LOOKUP_LIMIT,
    AlpacaLiveAdapter,
    _alpaca_market_data_start,
    _covered_exit_protection_qty,
    _order_legs,
)
from live_runner.base_adapter import ProtectiveStop, is_order_not_submitted
from live_runner.runtime import current_runtime
from live_runner.shutdown import ShutdownCoordinator
from shared.models import LiveAccountConfig, LiveSignal
from shared.money import MoneyParseError


@dataclass
class _FakeOrder:
    id: str
    symbol: str
    side: str
    order_type: str = "limit"
    order_class: str = "simple"
    qty: float = 0.0
    stop_price: float | None = None
    limit_price: float | None = None
    status: object = "new"
    legs: list["_FakeOrder"] = field(default_factory=list)
    submitted_at: datetime | None = None
    #: What the broker reports as filled. ``object`` so a test can model a row the
    #: adapter cannot read (a cancelled partial fill carries a quantity, an order
    #: that never filled reads as zero, and a broker that cannot be asked says
    #: something that is not a number).
    filled_qty: object = 0.0
    client_order_id: str = ""


@dataclass
class _FakePosition:
    symbol: str
    qty: float
    avg_entry_price: float = 1.0
    current_price: float = 1.0
    unrealized_pl: float = 0.0


_TERMINAL_ORDER_STATUSES = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}

#: The protective sweeps' "gone" boundary is narrower than the adapter's
#: terminal set: ``done_for_day`` is terminal for order-state readers but
#: resumes with the next session, so a leg in that state can still fill and
#: must keep resting for the flatten verify and the orphan sweep.
_SWEEP_GONE_LEG_STATUSES = {"filled", "canceled", "expired", "rejected", "replaced"}

#: Every other status alpaca-py can report, which is every status the sweeps
#: still treat as resting: ``done_for_day`` is terminal elsewhere but resumes
#: next session, so it rests here too. This is the mirror of the boundary
#: ``live_runner.alpaca_adapter`` defines (see
#: ``test_the_sweep_boundaries_match_the_adapter``, which fails when either
#: copy is edited alone). Written out rather than derived from the production
#: set, so adding a status *there* has to be decided here too. The shared
#: broker fake carries its own copy; that one is tied back to the adapter's in
#: ``tests/fakes/test_alpaca.py``, where a contract test is allowed to import
#: the fakes.
_NON_TERMINAL_LEG_STATUSES = frozenset(
    {
        "accepted",
        "accepted_for_bidding",
        "calculated",
        "done_for_day",
        "held",
        "new",
        "partially_filled",
        "pending_cancel",
        "pending_new",
        "pending_replace",
        "pending_review",
        "stopped",
        "suspended",
    }
)


@pytest.fixture
def production_cancel_waits() -> None:
    """Request this to keep the adapter's real cancel-wait intervals in a test."""


@pytest.fixture(autouse=True)
def _short_cancel_waits(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the pause between cancel re-reads, never the number of re-reads.

    A fake broker answers the same after half a second as after a millisecond, so
    the real pauses only cost wall time: 86 s of this file's 102 s. The attempt
    counts stay as in production, and
    ``test_the_verify_window_itself_covers_papers_settle_lag`` and
    ``test_the_cancel_confirm_budget_is_ten_seconds`` pin the real durations.
    """
    if "production_cancel_waits" in request.fixturenames:
        return
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.001)


def _status_text(order: object) -> str:
    raw = getattr(order, "status", "")
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _side_text(order_data: object) -> str:
    raw = getattr(order_data, "side", "")
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _class_text(order_data: object) -> str:
    raw = getattr(order_data, "order_class", "")
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _type_text(order_data: object) -> str:
    raw = getattr(order_data, "type", "")
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _legless(order: _FakeOrder) -> _FakeOrder:
    """``order`` as a non-nested listing returns it: no legs attached."""
    if not getattr(order, "legs", None):
        return order
    if isinstance(order, _FakeOrder):
        return replace(order, legs=[])
    try:
        clone = SimpleNamespace(**vars(order))
    except TypeError:
        return order
    clone.legs = []
    return clone


class _FakeTradingClient:
    """A broker double that enforces Alpaca's quantity-reservation rule.

    A close is refused while any reducing-side order on the symbol still holds
    the position's quantity. That refusal is the whole reason the flatten has
    to cancel the protections first, so the double has to reproduce it - a
    double that closes regardless would let a broken ordering pass its test.
    """

    def __init__(
        self,
        *,
        orders: list[_FakeOrder] | None = None,
        positions: list[_FakePosition] | None = None,
        parents: list[_FakeOrder] | None = None,
        close_error: Exception | None = None,
        submit_error: Exception | None = None,
        cancel_settles: bool = True,
        faithful_leg_nesting: bool = False,
    ) -> None:
        # Alpaca keeps an accepted cancel in the book as ``pending_cancel`` until
        # it settles; ``cancel_settles=False`` reproduces that window.
        self.cancel_settles = cancel_settles
        # ``faithful_leg_nesting=True`` reproduces the real broker's nesting
        # rules: legs come back only on a ``nested=True`` request (or the
        # ``status=all`` listing), never on a flat ``status=open`` listing or
        # a flat ``get_order_by_id``. The default keeps the legacy shape the
        # rest of the suite was written against.
        self.faithful_leg_nesting = faithful_leg_nesting
        self.orders = list(orders or [])
        # Filled bracket parents: listed only by ``status=all``, with their legs
        # nested, and never by ``status=open`` (#245).
        self.parents = list(parents or [])
        self.positions = list(positions or [])
        self.cancelled: list[str] = []
        self.close_calls: list[str] = []
        self.submitted: list[object] = []
        self.close_error = close_error
        self.submit_error = submit_error
        self.account = SimpleNamespace(
            cash=100_000.0, equity=100_000.0, currency="USD", multiplier="2"
        )
        self.order_filters: list[object] = []
        self.history: dict[str, _FakeOrder] = {}

    def get_account(self):
        return self.account

    def get_orders(self, filter=None):  # noqa: A002 - mirrors alpaca-py
        # alpaca-py's server-side default page size is 50.
        limit = getattr(filter, "limit", None) or 50
        self.last_order_filter = filter
        self.order_filters.append(filter)
        status = str(getattr(getattr(filter, "status", None), "value", "") or "").lower()
        symbols = getattr(filter, "symbols", None)
        nested = bool(getattr(filter, "nested", False))
        if status == "all":
            # ``status=all``: filled parents come back with their legs nested.
            result = list(self.orders) + list(self.parents)
        else:
            # ``status=open``: top-level working orders only, legs never included.
            result = [
                order
                for order in self.orders
                if _status_text(order) not in _TERMINAL_ORDER_STATUSES
            ]
            if self.faithful_leg_nesting and not nested:
                result = [_legless(order) for order in result]
        if symbols:
            wanted = {str(symbol).strip().upper() for symbol in symbols}
            result = [
                order
                for order in result
                if str(getattr(order, "symbol", "") or "").strip().upper() in wanted
            ]
        until = getattr(filter, "until", None)
        after = getattr(filter, "after", None)
        if until is not None:
            result = [
                order
                for order in result
                if getattr(order, "submitted_at", None) is None
                or order.submitted_at <= until
            ]
        if after is not None:
            result = [
                order
                for order in result
                if getattr(order, "submitted_at", None) is None
                or order.submitted_at >= after
            ]
        return result[:limit]

    def get_order_by_id(self, order_id: str, request: object = None):
        # ``GetOrderByIdRequest(nested=True)`` is the only shape that returns
        # a parent's legs; the flat fetch carries the order without them.
        nested = not self.faithful_leg_nesting or bool(
            getattr(request, "nested", False)
        )
        for order in (*self.orders, *self.parents, *self.history.values()):
            if getattr(order, "id", None) == order_id:
                if nested or not _order_legs(order):
                    return order
                return _legless(order)
        for order in (*self.orders, *self.parents, *self.history.values()):
            for leg in _order_legs(order):
                if getattr(leg, "id", None) == order_id:
                    return leg
        raise RuntimeError(f"404: order {order_id} not found")

    def get_all_positions(self):
        return list(self.positions)

    def _mark_cancelled(self, order: _FakeOrder) -> None:
        if self.cancel_settles:
            order.status = "canceled"
            self.orders = [item for item in self.orders if item is not order]
            # A terminal order stays readable by id, as on the real broker.
            self.history[order.id] = order
            return
        order.status = "pending_cancel"

    def _cancel_nested(self, order_id: str) -> bool:
        for order in self.orders:
            for leg in order.legs:
                if leg.id == order_id:
                    self._settle_or_pending(leg)
                    # OCO cascade: the group's remaining WORKING orders go
                    # with it - sibling legs (``new`` counts: the TP leg of
                    # a bracket rests as a plain open order), and an ``oco``
                    # parent (which IS the take-profit order).
                    for sibling in order.legs:
                        if sibling is not leg and _working(sibling):
                            self._settle_or_pending(sibling)
                    if _class_text(order) == "oco" and _working(order):
                        self._mark_cancelled(order)
                    return True
        return False

    def _settle_or_pending(self, order: _FakeOrder) -> None:
        if self.cancel_settles:
            order.status = "canceled"
        else:
            order.status = "pending_cancel"

    def _cancel_parent_leg(self, order_id: str) -> bool:
        """Cancel a leg resting under a ``parents`` entry (OCO cascade too)."""
        for parent in self.parents:
            for leg in parent.legs:
                if leg.id != order_id:
                    continue
                self._settle_or_pending(leg)
                for sibling in parent.legs:
                    if sibling is not leg and _working(sibling):
                        self._settle_or_pending(sibling)
                return True
        return False

    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        for order in self.orders:
            if order.id == order_id:
                self._mark_cancelled(order)
                # Alpaca cascades a parent cancel onto its legs; the double
                # settles them the same way so a re-protection that waits
                # for terminal legs sees the real broker's shape.
                for leg in _order_legs(order):
                    self._settle_or_pending(leg)
                return
        if self._cancel_nested(order_id):
            return
        if self._cancel_parent_leg(order_id):
            return
        raise RuntimeError(f"order {order_id} not found")

    def get_order_by_client_id(self, client_order_id: str):
        for order in (*self.orders, *self.parents, *self.history.values()):
            if getattr(order, "client_order_id", "") == client_order_id:
                return order
            for leg in _order_legs(order):
                if getattr(leg, "client_order_id", "") == client_order_id:
                    return leg
        raise RuntimeError(f"404: no order with client_order_id {client_order_id}")

    def _working_orders(self, symbol: str) -> list[_FakeOrder]:
        return [
            order
            for order in self.orders
            if order.symbol == symbol and _status_text(order) not in _TERMINAL_ORDER_STATUSES
        ]

    def _reserved_qty(self, symbol: str) -> float:
        position = next((item for item in self.positions if item.symbol == symbol), None)
        if position is None:
            return 0.0
        side = "sell" if position.qty > 0 else "buy"
        reserved = sum(
            abs(order.qty)
            for order in self._working_orders(symbol)
            if order.side == side and "market" not in order.order_type
        )
        # A bracket's held stop leg reserves the same shares its take-profit
        # sibling does (OCO): count it once via the parent, not twice. The leg
        # can sit under a filled order in ``orders`` or under a filled parent in
        # ``parents``; only while it rests - a filled or settled leg reserves
        # nothing. A leg can arrive without its own symbol, and the parent it
        # rests under is what places it: the reservation is on the position's
        # symbol either way.
        for order in self.orders:
            if _status_text(order) != "filled" or order.symbol != symbol:
                continue
            for leg in order.legs:
                if (
                    _status_text(leg) == "held"
                    and leg.side == side
                    and "market" not in leg.order_type
                ):
                    reserved += abs(leg.qty)
        for parent in self.parents:
            if str(getattr(parent, "status", "new")).lower() != "filled":
                continue
            reserved += sum(
                abs(leg.qty)
                for leg in (getattr(parent, "legs", []) or [])
                if (leg.symbol or parent.symbol) == symbol
                and leg.side == side
                and _resting(leg)
            )
        return reserved

    def close_position(self, symbol: str, close_options=None):
        self.close_calls.append(symbol)
        if self.close_error is not None:
            raise self.close_error
        if self._reserved_qty(symbol) > 0:
            raise RuntimeError("insufficient qty available for order to be filled")
        self.positions = [item for item in self.positions if item.symbol != symbol]
        return SimpleNamespace(id=str(uuid4()), symbol=symbol)

    def _fill_market_order(self, order_data: object) -> None:
        """A market order fills at once in the double; reduce the position."""
        symbol = str(order_data.symbol)
        side = _side_text(order_data)
        qty = abs(float(order_data.qty))
        for index, position in enumerate(self.positions):
            if position.symbol != symbol:
                continue
            if side == "sell" and position.qty > 0:
                position.qty = max(position.qty - qty, 0.0)
            elif side == "buy" and position.qty < 0:
                position.qty = min(position.qty + qty, 0.0)
            if abs(position.qty) <= 1e-9:
                self.positions.pop(index)

    def submit_order(self, order_data):
        if self.submit_error is not None:
            raise self.submit_error
        self.submitted.append(order_data)
        order_class = _class_text(order_data)
        order_type = _type_text(order_data)
        side = _side_text(order_data)
        symbol = str(order_data.symbol)
        qty = abs(float(order_data.qty))
        if order_class == "oco":
            take_profit = getattr(order_data, "take_profit", None)
            stop_loss = getattr(order_data, "stop_loss", None)
            tp_price = (
                float(take_profit.limit_price)
                if take_profit is not None and take_profit.limit_price is not None
                else None
            )
            sl_price = (
                float(stop_loss.stop_price)
                if stop_loss is not None and stop_loss.stop_price is not None
                else None
            )
            sl_limit = (
                float(stop_loss.limit_price)
                if stop_loss is not None and getattr(stop_loss, "limit_price", None) is not None
                else None
            )
            # Alpaca's real OCO shape: the parent IS the take-profit order
            # (a limit order carrying limit_price); the stop-loss is its only
            # leg, with a broker-assigned client order id of its own.
            parent = _FakeOrder(
                id=str(uuid4()),
                symbol=symbol,
                side=side,
                order_type="limit",
                order_class="oco",
                qty=qty,
                limit_price=tp_price,
                status="new",
                legs=[
                    _FakeOrder(
                        id=str(uuid4()),
                        symbol=symbol,
                        side=side,
                        order_type="stop_limit" if sl_limit is not None else "stop",
                        order_class="oco",
                        qty=qty,
                        stop_price=sl_price,
                        limit_price=sl_limit,
                        status="held",
                    ),
                ],
            )
            self.orders.append(parent)
            return SimpleNamespace(id=parent.id, symbol=symbol, status="new")
        if order_type == "market":
            position = next(
                (item for item in self.positions if item.symbol == symbol), None
            )
            if position is not None:
                reducing = (side == "sell" and position.qty > 0) or (
                    side == "buy" and position.qty < 0
                )
                if reducing:
                    available = abs(position.qty) - self._reserved_qty(symbol)
                    if qty > available + 1e-9:
                        self.submitted.pop()
                        raise RuntimeError(
                            "insufficient qty available for order to be filled"
                        )
            order = _FakeOrder(
                id=str(uuid4()),
                symbol=symbol,
                side=side,
                order_type="market",
                qty=qty,
                status="filled",
                filled_qty=qty,
            )
            self.orders.append(order)
            self._fill_market_order(order_data)
            return SimpleNamespace(id=order.id, symbol=symbol, status="filled")
        order = _FakeOrder(
            id=str(uuid4()),
            symbol=symbol,
            side=side,
            order_type="stop" if order_type == "stop" else "limit",
            qty=qty,
            stop_price=(
                float(order_data.stop_price)
                if getattr(order_data, "stop_price", None) is not None
                else None
            ),
            limit_price=(
                float(order_data.limit_price)
                if getattr(order_data, "limit_price", None) is not None
                else None
            ),
        )
        self.orders.append(order)
        return SimpleNamespace(id=order.id, symbol=order.symbol, status="new")


class _BracketPositionClient(_FakeTradingClient):
    """Alpaca's recorded bracket shape after the entry fills (issue #245).

    Paper probe 2026-11-16: on a fresh bracket the take-profit leg is ``new`` and
    is the only thing any ``status=open`` listing returns, while the stop leg stays
    ``held`` and is reachable only under the filled parent in a ``status=all``
    listing.

    Paper probe 2026-11-20: cancelling the take profit takes the stop leg with it,
    and both then read back by id as ``canceled`` - still there, terminal, not
    working. So a cancel that removes an order here marks it ``canceled`` rather
    than deleting it, and it refuses the cancel of an order that is already
    terminal. ``oco_siblings=False`` models a broker that leaves the sibling
    working; a sweep has to cope with both.
    """

    def __init__(
        self,
        *,
        positions: list[_FakePosition] | None = None,
        qty: float = 10.0,
        stop_price: float = 95.0,
        oco_siblings: bool = True,
        take_profit_filled: bool = False,
        **kwargs,
    ) -> None:
        stop = _FakeOrder(
            "sl-leg",
            "AAPL",
            "sell",
            order_type="stop",
            order_class="bracket",
            qty=qty,
            status="held",
            stop_price=stop_price,
        )
        take_profit = _FakeOrder(
            "tp-leg",
            "AAPL",
            "sell",
            order_type="limit",
            order_class="bracket",
            qty=qty,
            status="filled" if take_profit_filled else "new",
        )
        parent = _FakeOrder(
            "parent",
            "AAPL",
            "buy",
            order_type="market",
            order_class="bracket",
            status="filled",
            legs=[take_profit, stop],
        )
        super().__init__(
            orders=[] if take_profit_filled else [take_profit],
            positions=positions,
            parents=[parent],
            **kwargs,
        )
        self.parent = parent
        self.oco_siblings = oco_siblings
        # Every order this broker ever held, which is what get_order_by_id answers from:
        # a terminal order is still readable, the paper probe showed.
        self.history = {order.id: order for order in (parent, take_profit, stop)}

    def cancel_order_by_id(self, order_id: str) -> None:
        order = self.history.get(order_id)
        if order is not None and not _working(order):
            # A non-working order cannot be cancelled, and the broker says so rather
            # than accepting it silently.
            self.cancelled.append(order_id)
            raise RuntimeError(f"422: order {order_id} is not cancelable")
        if order is None:
            self.cancelled.append(order_id)
            raise RuntimeError(f"404: order {order_id} is not working")
        self.cancelled.append(order_id)
        if not self.cancel_settles:
            order.status = "pending_cancel"
            return
        order.status = "canceled"
        self.orders = [item for item in self.orders if item.id != order_id]
        if self.oco_siblings and order in self.parent.legs:
            # The bracket is an OCO pair: the sibling goes with it, as it did in the
            # paper probe - and it stays readable, as canceled.
            for leg in self.parent.legs:
                leg.status = "canceled"

    def get_order_by_id(self, order_id: str):
        order = self.history.get(order_id)
        if order is None:
            raise RuntimeError(f"404: order {order_id} not found")
        return order


class _FullHeldLegPageClient(_FakeTradingClient):
    """A history that never runs out: every page comes back full."""

    def get_orders(self, filter=None):  # noqa: A002 - mirrors alpaca-py
        status = str(getattr(getattr(filter, "status", None), "value", "open")).lower()
        if status == "open":
            return list(self.orders)
        self.order_filters.append(filter)
        cursor = getattr(filter, "until", None) or datetime(
            2026, 11, 20, 21, 0, tzinfo=timezone.utc
        )
        if cursor.tzinfo is None:
            cursor = cursor.replace(tzinfo=timezone.utc)
        return [
            _FakeOrder(
                f"old-{index}",
                "AAPL",
                "buy",
                status="filled",
                submitted_at=cursor - timedelta(seconds=index + 1),
            )
            for index in range(_ALPACA_HELD_LEG_LOOKUP_LIMIT)
        ]


def _status_all_requests(client: _FakeTradingClient) -> list[object]:
    """Every ``status=all`` listing made, so a test can pin the request shape."""
    return [
        request
        for request in client.order_filters
        if str(getattr(getattr(request, "status", None), "value", "open")).lower() == "all"
    ]


#: Statuses no further cancel can be sent for. A ``filled`` order has nothing left to
#: cancel; a ``partially_filled`` one still has, which is why it is not in this set. These
#: are alpaca-py 0.44.0's real states - there is no "done" (the end-of-day one is
#: ``done_for_day``, and it resumes the next session, so it is not terminal here either).
_TERMINAL_STATUSES = frozenset({"canceled", "expired", "rejected", "filled"})


def _working(order: object) -> bool:
    """Whether a cancel can still be sent for this order."""
    return str(getattr(order, "status", "new")).strip().lower() not in _TERMINAL_STATUSES


def _resting(order: object) -> bool:
    """Whether a leg still holds a position's quantity (the general terminal set).

    This one models the *broker's* reservation rule - what a close is refused
    over - so it reads the general ``_TERMINAL_ORDER_STATUSES``. The sweeps'
    resting boundary is the narrower-one-status ``_SWEEP_GONE_LEG_STATUSES``
    below: ``done_for_day`` does not reserve quantity today, but it resumes
    next session, so the sweeps still rest it.
    """
    return (
        str(getattr(order, "status", "new")).strip().lower()
        not in _TERMINAL_ORDER_STATUSES
    )


def _open_listing_count(client: _FakeTradingClient) -> int:
    """How many ``status=open`` listings the sweeps paid for.

    ``_working_book_on_symbol`` and ``_list_working_book`` each make one
    ``status=open`` page (and one ``status=all`` page) per poll of their
    verify window, so this counts how many polls a flatten or sweep actually
    ran rather than one read and a verdict (#606 mutation survivor).
    """
    return len(
        [
            request
            for request in client.order_filters
            if str(getattr(getattr(request, "status", None), "value", "open")).lower()
            != "all"
        ]
    )


def _adapter(client: _FakeTradingClient) -> AlpacaLiveAdapter:
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)
    adapter._connected = True
    adapter._trading_client = client
    return adapter


def test_cancel_open_orders_accepts_pending_cancel_as_success() -> None:
    # Found on paper: a cancel Alpaca accepted was still listed as pending_cancel on
    # the immediate re-read and came back as failed=(<id>,).
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy")], cancel_settles=False
    )

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert client.cancelled == ["entry-1"]
    assert outcome.failed == ()
    assert outcome.completed == 1
    assert outcome.complete is True
    # ...but the order may still fill in a cancel/fill race, so it is carried out.
    assert outcome.pending_cancel == ("entry-1",)


def test_cancel_open_orders_reports_no_pending_cancel_when_cancels_settle() -> None:
    client = _FakeTradingClient(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert outcome.complete is True
    assert outcome.pending_cancel == ()


def test_cancel_open_orders_accepts_enum_valued_pending_cancel() -> None:
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy")], cancel_settles=False
    )
    original = client.cancel_order_by_id

    def cancel(order_id: str) -> None:
        original(order_id)
        for order in client.orders:
            order.status = SimpleNamespace(value="pending_cancel")  # alpaca-py enum shape

    client.cancel_order_by_id = cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert outcome.failed == ()


def test_cancel_open_orders_still_reports_a_cancel_the_broker_dropped(
    monkeypatch,
) -> None:
    # A cancel that was "accepted" but left the order live (status still new) is a
    # real failure and must keep being reported - once the settle bound is over.
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _FakeTradingClient(orders=[_FakeOrder("entry-1", "AAPL", "buy")])
    client.cancel_order_by_id = lambda order_id: client.cancelled.append(order_id)  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert outcome.failed == ("entry-1",)
    assert outcome.complete is False
    assert outcome.pending_cancel == ()
    # The verdict comes after the whole settle window, not after one read.
    assert _open_listing_count(client) >= alpaca_module._CANCEL_VERIFY_ATTEMPTS


def test_cancel_open_orders_waits_out_an_accepted_cancel_still_listed_as_new(
    monkeypatch,
) -> None:
    """#622: paper keeps an accepted cancel listed as ``new`` until it settles.

    The order is still ``new`` on the first re-read and gone on the next one.
    One read alone reported it as ``failed``; the sweep now re-reads inside
    the same settle bound the flatten and ``cancel_orders`` verifies use.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _FakeTradingClient(orders=[_FakeOrder("entry-1", "AAPL", "buy")])
    state = {"accepted": False, "reads": 0}

    def accept(order_id: str) -> None:
        client.cancelled.append(order_id)
        state["accepted"] = True

    original_get = client.get_orders

    def get_orders(filter=None):  # noqa: A002 - mirrors alpaca-py
        if state["accepted"]:
            state["reads"] += 1
            if state["reads"] == 2:
                client._mark_cancelled(client.orders[0])
        return original_get(filter)

    client.cancel_order_by_id = accept  # type: ignore[method-assign]
    client.get_orders = get_orders  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert client.cancelled == ["entry-1"]
    assert outcome.failed == ()
    assert outcome.pending_cancel == ()
    assert outcome.complete is True
    assert state["reads"] == 2


def test_cancel_open_orders_reports_an_uncancelled_pending_cancel_order() -> None:
    # An order this sweep never cancelled (it appeared between the two reads) and
    # that sits in pending_cancel is not vouched for: the sweep is incomplete.
    client = _FakeTradingClient(orders=[_FakeOrder("entry-1", "AAPL", "buy")])
    stranger = _FakeOrder("stranger-1", "MSFT", "buy")
    stranger.status = "pending_cancel"
    reads = {"n": 0}
    original_get = client.get_orders

    def get_orders(filter=None):  # noqa: A002 - mirrors alpaca-py
        reads["n"] += 1
        result = original_get(filter)
        return [*result, stranger] if reads["n"] > 1 else result

    client.get_orders = get_orders  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert client.cancelled == ["entry-1"]
    assert outcome.failed == ("stranger-1",)
    assert outcome.complete is False


def test_cancel_open_orders_does_not_excuse_pending_cancel_after_refused_cancel() -> None:
    client = _FakeTradingClient(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    def refuse(order_id: str) -> None:
        client.orders[0].status = "pending_cancel"
        raise RuntimeError("refused")

    client.cancel_order_by_id = refuse  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert "entry-1" in outcome.failed
    assert outcome.complete is False


def test_cancel_open_orders_treats_refused_recancel_of_pending_cancel_as_pending() -> None:
    # An order that an earlier pass already cancelled is still pending_cancel. If the
    # broker refuses the repeat cancel, the order is still on its way out: it is
    # reported as pending_cancel (fail closed, retried), not as a failed sweep that
    # hides the cancel that was accepted.
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy", status="pending_cancel")]
    )

    def refuse(order_id: str) -> None:
        client.cancelled.append(order_id)
        raise RuntimeError("422: order is already pending cancel")

    client.cancel_order_by_id = refuse  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert client.cancelled == ["entry-1"]
    assert outcome.failed == ()
    assert outcome.unidentified == ()
    assert outcome.completed == 0
    assert outcome.pending_cancel == ("entry-1",)


def test_cancel_open_orders_accepts_mixed_case_pending_cancel_status() -> None:
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy")], cancel_settles=False
    )
    original = client.cancel_order_by_id

    def cancel(order_id: str) -> None:
        original(order_id)
        client.orders[0].status = " Pending_Cancel "

    client.cancel_order_by_id = cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert outcome.failed == ()


def test_cancel_open_orders_accepts_dotted_enum_render_of_pending_cancel() -> None:
    # An enum-like status without ``.value`` renders as ``orderstatus.pending_cancel``.
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy")], cancel_settles=False
    )
    original = client.cancel_order_by_id

    def cancel(order_id: str) -> None:
        original(order_id)
        client.orders[0].status = "OrderStatus.PENDING_CANCEL"

    client.cancel_order_by_id = cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert outcome.failed == ()


def test_cancel_open_orders_leaves_attached_sl_tp_alone() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("entry-1", "AAPL", "buy"),
            _FakeOrder("sl-1", "AAPL", "sell", order_type="stop"),
            _FakeOrder("tp-1", "AAPL", "sell", order_type="limit"),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    outcome = asyncio.run(_adapter(client).cancel_open_orders())

    assert outcome.complete is True
    assert client.cancelled == ["entry-1"]
    assert [order.id for order in client.orders] == ["sl-1", "tp-1"]


def test_fake_refuses_a_close_while_protections_reserve_the_quantity() -> None:
    """The double reproduces the broker rule the flatten has to work around.

    Without this refusal the flatten tests would pass on any ordering, including
    the one that keeps the SL/TP working and is therefore never executed.
    """
    client = _FakeTradingClient(
        orders=[_FakeOrder("sl-1", "AAPL", "sell", order_type="stop", qty=10.0)],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    with pytest.raises(RuntimeError, match="insufficient qty"):
        client.close_position("AAPL")

    client.cancel_order_by_id("sl-1")
    client.close_position("AAPL")

    assert client.positions == []


def test_flatten_cancels_protections_before_closing() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
            _FakeOrder("tp-1", "AAPL", "sell", order_type="limit", qty=10.0),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    # The legs go first, and only then is the position closed.
    assert client.cancelled == ["sl-1", "tp-1"]
    assert client.close_calls == ["AAPL"]
    assert client.positions == []


def test_refused_close_restores_the_stop_it_cancelled() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
            _FakeOrder("tp-1", "AAPL", "sell", order_type="limit", qty=10.0),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to close"),
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert any(item.startswith("AAPL:close:") for item in outcome.failed)
    # The position survived; the stop that was cancelled to unblock the close is
    # back on it, at the price the strategy had chosen.
    restored = [order for order in client.orders if order.order_type == "stop"]
    assert len(restored) == 1
    assert restored[0].side == "sell"
    assert restored[0].qty == 10.0
    assert restored[0].stop_price == 190.0


def test_a_wrong_side_stop_does_not_count_as_protection() -> None:
    """A buy stop on a long is an entry, not protection.

    The flatten cancels the position's sell stop first, but a buy stop on the same
    symbol can still be working - another intent's entry, or a cancel the broker
    accepted without applying. Counting it as protection reports the long as
    protected while it is naked, so the restore has to look at the side.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "buy-stop", "AAPL", "buy", order_type="stop", qty=10.0, stop_price=210.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    restored = asyncio.run(adapter._restore_stop(client, "AAPL", 190.0))

    assert restored is True
    submitted = [order for order in client.submitted if order.stop_price == 190.0]
    assert len(submitted) == 1, "the long was left without a reducing-side stop"
    assert str(getattr(submitted[0].side, "value", submitted[0].side)).lower() == "sell"


def test_a_reducing_side_stop_is_not_duplicated() -> None:
    """The other half: a stop that does protect the position is left alone.

    Re-submitting next to it would leave two stops on one position, and the second
    becomes an orphan the moment the first fills.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    assert asyncio.run(adapter._restore_stop(client, "AAPL", 190.0)) is True
    assert client.submitted == []


def test_a_stop_whose_cancel_is_settling_is_not_counted_as_protection() -> None:
    """#621: the only listed stop is the one the flatten just cancelled.

    Alpaca keeps an accepted cancel listed as ``new``/``pending_cancel`` until
    it settles. That stop is on its way out, so the position is not reported
    protected - and no second stop is placed next to it either, because the
    cancel can still lose a race with a fill and two stops leave an orphan.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    restored = asyncio.run(
        adapter._restore_stop(client, "AAPL", 190.0, settling={"sl-1"})
    )

    assert restored is False
    assert client.submitted == []


def test_a_settling_bracket_parent_takes_its_stop_leg_with_it() -> None:
    """Cancelling a bracket's parent cancels its legs: a listed leg is settling too."""
    parent = _FakeOrder("parent-1", "AAPL", "buy", order_type="limit", qty=10.0)
    parent.legs = [
        _FakeOrder(
            "sl-leg", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
        )
    ]
    client = _FakeTradingClient(
        orders=[parent], positions=[_FakePosition("AAPL", 10.0)]
    )
    adapter = _adapter(client)

    restored = asyncio.run(
        adapter._restore_stop(client, "AAPL", 190.0, settling={"parent-1"})
    )

    assert restored is False
    assert client.submitted == []


def test_a_stop_not_named_as_settling_still_counts_as_protection() -> None:
    """Only the named cancels are discounted; another working stop still protects."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
            _FakeOrder(
                "sl-2", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=185.0
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    restored = asyncio.run(
        adapter._restore_stop(client, "AAPL", 190.0, settling={"sl-1"})
    )

    assert restored is True
    assert client.submitted == []


def test_an_unreadable_working_book_does_not_restore_a_stop() -> None:
    """A stop is not re-placed next to one the broker may still be holding.

    The re-read before a restore is what proves no stop still works, and the
    paged held-leg lookup that makes it complete is also what can fail. "Restoring
    anyway" then places a second stop beside whatever the broker kept: two stops
    reduce the position twice, and the extra one is an orphan the moment the
    first fills - an orphaned sell-stop opens a short. A position left
    unprotected until the next enforcement retry is the bounded outcome; a
    duplicate stop is not bounded at all.
    """
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    adapter = _adapter(client)

    def _unreadable_book(filter=None):  # noqa: A002 - mirrors alpaca-py
        raise RuntimeError("429: rate limit reached")

    client.get_orders = _unreadable_book  # type: ignore[method-assign]

    assert asyncio.run(adapter._restore_stop(client, "AAPL", 190.0)) is False
    assert client.submitted == []


def test_refused_close_without_a_restorable_stop_is_reported_as_naked() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to close"),
        submit_error=RuntimeError("broker is down"),
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    # A failure to restore the stop is a naked live position: it must be
    # visible in the outcome, not just in a log line.
    assert any("NO-STOP-RESTORED" in item for item in outcome.failed)


def test_cancel_refusal_does_not_attempt_the_close() -> None:
    client = _FakeTradingClient(
        orders=[_FakeOrder("sl-1", "AAPL", "sell", order_type="stop", qty=10.0)],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    def _refuse_cancel(order_id: str) -> None:
        raise RuntimeError("cancel rejected")

    client.cancel_order_by_id = _refuse_cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    # Closing while the order still reserves the quantity would be refused by
    # the broker anyway; not attempting it keeps the failure unambiguous.
    assert client.close_calls == []
    assert any(item.startswith("AAPL:cancel:") for item in outcome.failed)


def test_cancel_failure_after_a_partial_sweep_restores_the_stop() -> None:
    """Half a cancel leaves the position without its stop; put one back."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
            _FakeOrder("tp-1", "AAPL", "sell", order_type="limit", qty=10.0),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    real_cancel = client.cancel_order_by_id

    def _fail_on_tp(order_id: str) -> None:
        if order_id == "tp-1":
            raise RuntimeError("cancel rejected")
        real_cancel(order_id)

    client.cancel_order_by_id = _fail_on_tp  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert client.close_calls == []
    stops = [order for order in client.orders if order.order_type == "stop"]
    assert len(stops) == 1
    assert stops[0].stop_price == 190.0


def test_a_cancel_the_broker_ignores_blocks_the_close() -> None:
    """An accepted-but-unapplied cancel still reserves the quantity.

    The re-read after the cancel is what makes that visible; without it the
    adapter would call close_position and rely on the broker to refuse.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    # The broker acknowledges the cancel and keeps the order working.
    client.cancel_order_by_id = lambda order_id: client.cancelled.append(  # type: ignore[method-assign]
        order_id
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert client.close_calls == []
    assert any("orders-still-working" in item for item in outcome.failed)
    # The stop still works, so no second stop is submitted on top of it.
    assert [order.id for order in client.orders] == ["sl-1"]
    assert client.submitted == []


def test_close_all_positions_reports_a_partial_flatten() -> None:
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    adapter = _adapter(client)

    # The broker acknowledges but the position survives: the re-read must make
    # the outcome incomplete instead of trusting the acknowledgement.
    def _acknowledge_only(symbol: str, close_options=None):
        client.close_calls.append(symbol)
        return SimpleNamespace(id=str(uuid4()), symbol=symbol)

    client.close_position = _acknowledge_only  # type: ignore[method-assign]

    outcome = asyncio.run(adapter.close_all_positions())

    assert outcome.complete is False
    assert "AAPL" in outcome.failed


def test_a_position_whose_qty_cannot_be_read_is_not_treated_as_flat() -> None:
    """An unreadable quantity must not pass as flat in the restore either.

    Reading it as zero would skip the restore and report the position protected
    while nothing protects it - the other half of fail-closed on a broker row this
    adapter cannot read. Sizing a stop from it is just as wrong, so the restore
    refuses instead and the flatten reports the position as unprotected.
    """
    client = _FakeTradingClient(
        positions=[SimpleNamespace(symbol="AAPL", qty="not-a-number")],
        orders=[],
    )
    adapter = _adapter(client)

    live = asyncio.run(adapter._live_position("AAPL"))

    assert live.flat is False, "an unreadable quantity must not pass as flat"
    assert live.stop_qty is None, "a stop must not be sized from an unreadable position"
    assert asyncio.run(adapter._restore_stop(client, "AAPL", 190.0)) is False
    assert client.submitted == []


def test_the_live_position_reads_the_broker_row() -> None:
    """The other half: a live position is not flat, and it can be sized from."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)], orders=[])
    adapter = _adapter(client)

    live = asyncio.run(adapter._live_position("AAPL"))

    assert (live.flat, live.stop_qty, live.stop_side) == (False, 10.0, "sell")
    assert asyncio.run(adapter._live_position("MSFT")).flat is True


def test_a_positions_read_that_fails_is_reported_not_swallowed(caplog) -> None:
    """A listing that cannot be read is an operator signal, not a silent answer.

    The old fail-closed on it returned "not flat" without a word, so a persistent
    listing failure re-submitted a stop on every refused close with nothing to say
    why - and a second stop next to a working one is an orphan the moment the
    first fills. The answer stays fail-closed; the silence does not.
    """
    import logging

    client = _FakeTradingClient(orders=[], positions=[])
    adapter = _adapter(client)

    def _unreachable():
        raise RuntimeError("positions unreachable")

    client.get_all_positions = _unreachable  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
        live = asyncio.run(adapter._live_position("AAPL"))

    assert (live.flat, live.stop_qty) == (False, None)
    warnings = [
        record for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert any(
        "Could not re-read positions" in record.message for record in warnings
    )
    assert any("positions unreachable" in str(getattr(record, "data", {})) for record in warnings)


def test_a_flat_position_is_not_given_a_stop() -> None:
    """A restored stop on a flat position is the orphan the sweeps remove.

    The stop that was cancelled to unblock a close can have been the thing that closed
    the position. Submitting it again then creates a sell-stop with no position behind
    it, and when it triggers it opens a short.
    """
    client = _FakeTradingClient(orders=[], positions=[])
    adapter = _adapter(client)

    assert asyncio.run(adapter._restore_stop(client, "AAPL", 190.0)) is True
    assert client.submitted == []


def test_a_stop_that_fills_during_the_flatten_leaves_no_second_stop() -> None:
    """The same guard, on the flatten's own path: the leg fills as it is cancelled."""
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)],
        take_profit_filled=True,
        close_error=RuntimeError("broker refused to close"),
    )
    real_cancel = client.cancel_order_by_id

    def _fill_the_stop(order_id: str) -> None:
        real_cancel(order_id)
        # The leg filled instead of resting, so the position it protected is gone.
        client.positions = []

    client.cancel_order_by_id = _fill_the_stop  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert outcome.failed == ("AAPL:close:broker refused to close",)
    assert not any("NO-STOP-RESTORED" in item for item in outcome.failed)
    assert client.submitted == []


def test_a_restored_stop_is_sized_from_the_live_position() -> None:
    """The stop is sized from the position, not from the flatten's snapshot.

    The leg can fill while the flatten cancels it, so the live position is then
    smaller than the one the flatten started from. A stop sized from the old
    quantity oversells the position it is meant to protect, and when it triggers
    it sells more than there is - a short opened by the very order that was
    supposed to prevent one.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to close"),
    )
    real_cancel = client.cancel_order_by_id

    def _partly_fill_during_the_cancel(order_id: str) -> None:
        real_cancel(order_id)
        # The leg executed against the position it protected on its way out, so
        # the broker now reports a smaller position than the flatten saw.
        client.positions = [_FakePosition("AAPL", 3.0)]

    client.cancel_order_by_id = _partly_fill_during_the_cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (restored,) = client.submitted
    assert float(restored.qty) == 3.0, "the stop was sized from the pre-flatten snapshot"
    assert str(getattr(restored.side, "value", restored.side)).lower() == "sell"


def test_a_restored_stop_takes_the_live_side_of_a_flipped_position() -> None:
    """The other half: a position that flipped needs a stop on the other side.

    The side the flatten started from is the side of a position the broker no
    longer reports. Restoring a sell stop onto a short would never trigger on it
    (and on a long it would be the wrong side of the book), so the restore reads
    the position it is about to protect.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to close"),
    )
    real_cancel = client.cancel_order_by_id

    def _flip_during_the_cancel(order_id: str) -> None:
        real_cancel(order_id)
        client.positions = [_FakePosition("AAPL", -5.0)]

    client.cancel_order_by_id = _flip_during_the_cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (restored,) = client.submitted
    assert float(restored.qty) == 5.0
    assert str(getattr(restored.side, "value", restored.side)).lower() == "buy"


def test_cancel_orphaned_protections_only_touches_flat_symbols() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("sl-open", "AAPL", "sell", order_type="stop"),
            _FakeOrder("sl-orphan", "MSFT", "sell", order_type="stop"),
        ],
        positions=[_FakePosition("AAPL", 5.0)],
    )

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    assert client.cancelled == ["sl-orphan"]
    assert [order.id for order in client.orders] == ["sl-open"]


# ─── #245: the bracket legs Alpaca lists only as ``held`` legs of the parent ────


def test_flatten_cancels_the_held_stop_leg_before_closing() -> None:
    """The stop leg of a filled bracket rests at the broker and must be cancelled.

    Alpaca paper 2026-11-16: on a fresh bracket, ``close_all_positions`` reported
    ``orders-still-working ... NO-STOP-RESTORED``, because the sweep's book never saw
    the held stop leg. The take profit is the only order ``status=open`` lists, so
    the flatten reads the stop leg from the filled parent - the recorded shape
    below - and cancels it before closing.
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert outcome.failed == ()
    # The take profit first (all ``status=open`` lists), then the held stop leg,
    # whose cancel the broker refuses because its OCO sibling already removed it -
    # and the re-read excuses that. Only then is the position closed.
    assert client.cancelled == ["tp-leg", "sl-leg"]
    assert client.close_calls == ["AAPL"]
    assert client.positions == []
    assert client.submitted == []
    held_leg_requests = _status_all_requests(client)
    assert held_leg_requests, "the held stop leg must come from a status=all listing"
    assert held_leg_requests[0].nested is True
    # Scoped to the position being flattened, not the whole account.
    assert [str(symbol) for symbol in held_leg_requests[0].symbols] == ["AAPL"]


def test_flatten_cancels_the_held_stop_leg_when_the_take_profit_already_filled() -> None:
    """The take profit can fill first: ``status=open`` is then empty.

    The held stop leg is all that still rests on the position, and it still
    reserves its quantity, so the close is refused until the flatten cancels it.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)],
        take_profit_filled=True,
        oco_siblings=False,
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert client.cancelled == ["sl-leg"]
    assert client.close_calls == ["AAPL"]
    assert client.positions == []


def test_a_refused_close_restores_the_held_stop_leg_at_its_own_price() -> None:
    """The probe's CRITICAL: the sweep had no stop price to restore.

    The flatten re-places a stop on every failure after it cancelled a protection,
    at the price that protection carried. A stop leg read from the filled parent
    carries its own, so a bracket position is restored, not reported naked.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)],
        oco_siblings=False,
        close_error=RuntimeError("broker refused to close"),
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert outcome.failed == ("AAPL:close:broker refused to close",)
    assert not any("NO-STOP-RESTORED" in item for item in outcome.failed)
    restored = [order for order in client.orders if order.order_type == "stop"]
    assert [(order.stop_price, order.qty, order.side) for order in restored] == [
        (95.0, 10.0, "sell")
    ]


def test_a_held_stop_leg_the_broker_will_not_cancel_keeps_the_position_protected() -> None:
    """A stop leg the sweep cannot remove is reported, not duplicated.

    Re-placing a stop next to one that still works leaves two stops on one
    position, and the second becomes an orphan when the first fills - an orphaned
    sell-stop opens a short. A held leg is the working stop it is.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], oco_siblings=False
    )
    real_cancel = client.cancel_order_by_id

    def _refuse_the_stop_leg(order_id: str) -> None:
        if order_id == "sl-leg":
            raise RuntimeError("cancel rejected")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_the_stop_leg  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert outcome.failed == ("AAPL:cancel:sl-leg:cancel rejected",)
    assert client.close_calls == []
    assert client.submitted == []


def test_a_held_leg_left_working_is_reported_as_still_working(
    monkeypatch,
) -> None:
    """The re-read must see the leg: a pending_cancel bracket leg still rests.

    ``cancel_settles=False`` reproduces the window where the broker accepted the
    cancels and keeps listing the legs past the bounded verify window. The
    flatten reports them - fail closed and retried - instead of closing a
    position it did not disarm.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], cancel_settles=False
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (problem,) = outcome.failed
    assert problem.startswith("AAPL:orders-still-working:")
    assert "sl-leg" in problem
    # One entry per resting order: the take profit is listed as an open order and as
    # a resting leg, and a double entry would hide which orders actually remain.
    assert problem.count("tp-leg") == 1
    assert client.close_calls == []
    # The still-listed leg is one this flatten cancelled: it is on its way out and
    # does not count as protection (#621), so the reason says NO-STOP-RESTORED...
    assert problem.endswith(";NO-STOP-RESTORED")
    # ...but no second stop is placed next to it while its cancel settles.
    assert client.submitted == []


def _settling_stop_client() -> _FakeTradingClient:
    """A long whose stop's cancel stays listed past the flatten's verify window."""
    return _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to close"),
        cancel_settles=False,
    )


def _settle_cancels(client: _FakeTradingClient) -> None:
    """The broker finishes the cancels it accepted: they leave the book."""
    for order in [o for o in client.orders if o.status == "pending_cancel"]:
        order.status = "canceled"
        client.orders.remove(order)
        client.history[order.id] = order


def test_a_later_flatten_restores_the_stop_an_earlier_one_could_not(monkeypatch) -> None:
    """#621 pre-mortem: the retry sees an empty book once the cancel settled.

    The first flatten cancels the stop, the cancel is still settling, so no stop
    is restored (and none is placed beside it). By the next attempt the cancel
    has settled and the book is empty: that attempt cancelled nothing and read
    no stop price, yet the position is still naked. It must restore the stop
    the first attempt removed, at the first attempt's level.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _settling_stop_client()
    adapter = _adapter(client)

    first = asyncio.run(adapter.close_all_positions())
    assert any(item.endswith(";NO-STOP-RESTORED") for item in first.failed)
    assert client.submitted == []

    _settle_cancels(client)
    second = asyncio.run(adapter.close_all_positions())

    assert any(item.startswith("AAPL:close:") for item in second.failed)
    assert not any("NO-STOP-RESTORED" in item for item in second.failed)
    restored = [order for order in client.submitted if order.stop_price == 190.0]
    assert len(restored) == 1, client.submitted
    assert str(getattr(restored[0].side, "value", restored[0].side)).lower() == "sell"

    # Restored once: a third refused attempt sees the restored stop working and
    # does not stack a second one on the position.
    third = asyncio.run(adapter.close_all_positions())
    assert len([o for o in client.submitted if o.stop_price == 190.0]) == 1
    assert third.complete is False


def test_a_carried_restore_keeps_ignoring_the_stop_still_settling(monkeypatch) -> None:
    """A retry while the first cancel still settles must not count that stop as
    protection and drop the pending restore."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _settling_stop_client()
    adapter = _adapter(client)

    asyncio.run(adapter.close_all_positions())
    second = asyncio.run(adapter.close_all_positions())

    assert any("NO-STOP-RESTORED" in item for item in second.failed)
    assert client.submitted == []
    _settle_cancels(client)
    asyncio.run(adapter.close_all_positions())
    assert [o.stop_price for o in client.submitted] == [190.0]


def test_an_accepted_close_drops_the_pending_restore(monkeypatch) -> None:
    """Once the close goes through there is nothing to protect: a later refused
    flatten must not put the old stop back next to a closing position."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _settling_stop_client()
    adapter = _adapter(client)

    asyncio.run(adapter.close_all_positions())
    _settle_cancels(client)
    client.close_error = None
    asyncio.run(adapter.close_all_positions())

    assert adapter._pending_stop_restores == {}
    assert client.submitted == []


def test_a_pending_restore_is_dropped_once_the_position_is_flat(monkeypatch) -> None:
    """The settling stop can fill and close the position itself. The next sweep
    then has no position to flatten, and the carried restore must not survive to
    put its old level on a later position of the same symbol."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _settling_stop_client()
    adapter = _adapter(client)

    asyncio.run(adapter.close_all_positions())
    assert adapter._pending_stop_restores
    _settle_cancels(client)
    client.positions = []

    asyncio.run(adapter.close_all_positions())

    assert adapter._pending_stop_restores == {}
    client.positions = [_FakePosition("AAPL", 5.0)]
    asyncio.run(adapter.close_all_positions())
    assert client.submitted == []


def test_flatten_symbols_on_a_flat_symbol_drops_the_pending_restore(monkeypatch) -> None:
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _settling_stop_client()
    adapter = _adapter(client)

    asyncio.run(adapter.close_all_positions())
    _settle_cancels(client)
    client.positions = []

    asyncio.run(adapter.flatten_symbols(["AAPL"]))

    assert adapter._pending_stop_restores == {}


def _durable_store(monkeypatch) -> dict[str, dict]:
    """An in-memory ``live_adapter_state`` shared by every adapter of a test.

    A new adapter over the same store is what a daemon restart looks like to
    the adapter: its in-process memory is gone, the durable rows are not.
    """
    store: dict[str, dict] = {}
    monkeypatch.setattr(
        alpaca_module,
        "get_live_adapter_state",
        lambda account_id, key: dict(store[f"{account_id}|{key}"])
        if f"{account_id}|{key}" in store
        else None,
    )
    monkeypatch.setattr(
        alpaca_module,
        "set_live_adapter_state",
        lambda account_id, key, value: store.__setitem__(
            f"{account_id}|{key}", json.loads(json.dumps(dict(value)))
        ),
    )

    def _update(account_id, key, update):
        row = f"{account_id}|{key}"
        current = json.loads(json.dumps(store[row])) if row in store else None
        store[row] = json.loads(json.dumps(dict(update(current))))
        return dict(store[row])

    monkeypatch.setattr(alpaca_module, "update_live_adapter_state", _update, raising=False)
    return store


def _restarted_adapter(client: _FakeTradingClient) -> AlpacaLiveAdapter:
    adapter = AlpacaLiveAdapter(
        api_key="key", secret_key="secret", paper=True, account_id="acct-686"
    )
    adapter._connected = True
    adapter._trading_client = client
    return adapter


def _persisted_restores(store: dict[str, dict]) -> dict:
    row = store.get(f"acct-686|{alpaca_module._PENDING_STOP_RESTORE_STATE_KEY}")
    return dict(row.get("restores") or {}) if row else {}


def _restore(price: float, side: str = "sell"):
    return alpaca_module._PendingStopRestore(price, frozenset(), side)


def test_two_adapters_keep_each_others_pending_restores(monkeypatch) -> None:
    """#692: each write merges its own key into the stored row. An adapter
    that loaded the row before another one wrote must not drop that entry
    with its own write (last writer wins was the #686 gap again)."""
    store = _durable_store(monkeypatch)
    first = _restarted_adapter(_FakeTradingClient())
    second = _restarted_adapter(_FakeTradingClient())
    asyncio.run(second._load_pending_stop_restores())  # loads the empty row

    first._pending_stop_restores["AAPL"] = _restore(95.0)
    asyncio.run(first._persist_pending_stop_restores(put=["AAPL"]))
    second._pending_stop_restores["MSFT"] = _restore(300.0)
    asyncio.run(second._persist_pending_stop_restores(put=["MSFT"]))

    assert set(_persisted_restores(store)) == {"AAPL", "MSFT"}
    # The writer learns the entries it did not know about.
    assert set(second._pending_stop_restores) == {"AAPL", "MSFT"}


def test_a_write_never_resurrects_an_entry_another_adapter_dropped(
    monkeypatch,
) -> None:
    """#692: a stale in-memory copy of a dropped entry is not written back by
    an unrelated put."""
    store = _durable_store(monkeypatch)
    first = _restarted_adapter(_FakeTradingClient())
    first._pending_stop_restores["AAPL"] = _restore(95.0)
    first._pending_stop_restores_loaded = True
    asyncio.run(first._persist_pending_stop_restores(put=["AAPL"]))
    second = _restarted_adapter(_FakeTradingClient())
    asyncio.run(second._load_pending_stop_restores())
    assert "AAPL" in second._pending_stop_restores

    asyncio.run(first._drop_pending_stop_restore("AAPL"))
    second._pending_stop_restores["MSFT"] = _restore(300.0)
    asyncio.run(second._persist_pending_stop_restores(put=["MSFT"]))

    assert set(_persisted_restores(store)) == {"MSFT"}


def test_the_stale_restore_sweep_drops_every_key_in_one_write(monkeypatch) -> None:
    """#692: ``close_all_positions`` drops the restores of every symbol the
    broker reports flat with one row write, not one per key."""
    store = _durable_store(monkeypatch)
    writes: list[str] = []
    update = alpaca_module.update_live_adapter_state

    def _counting(account_id, key, fn):
        writes.append(key)
        return update(account_id, key, fn)

    monkeypatch.setattr(alpaca_module, "update_live_adapter_state", _counting)
    adapter = _restarted_adapter(_FakeTradingClient())
    for symbol in ("AAPL", "MSFT", "NVDA"):
        adapter._pending_stop_restores[symbol] = _restore(10.0)
    adapter._pending_stop_restores_loaded = True
    asyncio.run(adapter._persist_pending_stop_restores(put=["AAPL", "MSFT", "NVDA"]))
    writes.clear()

    asyncio.run(adapter.close_all_positions())

    assert _persisted_restores(store) == {}
    assert writes == [alpaca_module._PENDING_STOP_RESTORE_STATE_KEY]


def test_a_write_before_an_unreadable_load_keeps_unrelated_entries(monkeypatch) -> None:
    """#692: the load guard is gone because a merge write cannot empty the row:
    with the load failing, a put still keeps every other stored entry."""
    store = _durable_store(monkeypatch)
    seed = _restarted_adapter(_FakeTradingClient())
    seed._pending_stop_restores["MSFT"] = _restore(300.0)
    asyncio.run(seed._persist_pending_stop_restores(put=["MSFT"]))

    def _unreadable(account_id, key):
        raise RuntimeError("db locked")

    monkeypatch.setattr(alpaca_module, "get_live_adapter_state", _unreadable)
    adapter = _restarted_adapter(_FakeTradingClient())
    asyncio.run(adapter._load_pending_stop_restores())
    adapter._pending_stop_restores["AAPL"] = _restore(95.0)
    asyncio.run(adapter._persist_pending_stop_restores(put=["AAPL"]))

    assert set(_persisted_restores(store)) == {"AAPL", "MSFT"}


def test_a_drop_keeps_a_fresh_entry_another_adapter_stored_for_the_key(
    monkeypatch,
) -> None:
    """#692 review: the drop is compare-and-delete. When another adapter
    stored a NEW restore for the same symbol after this one read its copy,
    this adapter's drop must not delete it - and learns it instead."""
    store = _durable_store(monkeypatch)
    sweeper = _restarted_adapter(_FakeTradingClient())
    sweeper._pending_stop_restores["AAPL"] = _restore(95.0)
    sweeper._pending_stop_restores_loaded = True
    asyncio.run(sweeper._persist_pending_stop_restores(put=["AAPL"]))
    other = _restarted_adapter(_FakeTradingClient())
    other._pending_stop_restores_loaded = True
    other._pending_stop_restores["AAPL"] = _restore(999.0)
    asyncio.run(other._persist_pending_stop_restores(put=["AAPL"]))

    asyncio.run(sweeper._drop_pending_stop_restore("AAPL"))

    assert _persisted_restores(store)["AAPL"]["stop_price"] == 999.0
    assert sweeper._pending_stop_restores["AAPL"].stop_price == 999.0


def test_a_failed_drop_write_keeps_the_entry_in_memory(monkeypatch) -> None:
    """#692 review: memory never claims a drop the durable row did not take."""
    _durable_store(monkeypatch)
    adapter = _restarted_adapter(_FakeTradingClient())
    adapter._pending_stop_restores["AAPL"] = _restore(95.0)
    adapter._pending_stop_restores_loaded = True

    def _failing(account_id, key, update):
        raise RuntimeError("db locked")

    monkeypatch.setattr(alpaca_module, "update_live_adapter_state", _failing)
    asyncio.run(adapter._drop_pending_stop_restore("AAPL"))

    assert adapter._pending_stop_restores["AAPL"].stop_price == 95.0


def test_a_put_over_a_different_stored_entry_wins_but_is_logged(
    monkeypatch, caplog
) -> None:
    """#692 review: in-memory wins, as the issue specifies, but replacing
    another writer's protection level is never silent."""
    store = _durable_store(monkeypatch)
    other = _restarted_adapter(_FakeTradingClient())
    other._pending_stop_restores["AAPL"] = _restore(999.0)
    asyncio.run(other._persist_pending_stop_restores(put=["AAPL"]))
    adapter = _restarted_adapter(_FakeTradingClient())
    adapter._pending_stop_restores_loaded = True
    adapter._pending_stop_restores["AAPL"] = _restore(500.0)

    with caplog.at_level(logging.WARNING, logger=alpaca_module.logger.name):
        asyncio.run(adapter._persist_pending_stop_restores(put=["AAPL"]))

    assert _persisted_restores(store)["AAPL"]["stop_price"] == 500.0
    assert any("replaced a different stored entry" in r.getMessage() for r in caplog.records)


def test_a_refused_restore_survives_a_daemon_restart(monkeypatch) -> None:
    """#686: the carried restore must outlive the process.

    Before the restart the flatten cancelled the stop, the close was refused and
    the cancel was still settling, so no stop was put back. After the restart the
    cancel has settled and the book is empty: the first abandoned flatten must
    still restore the stop at the level the cancelled one had.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    store = _durable_store(monkeypatch)
    client = _settling_stop_client()

    first = asyncio.run(_restarted_adapter(client).close_all_positions())
    assert any(item.endswith(";NO-STOP-RESTORED") for item in first.failed)
    assert _persisted_restores(store), "the refused restore was not stored durably"

    _settle_cancels(client)
    second = asyncio.run(_restarted_adapter(client).close_all_positions())

    assert not any("NO-STOP-RESTORED" in item for item in second.failed)
    assert [order.stop_price for order in client.submitted] == [190.0]
    assert _persisted_restores(store) == {}, "a restored stop left its durable entry behind"


def test_a_restart_with_the_symbol_flat_drops_the_persisted_restore(monkeypatch) -> None:
    """#686: the settling stop can have filled before the restart. A flat symbol
    drops the durable entry, so a later position never gets the old level."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    store = _durable_store(monkeypatch)
    client = _settling_stop_client()

    asyncio.run(_restarted_adapter(client).close_all_positions())
    _settle_cancels(client)
    client.positions = []

    asyncio.run(_restarted_adapter(client).close_all_positions())
    assert _persisted_restores(store) == {}

    client.positions = [_FakePosition("AAPL", 5.0)]
    asyncio.run(_restarted_adapter(client).close_all_positions())
    assert client.submitted == []


def test_a_persisted_restore_is_dropped_for_a_position_on_the_other_side(
    monkeypatch,
) -> None:
    """#686: the stored level belongs to the long it was cut from. If the symbol
    is short after the restart (closed and reopened the other way), a buy stop
    at the long's old stop level would sit below the market and fill at once."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    store = _durable_store(monkeypatch)
    client = _settling_stop_client()

    asyncio.run(_restarted_adapter(client).close_all_positions())
    _settle_cancels(client)
    client.positions = [_FakePosition("AAPL", -5.0)]

    asyncio.run(_restarted_adapter(client).close_all_positions())

    assert [o for o in client.submitted if o.stop_price == 190.0] == []
    assert _persisted_restores(store) == {}


def test_an_unreadable_restore_store_is_not_overwritten(monkeypatch, caplog) -> None:
    """#686/#692: an unreadable store is CRITICAL and retried, and a write
    made before it could be read only merges its own key - it never drops what
    an earlier process stored. The next readable call picks the entry up."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    store = _durable_store(monkeypatch)
    client = _settling_stop_client()
    asyncio.run(_restarted_adapter(client).close_all_positions())
    stored = _persisted_restores(store)
    assert stored

    readable = alpaca_module.get_live_adapter_state

    def _unreadable(account_id: str, key: str) -> dict | None:
        raise RuntimeError("db locked")

    monkeypatch.setattr(alpaca_module, "get_live_adapter_state", _unreadable)
    adapter = _restarted_adapter(client)
    with caplog.at_level(logging.CRITICAL, logger=alpaca_module.logger.name):
        outcome = asyncio.run(adapter.close_all_positions())
    assert outcome.complete is False
    assert _persisted_restores(store) == stored, "an unread store was overwritten"
    assert any("could not be read back" in r.getMessage() for r in caplog.records)

    monkeypatch.setattr(alpaca_module, "get_live_adapter_state", readable)
    _settle_cancels(client)
    asyncio.run(adapter.close_all_positions())
    assert [order.stop_price for order in client.submitted] == [190.0]


@pytest.mark.parametrize(
    "row",
    [
        {"restores": ["AAPL"]},
        {"restores": "AAPL"},
        {"restores": 123},
        {"restores": {"AAPL": {"stop_price": 10**400, "settling": [], "stop_side": "sell"}}},
        {"restores": {"AAPL": {"stop_price": -(10**400), "settling": [], "stop_side": "sell"}}},
    ],
)
def test_a_corrupt_stored_restore_row_never_blocks_the_flatten(monkeypatch, caplog, row) -> None:
    """#691 review: the reader is total over the stored JSON. A row that is not
    the shape this file writes - or a stop price no float can hold - is ignored
    with a CRITICAL; it never raises into ``close_all_positions``, which would
    turn one corrupt row into an account that can never be flattened."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    store = _durable_store(monkeypatch)
    store[f"acct-686|{alpaca_module._PENDING_STOP_RESTORE_STATE_KEY}"] = row
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])

    with caplog.at_level(logging.CRITICAL, logger=alpaca_module.logger.name):
        outcome = asyncio.run(_restarted_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert client.submitted == []
    assert any("pending stop restore" in r.getMessage() for r in caplog.records)


def test_a_carried_level_of_unknown_side_is_not_placed(monkeypatch, caplog) -> None:
    """#691 review: an entry stored while the position could not be read has no
    side, so the side check cannot tell whether its level belongs to the
    position now open. It is not placed - a long's old level on a short is a buy
    stop below the market - and the refusal is CRITICAL, not silent."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    store = _durable_store(monkeypatch)
    store[f"acct-686|{alpaca_module._PENDING_STOP_RESTORE_STATE_KEY}"] = {
        "restores": {
            "AAPL": {"stop_price": 190.0, "settling": ["sl-1"], "stop_side": None}
        }
    }
    client = _FakeTradingClient(
        positions=[_FakePosition("AAPL", -10.0)],
        close_error=RuntimeError("broker refused to close"),
    )

    with caplog.at_level(logging.CRITICAL, logger=alpaca_module.logger.name):
        outcome = asyncio.run(_restarted_adapter(client).close_all_positions())

    assert [o for o in client.submitted if o.stop_price == 190.0] == []
    assert any(item.endswith(";NO-STOP-RESTORED") for item in outcome.failed)
    assert any("side is unknown" in r.getMessage() for r in caplog.records)
    # Re-stored unsided: a later attempt must not adopt the short's side for it.
    assert _persisted_restores(store)["AAPL"]["stop_side"] is None
    asyncio.run(_restarted_adapter(client).close_all_positions())
    assert [o for o in client.submitted if o.stop_price == 190.0] == []
    assert _persisted_restores(store)["AAPL"]["stop_side"] is None


def test_a_symbol_less_leg_left_working_is_reported_as_still_working(
    monkeypatch,
) -> None:
    """The re-read places the leg the same way the cancel list did.

    A pending_cancel leg that carries no symbol of its own is still on this
    position, still reserving its quantity. A re-read that filtered it out by the
    leg's own symbol would go on to close a position it did not disarm - and be
    refused by the broker for the quantity the leg reserves, after the position's
    own stop had already been cancelled.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], cancel_settles=False
    )
    client.parent.legs[1].symbol = ""

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (problem,) = outcome.failed
    assert problem.startswith("AAPL:orders-still-working:")
    assert "sl-leg" in problem
    assert client.close_calls == []


class _LateSettlingBracketClient(_BracketPositionClient):
    """An accepted bracket cancel stays listed for N working-book reads (#569).

    Paper 2026-12-03 (#322): an accepted cancel stays listed for
    ~0.5-1.0 s, so the verify re-read that ran once, immediately after the
    cancels, still saw the legs and refused every bracket flatten. The leg
    kept listing as ``new`` - not ``pending_cancel`` - until the cancel
    settled, so that is the status this double reports while it waits.
    ``settle_after_reads`` counts the ``get_orders`` calls made after the
    first cancel - each verify re-read lists the book more than once (the
    open listing and the held-leg lookup), so the count is broker reads, not
    polls. The cancelled orders read ``unsettled_status`` until the count
    passes it, then ``canceled``; ``None`` never settles.

    ``unsettled_status`` is settable so a flatten can be driven against any
    status the sweeps count as resting, not only the one paper happened to
    show - the boundary is the predicate, not the spelling.
    """

    def __init__(
        self,
        *args: Any,
        settle_after_reads: int | None = 4,
        unsettled_status: str = "new",
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, cancel_settles=False, **kwargs)
        self._settle_after_reads = settle_after_reads
        self._post_cancel_reads = 0
        self._cancel_seen = False
        self._unsettled_status = unsettled_status
        self._unsettled_cancel_ids: set[str] = set()

    def cancel_order_by_id(self, order_id: str) -> None:
        self._cancel_seen = True
        super().cancel_order_by_id(order_id)
        order = self.history.get(order_id)
        if order is not None and _status_text(order) == "pending_cancel":
            order.status = self._unsettled_status
            self._unsettled_cancel_ids.add(order_id)

    def get_orders(self, filter=None):  # noqa: A002 - mirrors alpaca-py
        if (
            self._cancel_seen
            and self._settle_after_reads is not None
            and self._post_cancel_reads >= self._settle_after_reads
        ):
            for resting_order in (*self.orders, *self.parent.legs):
                if (
                    getattr(resting_order, "id", None) in self._unsettled_cancel_ids
                    and _status_text(resting_order) == self._unsettled_status
                ):
                    resting_order.status = "canceled"
        if self._cancel_seen:
            self._post_cancel_reads += 1
        return super().get_orders(filter)


class _SlowFillingCloseClient(_FakeTradingClient):
    """``close_position`` is accepted but its fill lands reads later (#591).

    Paper 2026-12-04 (#322 re-test): the market close order has not filled
    when the flatten's position re-read runs, so the just-closed symbol is
    still listed for ~3 s after the close was accepted. The position stays
    listed for ``close_fill_after_reads`` ``get_all_positions`` calls made
    after the close, then is gone for good; ``None`` never fills.
    """

    def __init__(
        self, *args: Any, close_fill_after_reads: int | None = 2, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._close_fill_after_reads = close_fill_after_reads
        self._close_in_flight = False
        self._post_close_reads = 0
        self._closed_symbols: set[str] = set()

    def close_position(self, symbol: str, close_options: Any = None):
        self.close_calls.append(symbol)
        if self.close_error is not None:
            raise self.close_error
        if self._reserved_qty(symbol) > 0:
            raise RuntimeError("insufficient qty available for order to be filled")
        self._closed_symbols.add(symbol)
        self._close_in_flight = True
        self._post_close_reads = 0
        return SimpleNamespace(id=str(uuid4()), symbol=symbol)

    def get_all_positions(self):
        if self._close_in_flight:
            self._post_close_reads += 1
            if (
                self._close_fill_after_reads is not None
                and self._post_close_reads > self._close_fill_after_reads
            ):
                self.positions = [
                    position
                    for position in self.positions
                    if position.symbol not in self._closed_symbols
                ]
                self._close_in_flight = False
        return list(self.positions)


def test_flatten_succeeds_when_the_cancel_settles_inside_the_verify_window(
    monkeypatch,
) -> None:
    """The verify re-read waits out Alpaca's async cancel before giving up.

    Paper 2026-12-03 (#322): an accepted cancel stays listed for ~0.5-1.0 s,
    so the single immediate re-read refused every bracket flatten with
    ``orders-still-working`` and restored a stop instead of closing. A cancel
    that settles inside the bounded window must let the flatten close.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _LateSettlingBracketClient(
        positions=[_FakePosition("AAPL", 10.0)], settle_after_reads=4
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert outcome.failed == ()
    assert client.cancelled == ["tp-leg", "sl-leg"]
    assert client.close_calls == ["AAPL"]
    assert client.positions == []
    assert client.submitted == []


class _FlatRowLeftBehindClient(_LateSettlingBracketClient):
    """The positions listing keeps the closed symbol at qty=0 until purged.

    The broker's close fills while the row is still listed, and a zero
    quantity is flat: the verify must read it as flat rather than wait for the
    row to disappear, or every flatten pays the whole window for a symbol
    that is already closed.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.position_reads = 0

    def get_all_positions(self):
        self.position_reads += 1
        return super().get_all_positions()

    def close_position(self, symbol: str, close_options=None):
        super().close_position(symbol, close_options)
        self.positions.append(_FakePosition(symbol, 0.0))


def test_the_flatten_verify_reads_a_flat_row_as_flat(monkeypatch) -> None:
    """A zero-quantity row is not a position still open.

    The account-level verify waits on "some position still has quantity", not
    on the listing being empty: the broker leaves a closed symbol's row at
    qty=0 for a while, and a wait on the listing's emptiness would hold the
    account order lock for the full window on every flatten of an account
    whose listing has not been purged. The read count is what proves it - the
    window would poll all ``_CANCEL_VERIFY_ATTEMPTS`` times otherwise.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _FlatRowLeftBehindClient(positions=[_FakePosition("AAPL", 10.0)])

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert outcome.failed == ()
    assert client.close_calls == ["AAPL"]
    # Two reads: the sweep's own opening listing and the one verify read that
    # cleared. The window would poll the full ``_CANCEL_VERIFY_ATTEMPTS`` over
    # a zero-quantity row otherwise.
    assert client.position_reads == 2


def test_the_orphan_sweep_does_not_wait_out_other_symbols_working_orders() -> None:
    """The sweep's verify waits for the ids it cancelled, not for a quiet book.

    The re-read is the account's working book, so an order this sweep did not
    touch - a live position's on another symbol - is listed for as long as it
    works. A wait on the listing's emptiness would therefore never end on an
    account with any working order on it: the sweep would hold the account
    order lock for the whole window, report its settled cancels as still
    working, and keep a stopped deployment unenforced over nothing.
    """
    client = _BracketPositionClient(positions=[_FakePosition("MSFT", 5.0)])
    client.orders.append(
        _FakeOrder(
            "msft-stop",
            "MSFT",
            "sell",
            order_type="stop",
            qty=5.0,
            stop_price=50.0,
        )
    )

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    assert outcome.failed == ()
    assert client.cancelled == ["tp-leg", "sl-leg"]
    # One pre-cancel listing plus exactly one verify poll - not one per poll
    # of the window: the two orphaned legs settled, and the MSFT stop still on
    # the book is not this sweep's to wait for.
    assert len(_status_all_requests(client)) == 2


@pytest.mark.parametrize(
    "unsettled_status",
    [
        "new",
        "held",
        "pending_cancel",
        "accepted",
        "suspended",
        # The two spellings B1/B2 added to the resting set: a leg out for the
        # session resumes with the next one, and a leg nobody could read is
        # not proof of anything. Both keep the sweep from closing over a
        # protection it cannot vouch for, so both have to hold the flatten.
        "done_for_day",
        "",
    ],
)
def test_flatten_abandons_when_the_cancel_stays_listed_past_the_verify_window(
    monkeypatch, unsettled_status: str
) -> None:
    """The window is bounded: a cancel that never settles still refuses.

    Same fail-closed outcome as before the fix - ``orders-still-working``,
    no close attempted, and the still-working leg keeps protecting the
    position so no second stop is placed - whatever status the unsettled
    cancel reads back as. The sweep boundary is the non-terminal predicate,
    not a spelling, so the whole flatten has to hold for every one of them:
    a case that only passed for ``held`` or ``new`` would be a test of the
    old allowlist.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _LateSettlingBracketClient(
        positions=[_FakePosition("AAPL", 10.0)],
        settle_after_reads=None,
        unsettled_status=unsettled_status,
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (problem,) = outcome.failed
    assert problem.startswith("AAPL:orders-still-working:")
    assert client.close_calls == []
    assert client.submitted == []


def test_flatten_waits_out_a_single_legs_cancel_to_settle(monkeypatch) -> None:
    """One still-listed leg holds the flatten open, however many are listed.

    The cancel verify's predicate is "the working book is not empty", not
    "more than one order is listed": a bracket whose take profit already
    filled leaves exactly one leg to dis-arm, and a flatten that read that as
    "nothing left" would close over the protection it had just cancelled
    (#606 mutation survivor).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)],
        take_profit_filled=True,
        cancel_settles=False,
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (problem,) = outcome.failed
    assert problem.startswith("AAPL:orders-still-working:")
    assert client.close_calls == []
    # The still-listed leg keeps protecting the position, so no second stop.
    assert client.submitted == []
    # ...and the window was paid for: the failure above is the same either
    # way, but the abandon only counts as "waited out" if the book was
    # re-read once per poll. One read and a verdict would #569 a cancel
    # whose settle lands a poll later.
    assert _open_listing_count(client) >= alpaca_module._CANCEL_VERIFY_ATTEMPTS


def test_flatten_waits_out_a_take_profit_legs_cancel_to_settle(monkeypatch) -> None:
    """A listed take-profit leg holds the flatten open on its own.

    A stop that filled on a partial close leaves the take profit as the only
    working protection, and the verify's predicate cannot narrow to stop
    orders: what reserves the position's quantity is whatever is still
    listed on the reducing side, and that leg is a limit (#606 mutation
    survivor).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    client.parent.legs[1].status = "filled"
    client.cancel_settles = False

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (problem,) = outcome.failed
    assert problem.startswith("AAPL:orders-still-working:")
    assert client.close_calls == []
    assert client.submitted == []
    assert _open_listing_count(client) >= alpaca_module._CANCEL_VERIFY_ATTEMPTS


def test_the_orphan_sweep_waits_for_a_single_legs_cancel_to_settle(
    monkeypatch,
) -> None:
    """One listed cancelled leg keeps the STOPPED sweep from reporting done.

    A bracket whose take profit already filled leaves one leg to cancel, and
    the sweep's verify is "any id I cancelled is still listed": a predicate
    that needed two orders would read that leg as gone and let the daemon
    stamp STOPPED over a leg that can open a short (#606 mutation survivor).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(
        positions=[], take_profit_filled=True, cancel_settles=False
    )

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert outcome.failed == ("sl-leg:still-working",)
    assert outcome.completed == 1, "the broker did accept the cancel"


def test_the_orphan_sweep_waits_for_the_slower_of_two_legs_to_settle(
    monkeypatch,
) -> None:
    """One still-listed cancelled leg is enough to keep the sweep incomplete.

    The sweep's verify predicate is "any id I cancelled is still listed", so
    a bracket whose legs settle inside the window cannot release a second
    bracket on the same symbol whose leg has not. Widening it to "all of them"
    - or narrowing it to "more than one" - lets the sweep report itself
    complete over a leg that can still open a short, and the daemon stamps
    STOPPED over it (#606 mutation survivor).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(positions=[], cancel_settles=False)
    slow_stop = _FakeOrder(
        "slow-sl",
        "AAPL",
        "sell",
        order_type="stop",
        order_class="bracket",
        status="held",
        qty=1.0,
        stop_price=90.0,
    )
    slow_parent = _FakeOrder(
        "slow-parent",
        "AAPL",
        "buy",
        order_type="market",
        order_class="bracket",
        status="filled",
        legs=[slow_stop],
    )
    client.parents.append(slow_parent)
    client.history.update({slow_parent.id: slow_parent, slow_stop.id: slow_stop})
    real_cancel = client.cancel_order_by_id

    def _settle_the_first_bracket(order_id: str) -> None:
        real_cancel(order_id)
        if order_id in {"tp-leg", "sl-leg"}:
            # The first bracket's cancels land at once; the second's never do.
            client.history[order_id].status = "canceled"

    client.cancel_order_by_id = (  # type: ignore[method-assign]
        _settle_the_first_bracket
    )

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert "slow-sl:still-working" in outcome.failed
    assert "sl-leg:still-working" not in outcome.failed


def test_the_cancel_confirm_budget_is_ten_seconds(production_cancel_waits: None) -> None:
    """The exit path's bounded wait for a cancel to leave the book.

    The other tests shorten the pause between reads, so a changed budget would
    pass them; this pins the real one.
    """
    budget = (
        alpaca_module._CANCEL_CONFIRM_ATTEMPTS
        * alpaca_module._CANCEL_CONFIRM_INTERVAL_SECONDS
    )
    assert budget == 10.0


def test_the_verify_window_itself_covers_papers_settle_lag(
    production_cancel_waits: None,
) -> None:
    """Pin the window's size, not just its shape (#569, #574).

    Every other test here shrinks ``_CANCEL_VERIFY_INTERVAL_SECONDS`` to
    0.001, so "tuning" either constant down would bring the #569 regression
    back with green CI. This one keeps the production constants and records
    the sleeps a never-settling book actually waits through: the window must
    cover the ~3.0 s close-fill lag (#591), which is longer than the ~1.0 s
    cancel-settle lag (#569), read exactly ``_CANCEL_VERIFY_ATTEMPTS`` times,
    and never sleep after the last read.

    The recorder is passed in rather than monkeypatched over
    ``asyncio.sleep``: a process-wide patch would also silence the waits of
    any other coroutine alive in this worker, and these numbers are the
    whole point of the test. A new test of this window - or a new caller of
    it - has to record the ``sleep`` it injects, never the module-level
    ``asyncio.sleep``: patching that one is what would make this guard
    measure nothing (#606 review).
    """
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    reads = 0

    async def _never_clears() -> list[object]:
        nonlocal reads
        reads += 1
        return [object()]

    orders, cleared = asyncio.run(
        alpaca_module._reread_book_until_clear(
            _never_clears, lambda book: bool(book), sleep=_record_sleep
        )
    )

    assert cleared is False
    assert orders
    assert reads == alpaca_module._CANCEL_VERIFY_ATTEMPTS
    # One interval between reads and none after the last: the total wait is
    # (attempts - 1) x interval, and it has to cover the *longer* of the two
    # lags this window serves - ~1.0 s for an accepted cancel (#569) and ~3 s
    # for an accepted close's fill (#591). 3.0 s is the floor the second lag
    # needs, so the test holds it.
    assert sleeps == [alpaca_module._CANCEL_VERIFY_INTERVAL_SECONDS] * (reads - 1)
    assert sum(sleeps) >= 3.0
    # ...and from above, because the window is paid once per symbol inside the
    # account order lock: the ``_order_book_lock`` docstring's "~24 stuck
    # symbols" is exactly ``ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS`` / window, so
    # widening the window silently shrinks how many symbols one kill-switch
    # pass can dis-arm before every other submission on the account times out.
    # The exit-marker window pins both sides for the same reason (#606 review).
    # The count is for an uncontended database only: the durable pending-restore
    # write under the same lock can wait up to SQLite's 30 s busy timeout (#692).
    assert ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS / sum(sleeps) >= 24


def test_the_verify_window_reads_before_it_first_sleeps() -> None:
    """The first read is immediate: no interval is paid before the book is read.

    ``sleeps == [interval] * (reads - 1)`` cannot tell a leading sleep from a
    trailing one - moving the interval ahead of the first read keeps both the
    count and the total, while making every sweep pay a full interval before
    it learns anything about the book. The order of the two event kinds is
    what pins it, and the last event being a read pins the other side
    (#606 mutation survivor).
    """
    events: list[str] = []

    async def _record_sleep(seconds: float) -> None:
        events.append("sleep")

    async def _never_clears() -> list[object]:
        events.append("read")
        return [object()]

    asyncio.run(
        alpaca_module._reread_book_until_clear(
            _never_clears, lambda book: bool(book), sleep=_record_sleep
        )
    )

    assert events == (["read", "sleep"] * (alpaca_module._CANCEL_VERIFY_ATTEMPTS - 1)) + [
        "read"
    ]


def test_list_protective_stops_drops_a_stop_with_an_unreadable_id() -> None:
    """A stop the broker named unreadably cannot be amended, so it is not listed.

    ``_control_order_id`` reads an empty or unusable id as ``None``, and
    ``_protective_stop_of`` refuses such a candidate. Without that guard the
    stop comes back as a ``ProtectiveStop`` keyed on ``None``: the trailing
    path logs an amendment of nothing and the position's real protection is
    never trailed (#606 mutation survivor).
    """
    client = _FakeTradingClient(
        positions=[_FakePosition("AAPL", 10.0)],
        orders=[
            _FakeOrder(
                "", "AAPL", "sell", order_type="stop", stop_price=190.0, qty=1.0
            )
        ],
    )

    stops = asyncio.run(_adapter(client).list_protective_stops())

    assert stops == []


def test_a_never_settling_done_for_day_leg_keeps_the_orphan_sweep_incomplete(
    monkeypatch,
) -> None:
    """A leg out for the session is not a removed leg.

    B1 moved ``done_for_day`` into the resting set: it resumes with the next
    session, so a cancel that reads back that way is not proof the leg is
    gone. The daemon gates the STOPPED stamp on this sweep being complete, so
    if a leg in that state were called gone the deployment would be stamped
    stopped over a leg that can open a short on the next session's open
    (#606 pre-mortem).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _LateSettlingBracketClient(
        positions=[], settle_after_reads=None, unsettled_status="done_for_day"
    )

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert sorted(outcome.failed) == ["sl-leg:still-working", "tp-leg:still-working"]
    assert outcome.completed == 2, "the broker did accept both cancels"


def test_the_test_double_reserves_on_the_general_boundary_not_the_sweep_one() -> None:
    """What this file's double refuses a close over, and why the shared fake differs.

    ``_FakeTradingClient`` refuses a close while a reducing order still holds
    the position's quantity, so ``_resting`` is a second spelling of the broker
    rule ``tests/fakes/alpaca.py`` models - and a deliberately different one:
    it reads the *general* terminal set, so ``done_for_day`` does not reserve
    here even though the sweeps keep such a leg resting, and the six statuses
    the shared fake names in ``_FAKE_NON_RESERVING_RESTING_STATUSES`` are not
    named here at all. Neither model can be tied to the other by an assertion,
    because a module outside ``tests/fakes`` that imports the fakes loses its
    money-path gating (``tests/test_ci_skip_report.py`` enforces exactly that);
    so both differences are named where they are written, and this is the
    spelling this file's doubles are pinned to (#606 pre-mortem).
    """
    reserving = {
        status
        for status in _NON_TERMINAL_LEG_STATUSES
        if _resting(SimpleNamespace(status=status))
    }

    assert reserving == {
        "accepted",
        "accepted_for_bidding",
        "calculated",
        "held",
        "new",
        "partially_filled",
        "pending_cancel",
        "pending_new",
        "pending_replace",
        "pending_review",
        "stopped",
        "suspended",
    }
    assert "done_for_day" not in reserving


def test_the_verify_window_returns_cleared_once_the_book_clears() -> None:
    """The window ends the moment the thing it waits for is gone.

    ``cleared`` is the only signal a caller gets that the wait ended early,
    and the sweep holding the account order lock for its whole length is what
    a reader of that flag can stop - so the flag, not just the last listing,
    has to be right. Reads stop at the first clear: a window that kept
    polling after the book cleared would hold the lock for reasons nobody
    asked for, and one that never claimed the clear would report a bounded
    failure for a book that is already quiet.
    """
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    reads = 0

    async def _clears_on_the_second_read() -> list[object]:
        nonlocal reads
        reads += 1
        return [] if reads > 1 else [object()]

    orders, cleared = asyncio.run(
        alpaca_module._reread_book_until_clear(
            _clears_on_the_second_read,
            lambda book: bool(book),
            sleep=_record_sleep,
        )
    )

    assert cleared is True
    assert orders == []
    assert reads == 2
    assert sleeps == [alpaca_module._CANCEL_VERIFY_INTERVAL_SECONDS]


def test_the_verify_window_waits_on_its_predicate_not_on_an_empty_book() -> None:
    """What ends the window is the sweep's predicate, not the book being empty.

    The orphan sweep passes a predicate about the orders *it cancelled* and
    keeps whatever else works on the book, so a book that is non-empty long
    after those cancels settled must still end the wait - and a book left
    holding nothing but an unsettled cancelled leg must keep it. A check on
    the listing's emptiness does neither.
    """
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    reads = 0

    async def _cancelled_leg_leaves_an_unrelated_order_behind() -> list[object]:
        nonlocal reads
        reads += 1
        return ["unrelated"] if reads > 1 else ["cancelled-leg"]

    orders, cleared = asyncio.run(
        alpaca_module._reread_book_until_clear(
            _cancelled_leg_leaves_an_unrelated_order_behind,
            lambda book: "cancelled-leg" in book,
            sleep=_record_sleep,
        )
    )

    assert cleared is True
    assert orders == ["unrelated"]
    assert reads == 2
    assert sleeps == [alpaca_module._CANCEL_VERIFY_INTERVAL_SECONDS]


def test_flatten_succeeds_when_the_close_fills_inside_the_verify_window(
    monkeypatch,
) -> None:
    """The position verify re-read waits out the close fill before reporting.

    Paper 2026-12-04 (#322 re-test, #591): ``close_position`` is accepted but
    the market close has not filled when the position re-read runs, so the
    just-closed symbol was still listed and the sweep reported it refused
    although the flatten itself succeeded and the book was flat seconds
    later. A position that clears inside the bounded window must complete.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _SlowFillingCloseClient(
        positions=[_FakePosition("AAPL", 10.0)],
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        close_fill_after_reads=2,
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert outcome.failed == ()
    assert client.cancelled == ["sl-1"]
    assert client.close_calls == ["AAPL"]
    assert client.positions == []


def test_flatten_still_reports_a_position_that_never_clears(
    monkeypatch,
) -> None:
    """The window is bounded: a position still open after it is still reported.

    Fail-closed is unchanged - a close the broker accepted whose fill never
    lands keeps the deployment unenforced, with the symbol named.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _SlowFillingCloseClient(
        positions=[_FakePosition("AAPL", 10.0)], close_fill_after_reads=None
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert outcome.failed == ("AAPL",)
    assert client.close_calls == ["AAPL"]
    assert client.positions != []


def test_the_orphan_sweep_waits_out_a_slow_cancel_before_reporting_it(
    monkeypatch,
) -> None:
    """The orphan sweep's verify has the same ~0.5-1.0 s paper window (#569).

    Its cancels are verified by the same kind of re-read, so a cancel that
    settles inside the bounded window is not reported ``still-working`` and
    the sweep completes.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _LateSettlingBracketClient(positions=[], settle_after_reads=4)

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    assert outcome.failed == ()


def test_a_status_less_orphan_leg_rests_and_is_named_in_failed() -> None:
    """A leg whose status cannot be read still rests, and the sweep names it.

    ``_order_status`` reads an absent/unreadable status as ``""``; the sweeps'
    gone set is a denylist, so that leg is not silently dropped. If the broker
    then refuses the cancel, the orphan sweep must report the leg id in
    ``failed`` rather than treating the unreadable status as gone.
    """
    client = _BracketPositionClient(
        positions=[], take_profit_filled=True, oco_siblings=False
    )
    client.parent.legs[1].status = None
    real_cancel = client.cancel_order_by_id

    def _refuse_the_status_less_cancel(order_id: str) -> None:
        if order_id == "sl-leg":
            client.cancelled.append(order_id)
            raise RuntimeError("422: order status is unreadable")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_the_status_less_cancel  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert client.cancelled == ["sl-leg"]
    assert any("sl-leg" in item for item in outcome.failed)


@pytest.mark.parametrize("status", ["canceled", "expired", "rejected"])
def test_a_refused_cancel_is_excused_for_an_order_that_left_without_executing(
    status: str,
) -> None:
    """The excusal itself, in every spelling that earns it.

    The tests beside this one pin what the excusal must *refuse* - a fill, a
    part fill, an unreadable status. This one pins what it must accept, so a
    narrowed ``_GONE_WITHOUT_EXECUTING`` cannot quietly turn every real
    bracket's second cancel into a sweep failure (and, in the flatten, into a
    restored second stop beside the live one). The broker's OCO takes the
    sibling with the cancelled leg, so the second cancel of the pair is
    refused for an order that already left without executing (#606 mutation
    survivor).
    """
    client = _BracketPositionClient(positions=[], take_profit_filled=True)
    real_cancel = client.cancel_order_by_id

    def _refuse_a_cancel_the_broker_already_took(order_id: str) -> None:
        if order_id == "sl-leg":
            # The sibling the take profit took with it: the broker refuses the
            # cancel and leaves the order in the state it died in.
            client.history["sl-leg"].status = status
            raise RuntimeError(f"422: order is {status}")
        real_cancel(order_id)

    client.cancel_order_by_id = (  # type: ignore[method-assign]
        _refuse_a_cancel_the_broker_already_took
    )

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    assert outcome.failed == ()


def test_a_refused_cancel_is_not_excused_for_an_order_that_filled() -> None:
    """The excusal is for an order that left *without* executing.

    Absent from the resting book is not by itself proof of a cancel: an order also
    leaves the book by executing, and the sell stop that fills on a flat position
    opens a short. Excusing that cancel would let the orphan sweep report a complete
    sweep over a position the broker just opened, so the id is resolved to its
    terminal state and only ``canceled``/``expired``/``rejected`` excuse it.
    """
    client = _BracketPositionClient(positions=[], oco_siblings=False)
    real_cancel = client.cancel_order_by_id

    def _refuse_a_cancel_that_filled(order_id: str) -> None:
        if order_id == "sl-leg":
            # The stop filled as the cancel was sent: the broker refuses the cancel
            # and keeps the order as filled.
            client.history["sl-leg"].status = "filled"
            raise RuntimeError("422: order is already filled")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_a_cancel_that_filled  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert any("sl-leg" in item for item in outcome.failed)


def test_a_refused_cancel_is_not_excused_for_an_order_that_partly_filled() -> None:
    """A stop that executed cannot be excused by its terminal state.

    A sell stop that partly fills and is then cancelled reads back as ``canceled`` -
    with the quantity it filled. The terminal state alone would excuse the
    refusal, the sweep would report itself complete, and the daemon would stamp
    STOPPED enforced while that fill sits open - on a flat symbol it is a short.
    So the excusal also needs the order to have filled nothing.
    """
    client = _BracketPositionClient(positions=[], oco_siblings=False)
    real_cancel = client.cancel_order_by_id

    def _refuse_a_cancel_that_partly_filled(order_id: str) -> None:
        if order_id == "sl-leg":
            # The leg filled as the cancel was sent: the broker keeps the order,
            # cancelled, with the quantity it managed to execute.
            client.history["sl-leg"].status = "canceled"
            client.history["sl-leg"].filled_qty = 4.0
            raise RuntimeError("422: order is already filled")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_a_cancel_that_partly_filled  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert any("sl-leg" in item for item in outcome.failed)


def test_a_lost_cancel_reply_still_counts_as_a_removed_protection() -> None:
    """The broker removed the order but the reply was lost: the re-read is the proof.

    The stop leg is this position's only order, so nothing else in the sweep makes
    the protection "removed": the excusal itself has to. Otherwise a refused close
    would report the position as protected and leave it naked.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)],
        take_profit_filled=True,
        oco_siblings=False,
        close_error=RuntimeError("broker refused to close"),
    )
    real_cancel = client.cancel_order_by_id

    def _lose_the_reply(order_id: str) -> None:
        real_cancel(order_id)
        raise RuntimeError("no reply to the cancel")

    client.cancel_order_by_id = _lose_the_reply  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    assert outcome.failed == ("AAPL:close:broker refused to close",)
    assert not any("NO-STOP-RESTORED" in item for item in outcome.failed)
    restored = [order for order in client.orders if order.order_type == "stop"]
    assert [(order.stop_price, order.qty) for order in restored] == [(95.0, 10.0)]


def test_a_refused_cancel_is_settled_by_id_without_a_fresh_book() -> None:
    """The excusal is one read by id, not a book listing per refused cancel.

    A terminal state read by id already proves the order is not resting, so the
    excusal no longer re-lists the page-limited nested history for every refusal:
    on a mature account a sweep with two refusals would issue two 20-page nested
    listings, and a rate limit there fails the sweep closed. The refusal is settled
    by id instead - where this leg still reads as ``held``, so the refusal stands -
    and the flatten's failure report, the untouched close and the restore it refuses
    are all still there.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], oco_siblings=False
    )
    real_cancel = client.cancel_order_by_id
    real_get = client.get_orders
    reads = {"all": 0}

    def _lose_the_book_on_the_second_all_listing(filter=None):  # noqa: A002
        status = str(getattr(getattr(filter, "status", None), "value", "open")).lower()
        if status == "all":
            reads["all"] += 1
            if reads["all"] > 1:
                raise RuntimeError("order book unreachable")
        return real_get(filter)

    client.get_orders = _lose_the_book_on_the_second_all_listing  # type: ignore[method-assign]

    def _refuse_the_stop_leg(order_id: str) -> None:
        if order_id == "sl-leg":
            raise RuntimeError("cancel rejected")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_the_stop_leg  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    # The restore was refused on a book nobody could read, and the reason says so: a
    # stop placed beside an order nobody could list reduces the position twice, and
    # the extra one is an orphan the moment the first fills.
    assert outcome.failed == ("AAPL:cancel:sl-leg:cancel rejected;NO-STOP-RESTORED",)
    assert client.close_calls == []
    # Two ``status=all`` listings: the flatten's own book and the restore's re-read.
    # The refusal cost none of its own - a test that only checked the outcome would
    # also pass if the excusal verified nothing at all.
    assert reads["all"] == 2
    # Nothing was submitted: no second stop next to one the broker may still hold.
    restored = [order for order in client.orders if order.order_type == "stop"]
    assert [(order.stop_price, order.qty) for order in restored] == []


def test_a_refused_cancel_is_not_excused_by_a_broker_that_cannot_find_the_order() -> None:
    """A 404 proves nothing: the refusal stands rather than being excused."""
    client = _BracketPositionClient(positions=[], oco_siblings=False)
    real_cancel = client.cancel_order_by_id

    def _refuse_the_stop_leg(order_id: str) -> None:
        if order_id == "sl-leg":
            raise RuntimeError("cancel rejected")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_the_stop_leg  # type: ignore[method-assign]

    def _lose_the_order(order_id: str):
        raise RuntimeError(f"404: order {order_id} not found")

    client.get_order_by_id = _lose_the_order  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert any("sl-leg" in item for item in outcome.failed)


def test_a_refused_cancel_is_not_excused_when_the_broker_cannot_answer_by_id() -> None:
    """A read that raises proves nothing either: the refusal stands.

    The orphan sweep's excusal is a read by id, and a broker that answers it with
    an error - a 503, a dropped connection, a rate limit - has not shown that the
    order left the book. Excusing the cancel on it would report a clean sweep while
    the leg still rests, or, in the flatten, close a position whose stop still
    reserves its quantity.
    """
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy")],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    def _refuse(order_id: str) -> None:
        client.cancelled.append(order_id)
        raise RuntimeError("cancel rejected")

    client.cancel_order_by_id = _refuse  # type: ignore[method-assign]

    def _cannot_answer(order_id: str):
        raise RuntimeError("503: broker unavailable")

    client.get_order_by_id = _cannot_answer  # type: ignore[method-assign]
    adapter = _adapter(client)

    assert asyncio.run(adapter._cancel_already_gone(client, "entry-1")) is False

    outcome = asyncio.run(adapter.close_all_positions())

    assert outcome.complete is False
    assert outcome.failed == ("AAPL:cancel:entry-1:cancel rejected",)
    assert client.close_calls == []


def test_the_flatten_resolves_a_held_leg_symbol_from_its_parent() -> None:
    """A leg that carries no symbol is still this symbol's order to cancel.

    The flatten filters the working book by the order's own symbol, and a held
    stop leg can arrive without one. Read as "another symbol" it survives the
    cancel, its stop goes on reserving the position's quantity, and the close is
    refused for that reservation - a flatten that cannot finish. The parent the
    leg rests under names the symbol, exactly as the orphan sweep resolves it.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], oco_siblings=False
    )
    # The broker reports the held stop leg without a symbol of its own.
    client.parent.legs[1].symbol = ""

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert outcome.failed == ()
    assert client.cancelled == ["tp-leg", "sl-leg"]
    assert client.close_calls == ["AAPL"]


def test_a_refused_close_restores_a_symbol_less_held_stop_leg() -> None:
    """The stop price must be read through the parent, not the leg's own symbol.

    The flatten's book places a symbol-less held leg on this symbol through the
    parent it rests under, but the leg is still a top-level entry whose own
    symbol is empty. A stop-price lookup that filters on the order's own symbol
    then finds nothing, and a refused close restores no stop at all - a naked
    position reported as merely failed.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)],
        oco_siblings=False,
        close_error=RuntimeError("broker refused to close"),
    )
    client.parent.legs[1].symbol = ""

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.failed == ("AAPL:close:broker refused to close",)
    assert not any("NO-STOP-RESTORED" in item for item in outcome.failed)
    restored = [order for order in client.orders if order.order_type == "stop"]
    assert [(order.stop_price, order.qty, order.side) for order in restored] == [
        (95.0, 10.0, "sell")
    ]


def test_a_symbol_less_held_stop_the_broker_keeps_is_not_duplicated() -> None:
    """A refused cancel leaves the leg working, and the restore must see it.

    The broker refused the stop leg's cancel, so it still rests - placed on this
    symbol through its parent, with no symbol of its own. Re-reading the book
    for the restore has to resolve that leg the same way, or the restore places
    a second stop beside it: two stops reduce the position twice, and the extra
    one is an orphan the moment the first fills.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], oco_siblings=False
    )
    client.parent.legs[1].symbol = ""
    real_cancel = client.cancel_order_by_id

    def _refuse_the_stop_leg(order_id: str) -> None:
        if order_id == "sl-leg":
            raise RuntimeError("cancel rejected")
        real_cancel(order_id)

    client.cancel_order_by_id = _refuse_the_stop_leg  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.failed == ("AAPL:cancel:sl-leg:cancel rejected",)
    assert client.close_calls == []
    # The leg the broker kept is the working stop: nothing may be submitted.
    assert client.submitted == []


def test_a_held_leg_with_no_readable_id_and_no_symbol_fails_the_flatten_closed() -> None:
    """A leg nobody can name is still this flatten's order to verify.

    The held-leg lookup was scoped to this symbol's parents, so a leg it
    returns belongs to this flatten even when neither the leg nor its parent
    yields a readable id or a symbol of its own. Dropping it would let the
    flatten close over a protection nobody verified; keeping it means the
    flatten refuses on the unreadable id instead.
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], oco_siblings=False
    )
    client.parent.legs[1].id = None
    client.parent.legs[1].symbol = ""

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    (problem,) = outcome.failed
    assert problem.startswith("AAPL:unreadable-order:")
    assert client.close_calls == []


def test_flatten_refuses_a_full_held_leg_page() -> None:
    """A history longer than the page budget cannot be vouched for."""
    client = _FullHeldLegPageClient(positions=[_FakePosition("AAPL", 10.0)])

    with pytest.raises(RuntimeError, match="refusing to treat the list as complete"):
        asyncio.run(_adapter(client).close_all_positions())


def test_the_orphan_sweep_verifies_the_cancels_it_sent(monkeypatch) -> None:
    """An accepted cancel is not a removed leg, and the sweep has to check.

    Alpaca keeps a cancel it accepted listed as ``pending_cancel`` until it settles,
    and a leg that is still listed can still fill. The daemon gates the STOPPED stamp
    on this sweep being complete, so a sweep that counted the acknowledgement as done
    would let a deployment be stamped stopped over a leg that can open a short.
    ``cancel_settles=False`` keeps the legs listed past the bounded verify window.
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _BracketPositionClient(positions=[], cancel_settles=False)

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert sorted(outcome.failed) == [
        "sl-leg:still-working",
        "tp-leg:still-working",
    ]
    assert outcome.completed == 2, "the broker did accept both cancels"
    # The held leg is only visible under its filled parent, so the verification
    # cannot be an open-orders re-read: it has to be the whole working book.
    # The bounded verify re-reads it, so there is one ``status=all`` listing
    # before the cancels plus exactly one per verify poll - a never-settling
    # book polls the full ``_CANCEL_VERIFY_ATTEMPTS`` window (#574).
    verified_with = [
        request
        for request in client.order_filters
        if str(getattr(getattr(request, "status", None), "value", "open")).lower()
        == "all"
    ]
    assert len(verified_with) == 1 + alpaca_module._CANCEL_VERIFY_ATTEMPTS
    assert verified_with[-1].nested is True


def test_the_orphan_sweep_reports_a_verification_it_could_not_make() -> None:
    """A book that cannot be read cannot vouch for the legs it removed."""
    client = _BracketPositionClient(positions=[])
    real_get = client.get_orders

    def _lose_the_book_on_the_second_all_listing(filter=None):  # noqa: A002
        status = str(getattr(getattr(filter, "status", None), "value", "open")).lower()
        if status == "all" and client.cancelled:
            raise RuntimeError("order book unreachable")
        return real_get(filter)

    client.get_orders = _lose_the_book_on_the_second_all_listing  # type: ignore[method-assign]

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert any(item.startswith("verify:") for item in outcome.failed)


def test_a_held_leg_with_no_readable_id_is_reported_not_dropped() -> None:
    """A leg the adapter cannot address is reported, not silently dropped.

    The merge keeps an entry with an unreadable id on purpose: dropping it would
    hide the leg from every sweep that follows, and a leg nobody reports is a leg
    nobody removes. The orphan sweep then names it as unidentifiable instead of
    completing over it, and the flatten does not close a position the leg still
    reserves.
    """
    client = _BracketPositionClient(positions=[])
    client.parent.legs[1].id = ""  # the held stop leg, still nested under its parent

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is False
    assert any("order:''" in item for item in outcome.unidentified)

    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    client.parent.legs[1].id = ""

    outcome = asyncio.run(_adapter(client).close_all_positions())

    # The flatten reports the leg it cannot address instead of closing over it, and
    # it does not let the position go naked either: the leg still works.
    assert outcome.complete is False
    assert any("unreadable-order:''" in item for item in outcome.failed)
    assert client.close_calls == []
    assert not any("NO-STOP-RESTORED" in item for item in outcome.failed)


def test_the_orphan_sweep_places_a_leg_by_the_parent_it_rests_under() -> None:
    """A leg with no symbol of its own belongs to its parent's position.

    The guard that keeps this sweep off a live position reads the order's symbol.
    A leg that arrives without one would read as "no position" and be cancelled -
    disarming the very position the sweep promises not to touch.
    """
    live = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    live.parent.legs[1].symbol = ""
    flat = _BracketPositionClient(positions=[])
    flat.parent.legs[1].symbol = ""

    assert asyncio.run(_adapter(live).cancel_orphaned_protections()).complete is True
    # Both legs sit on the parent's symbol, so neither is touched.
    assert live.cancelled == []
    assert "sl-leg" not in live.cancelled

    orphaned = asyncio.run(_adapter(flat).cancel_orphaned_protections())

    assert orphaned.complete is True
    assert "sl-leg" in flat.cancelled


def test_the_orphan_sweep_never_cancels_a_leg_whose_symbol_cannot_be_resolved() -> None:
    """#633: a leg AND its parent both without a symbol name no position.

    Read as "", the leg would be cancelled while other deployments hold live
    positions (the scoped STOPPED path runs this account-wide sweep) - it may
    be a live position's stop. It is reported ``unidentified`` instead, so the
    sweep fails closed and the leg rests.
    """
    client = _BracketPositionClient(positions=[_FakePosition("MSFT", 5.0)])
    client.parent.symbol = ""
    for leg in client.parent.legs:
        leg.symbol = ""

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert client.cancelled == []
    assert outcome.complete is False
    assert any(
        item.startswith("leg:") and item.endswith(":unresolved-symbol")
        for item in outcome.unidentified
    ), outcome


def test_the_orphan_sweep_never_cancels_a_symbol_less_top_level_order() -> None:
    """#633: a top-level working order with no symbol and no parent to read one
    from is reported ``order:<id>:unresolved-symbol`` and left resting."""
    client = _FakeTradingClient(orders=[_FakeOrder("rogue", "", "sell")])

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert client.cancelled == []
    assert outcome.unidentified == ("order:rogue:unresolved-symbol",)
    assert outcome.complete is False


def test_the_orphan_sweep_scopes_its_verification_to_the_symbols_it_cancelled() -> None:
    """The verification is not a second account-wide history scan.

    The daemon runs this sweep every sync tick and retries while it is incomplete,
    so two 20-page account-wide scans per pass is what turns a long order history
    into a rate limit - and a rate limit fails the sweep closed. A leg is found
    under the filled parent of its own symbol, so those symbols are enough.
    """
    client = _BracketPositionClient(positions=[])

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    verification = _status_all_requests(client)[-1]
    assert verification.symbols == ["AAPL"]
    # A symbol nobody could resolve is never cancelled, so it never widens the
    # verification either (#633, see
    # test_the_orphan_sweep_never_cancels_a_leg_whose_symbol_cannot_be_resolved).


def test_the_orphan_sweep_scopes_its_verification_after_two_cancels_on_one_symbol() -> None:
    """Two cancelled ids on one symbol are two cancels, not an account-wide re-read.

    ``oco_siblings=False`` models a broker that leaves the sibling working when the
    other leg is cancelled, so both legs of the one orphaned bracket are cancelled
    here: two ids, one symbol. Counting the ids instead of the symbols they sit on
    is what made the verification fall back to a second account-wide 20-page scan
    on every daemon tick, and a rate limit fails the sweep closed - the retry then
    pays the same price. The scope is bounded by the symbols the sweep touched, so
    it stays scoped however many of their cancels it made.
    """
    client = _BracketPositionClient(positions=[], oco_siblings=False)

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    # Both legs are cancelled, both under the one symbol.
    assert client.cancelled == ["tp-leg", "sl-leg"]
    verification = _status_all_requests(client)[-1]
    assert verification.symbols == ["AAPL"]


def test_the_orphan_sweep_scopes_its_verification_over_two_brackets_on_one_symbol() -> None:
    """Two orphaned brackets on one symbol are two symbols to verify on, not twenty pages.

    The same id-vs-symbol miscount as the single bracket, from a second filled
    parent on the symbol: the sweep cancelled four ids, and still has to verify
    against the one symbol it cleared.
    """
    first = _BracketPositionClient(positions=[])
    second = _BracketPositionClient(positions=[])
    second.parent.id = "parent-2"
    second.parent.legs[0].id = "tp-leg-2"
    second.parent.legs[1].id = "sl-leg-2"
    second.history = {order.id: order for order in second.parent.legs} | {
        second.parent.id: second.parent
    }
    first.history.update(second.history)
    first.parents.append(second.parent)
    # The open listing shows the second bracket's take profit, as it does the first's.
    first.orders.append(second.parent.legs[0])

    outcome = asyncio.run(_adapter(first).cancel_orphaned_protections())

    assert outcome.complete is True
    assert sorted(first.cancelled) == ["sl-leg", "sl-leg-2", "tp-leg", "tp-leg-2"]
    verification = _status_all_requests(first)[-1]
    assert verification.symbols == ["AAPL"]


def test_cancel_orphaned_protections_cancels_a_held_stop_leg() -> None:
    """A stop leg that outlives its position must not survive a stop.

    ``status=open`` never lists it, and a triggered sell-stop with nothing to
    sell opens a short - so the sweep reads the leg from the filled parent and
    cancels the leg, not the (uncancelable) filled parent.
    """
    client = _BracketPositionClient(positions=[])

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    assert outcome.failed == ()
    # The take profit first, then the held stop leg the broker's OCO already removed
    # with it - a refusal for an order no longer resting is not a failure.
    assert client.cancelled == ["tp-leg", "sl-leg"]
    assert "parent" not in client.cancelled
    held_leg_requests = _status_all_requests(client)
    assert held_leg_requests, "the held stop leg must come from a status=all listing"
    assert held_leg_requests[0].nested is True
    # Account-wide, and bounded: a bracket's take profit names the symbol a held stop
    # leg rests on, but an OTO entry - which the adapter submits for an unbounded take
    # profit - has a stop leg and no take-profit sibling to derive the symbol from.
    assert not held_leg_requests[0].symbols


def test_cancel_orphaned_protections_leaves_a_held_stop_leg_of_a_live_position() -> None:
    """The orphan sweep must not disarm a live bracket position.

    The held leg is invisible to ``status=open``, so a sweep that did not see it
    could not have skipped it: the position check has to cover it too.
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])

    outcome = asyncio.run(_adapter(client).cancel_orphaned_protections())

    assert outcome.complete is True
    assert client.cancelled == []


def test_cancel_orphaned_protections_refuses_a_full_held_leg_page() -> None:
    """A history longer than the page budget cannot be vouched for."""
    client = _FullHeldLegPageClient(
        positions=[], orders=[_FakeOrder("tp-open", "AAPL", "sell", order_type="limit")]
    )

    with pytest.raises(RuntimeError, match="refusing to treat the list as complete"):
        asyncio.run(_adapter(client).cancel_orphaned_protections())


def test_a_full_held_leg_page_pages_back_to_the_parent() -> None:
    """A full page is a mature account, not a truncated listing.

    The listing is newest-first, so the filled parent that owns a resting leg can sit
    behind a page of terminal orders - an account trading one bracket a day fills a
    500-row page within two years. The sweep pages back until a page comes back not
    full, and a full page must not be read as "no parent". The second page here returns
    the boundary row again, as a cursor past the oldest row produces, and the book must
    still hold each order once.
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    newest = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)
    page_one = [
        _FakeOrder(
            f"old-{index}",
            "AAPL",
            "buy",
            status="filled",
            submitted_at=newest - timedelta(seconds=index + 1),
        )
        for index in range(_ALPACA_HELD_LEG_LOOKUP_LIMIT)
    ]
    real_get = client.get_orders
    pages = {"requests": 0}

    def _two_pages(filter=None):  # noqa: A002 - mirrors alpaca-py
        status = str(getattr(getattr(filter, "status", None), "value", "open")).lower()
        if status == "open":
            return real_get(filter)
        client.order_filters.append(filter)
        pages["requests"] += 1
        if pages["requests"] > 1:
            # Second page: the end of the history, the filled bracket parent on it - and
            # the boundary row again, as a cursor past it produces.
            return [page_one[-1], client.parent]
        return page_one

    client.get_orders = _two_pages  # type: ignore[method-assign]

    stops = asyncio.run(_adapter(client).list_protective_stops())

    assert [stop.order_id for stop in stops] == ["sl-leg"]
    # It asked for a second page, and the cursor is past the oldest row of the first -
    # never short of it, where the parent we want could be the one order skipped.
    assert pages["requests"] == 2
    assert _status_all_requests(client)[-1].until == (
        page_one[-1].submitted_at + timedelta(microseconds=1)
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert client.cancelled == ["tp-leg", "sl-leg"]


def test_exit_only_qty_is_capped_to_the_broker_position(monkeypatch) -> None:
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)

    async def _positions():
        return [{"symbol": "AAPL", "qty": 5.0}]

    monkeypatch.setattr(adapter, "get_positions", _positions)
    signal = LiveSignal(
        deployment_id="11111111-1111-1111-1111-111111111111",
        symbol="AAPL",
        action="sell",
        theoretical_price=200.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"risk_sizing_mode": "exit_only"},
    )

    assert asyncio.run(adapter._require_exit_position(signal, 10.0)) == 5.0
    assert asyncio.run(adapter._require_exit_position(signal, 3.0)) == 3.0


def test_exit_only_order_without_a_position_is_refused(monkeypatch) -> None:
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)

    async def _positions():
        return []

    monkeypatch.setattr(adapter, "get_positions", _positions)
    signal = LiveSignal(
        deployment_id="11111111-1111-1111-1111-111111111111",
        symbol="AAPL",
        action="sell",
        theoretical_price=200.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"risk_sizing_mode": "exit_only"},
    )

    with pytest.raises(ValueError, match="no live broker position"):
        asyncio.run(adapter._require_exit_position(signal, 1.0))


def test_intraday_lookback_covers_the_trading_time_requested() -> None:
    """5m/15m/30m windows must buy enough *session* time, not calendar time.

    A US session is 6.5 hours on 5 of 7 days. The old `limit * 2.2` minutes
    multiplier under-bought by ~5x, so the broker returned a short history that
    `tail()` silently shipped.
    """
    now = datetime.now(timezone.utc)
    session_fraction = (6.5 / 24.0) * (5.0 / 7.0)
    for timeframe, bar_minutes in (("5m", 5), ("15m", 15), ("30m", 30), ("1h", 60)):
        limit = 200
        start = _alpaca_market_data_start(timeframe, limit)
        calendar_minutes = (now - start).total_seconds() / 60.0
        trading_minutes = calendar_minutes * session_fraction
        assert trading_minutes >= limit * bar_minutes, timeframe


def test_short_history_widens_once_then_refuses(monkeypatch) -> None:
    import pandas as pd

    class _DataClient:
        def __init__(self) -> None:
            self.calls = 0
            self.starts: list[object] = []

        def get_stock_bars(self, request):
            self.calls += 1
            self.starts.append(request.start)
            rows = self.calls  # 1 row, then 2 rows: still short
            frame = pd.DataFrame(
                {
                    "open": [1.0] * rows,
                    "high": [1.0] * rows,
                    "low": [1.0] * rows,
                    "close": [1.0] * rows,
                },
                index=pd.DatetimeIndex(
                    [pd.Timestamp.now(tz="UTC")] * rows, name="timestamp"
                ),
            )
            return SimpleNamespace(df=frame)

    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)
    adapter._connected = True
    client = _DataClient()
    adapter._historical_data_client = client

    with pytest.raises(ValueError, match="shorter history"):
        asyncio.run(adapter.get_market_data("AAPL", timeframe="30m", limit=200))

    assert client.calls == 2
    # The retry widens the window rather than asking for the same one again.
    assert client.starts[1] < client.starts[0]


def test_bulk_response_shape_is_not_read_as_zero() -> None:
    """An unreadable order list must raise, never look like a clean sweep."""
    adapter = _adapter(SimpleNamespace(get_orders=lambda filter=None: object()))

    with pytest.raises(RuntimeError, match="unrecognised shape"):
        asyncio.run(adapter.cancel_open_orders())


def _position_row(**overrides):
    """A broker position row with every money field readable by default."""
    row = {
        "symbol": "AAPL",
        "qty": 1.0,
        "avg_entry_price": 100.0,
        "current_price": 101.0,
        "unrealized_pl": 1.0,
    }
    row.update(overrides)
    return SimpleNamespace(**row)


def test_positions_mark_an_unparseable_qty_instead_of_reading_it_as_flat() -> None:
    """A broker row whose qty cannot be read is flagged, not silently zeroed."""
    client = _FakeTradingClient(
        positions=[_position_row(qty="not-a-number")]
    )
    adapter = _adapter(client)

    positions = asyncio.run(adapter.get_positions())

    assert positions[0]["qty"] == 0.0
    assert positions[0]["qty_unparseable"] is True
    assert positions[0]["qty_raw"] == "not-a-number"


def test_flatten_refuses_to_treat_an_unparseable_qty_as_flat() -> None:
    """The STOPPED stamp is only safe if a malformed qty cannot pass as flat.

    If ``close_all_positions`` read an unreadable qty as zero it would report a
    successful flatten while real exposure stayed open, and the daemon would
    stamp the deployment stopped over a live position.
    """
    client = _FakeTradingClient(
        positions=[_position_row(qty="not-a-number")]
    )
    adapter = _adapter(client)

    with pytest.raises(ValueError, match="unparseable"):
        asyncio.run(adapter.close_all_positions())


def test_cancel_orphaned_protections_refuses_an_unparseable_qty() -> None:
    """The orphan sweep must not treat an unreadable position as flat.

    Reading the row as zero would make its protection look orphaned and cancel a
    stop that is guarding a live position.
    """
    client = _FakeTradingClient(
        positions=[_position_row(qty="nan-ish")],
        orders=[_FakeOrder(id="stop-1", symbol="AAPL", side="sell", order_type="stop")],
    )
    adapter = _adapter(client)

    with pytest.raises(ValueError, match="unparseable"):
        asyncio.run(adapter.cancel_orphaned_protections())


def test_is_flat_uses_a_tolerance_and_rejects_non_finite() -> None:
    """S1244: comparing a broker quantity to 0.0 with `==` is not a flat test."""
    from live_runner.alpaca_adapter import _is_flat

    assert _is_flat(0.0) is True
    assert _is_flat(-0.0) is True
    assert _is_flat(1e-13) is True
    assert _is_flat(-1e-13) is True
    # Far below any tradable unit but still a real quantity.
    assert _is_flat(1e-9) is False
    assert _is_flat(0.5) is False
    assert _is_flat(float("nan")) is False
    assert _is_flat(float("inf")) is False


def test_a_sub_unit_residue_position_is_treated_as_flat() -> None:
    """A residue must not keep a stopped deployment unflattened forever."""
    client = _FakeTradingClient(
        orders=[_FakeOrder("sl-1", "AAPL", "sell", order_type="stop", qty=1e-13)],
        positions=[_FakePosition("AAPL", 1e-13)],
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert client.close_calls == []


def _entry_signal() -> LiveSignal:
    return LiveSignal(
        deployment_id="11111111-1111-1111-1111-111111111111",
        symbol="AAPL",
        action="buy",
        theoretical_price=200.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 195.0, "take_profit": 210.0},
    )


def test_pre_submit_refusal_is_marked_as_not_submitted() -> None:
    adapter = _adapter(_FakeTradingClient())

    with pytest.raises(ValueError, match="finite and positive") as raised:
        asyncio.run(adapter.submit_order(_entry_signal(), qty=0.0))

    # No request could have left the process, so the caller may release its
    # submission lease instead of waiting out the TTL.
    assert is_order_not_submitted(raised.value) is True


def test_broker_write_failure_is_not_marked_as_not_submitted(
    isolated_db_sandbox, monkeypatch
) -> None:
    client = _FakeTradingClient(submit_error=RuntimeError("connection reset"))
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module, "save_live_signal", lambda _signal: (str(uuid4()), True)
    )

    with pytest.raises(RuntimeError, match="connection reset") as raised:
        asyncio.run(adapter.submit_order(_entry_signal(), qty=1.0))

    # The broker may have accepted the order before the connection died, so the
    # caller must treat the outcome as unknown and keep its lease.
    assert is_order_not_submitted(raised.value) is False


# ─── #121 review: what an exit needs to know before it is sized ──────────────


def test_working_order_ids_lists_broker_and_client_order_ids() -> None:
    """A previous exit is matched by its broker id, or by its client order id
    (the signal id) when the broker id was never persisted."""
    client = _FakeTradingClient(
        orders=[
            SimpleNamespace(
                id="o-1", client_order_id="sig-1", symbol="AAPL", side="sell", legs=[]
            ),
            _FakeOrder("o-2", "MSFT", "buy"),
        ]
    )

    ids = asyncio.run(_adapter(client).working_order_ids())

    assert {"o-1", "sig-1", "o-2"} <= set(ids)


def test_alpaca_working_order_ids_include_nested_legs() -> None:
    """An exit working only under a bracket leg's id must still be seen."""
    legs = [
        SimpleNamespace(id="leg-1", client_order_id="leg-sig-1", legs=[]),
        SimpleNamespace(id="leg-2", client_order_id="leg-sig-2", legs=[]),
    ]
    client = _FakeTradingClient(
        orders=[
            SimpleNamespace(
                id="parent-1",
                client_order_id="parent-sig",
                symbol="AAPL",
                side="buy",
                legs=legs,
            )
        ]
    )

    ids = asyncio.run(_adapter(client).working_order_ids())

    assert {"parent-1", "parent-sig", "leg-1", "leg-sig-1", "leg-2", "leg-sig-2"} <= set(ids)


def test_alpaca_exit_qty_floor_absorbs_float_noise_but_never_rounds_up() -> None:
    adapter = _adapter(_FakeTradingClient(positions=[_FakePosition("AAPL", 3.0)]))

    noisy = 2.9999999999999996
    qty = asyncio.run(adapter._require_exit_position(_exit_signal(noisy), noisy))
    assert qty == 3.0
    over = asyncio.run(adapter._require_exit_position(_exit_signal(0.1999999996), 0.1999999996))
    assert over == pytest.approx(0.199999999, abs=1e-15)
    assert over <= 0.1999999996


def test_working_order_ids_sees_an_exit_beyond_the_default_page_of_50_orders() -> None:
    orders = [_FakeOrder(f"o-{index}", "MSFT", "buy") for index in range(120)]
    orders.append(
        SimpleNamespace(
            id="exit-1", client_order_id="sig-exit", symbol="AAPL", side="sell", legs=[]
        )
    )
    client = _FakeTradingClient(orders=orders)

    ids = asyncio.run(_adapter(client).working_order_ids())

    assert {"exit-1", "sig-exit"} <= set(ids)
    assert client.last_order_filter.nested is True
    assert client.last_order_filter.limit == 500


def test_working_order_ids_fails_when_the_order_page_is_full() -> None:
    client = _FakeTradingClient(
        orders=[_FakeOrder(f"o-{index}", "MSFT", "buy") for index in range(500)]
    )

    with pytest.raises(RuntimeError, match="page limit"):
        asyncio.run(_adapter(client).working_order_ids())


def test_working_order_ids_fails_closed_without_an_order_listing() -> None:
    client = SimpleNamespace()

    with pytest.raises(RuntimeError):
        asyncio.run(_adapter(client).working_order_ids())


def test_alpaca_position_qty_tolerance_is_below_one_fractional_share_step() -> None:
    """Alpaca quantities have up to 9 decimals: half a step, never a whole one."""
    tolerance = _adapter(_FakeTradingClient()).position_qty_tolerance("AAPL")

    assert 0.0 < tolerance < 1e-9


# ─── #121 review concern 6: exit quantities round down to 9 decimals ─────────


def _exit_signal(qty: float) -> LiveSignal:
    return LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, "risk_sizing_mode": "exit_only", "qty": qty},
    )


def test_alpaca_exit_qty_rounds_down_to_nine_decimals() -> None:
    """1/3 of a 0.5-share position: 0.1666... closes 0.166666666, never ...667."""
    adapter = _adapter(_FakeTradingClient(positions=[_FakePosition("AAPL", 0.5)]))

    qty = asyncio.run(adapter._require_exit_position(_exit_signal(0.5 / 3), 0.5 / 3))

    assert qty == pytest.approx(0.166666666, abs=1e-15)
    assert qty <= 0.5 / 3


def test_alpaca_exit_qty_below_one_step_is_refused_as_below_step() -> None:
    from live_runner.exit_signals import ExitBelowStepError

    adapter = _adapter(_FakeTradingClient(positions=[_FakePosition("AAPL", 0.5)]))

    with pytest.raises(ExitBelowStepError) as excinfo:
        asyncio.run(adapter._require_exit_position(_exit_signal(4e-10), 4e-10))
    assert excinfo.value.requested_qty == pytest.approx(4e-10)
    assert excinfo.value.qty_step == pytest.approx(1e-9)


def test_alpaca_exit_qty_step_is_one_fractional_share_step() -> None:
    adapter = _adapter(_FakeTradingClient())
    assert adapter.exit_qty_step("AAPL") == pytest.approx(1e-9)


# ─── #145: exits on bracketed positions must free the reserved shares ────────


def _filled_bracket(symbol: str = "AAPL", qty: float = 10.0) -> list[_FakeOrder]:
    """A filled bracket as Alpaca paper showed it (runbook 2026-11-16).

    The take-profit leg is a working top-level order; the stop leg stays
    ``held`` under the filled parent and is invisible to ``status=open``.
    """
    stop_leg = _FakeOrder(
        id="sl-1",
        symbol=symbol,
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=qty,
        stop_price=190.0,
        status="held",
    )
    take_profit = _FakeOrder(
        id="tp-1",
        symbol=symbol,
        side="sell",
        order_type="limit",
        order_class="bracket",
        qty=qty,
        limit_price=210.0,
        status="new",
    )
    # Paper 2026-11-24: the filled parent nests BOTH legs and each leg carries
    # the parent's ``bracket`` class; the take-profit leg additionally shows up
    # top-level in the ``status=open`` listing.
    parent = _FakeOrder(
        id="parent-1",
        symbol=symbol,
        side="buy",
        order_type="market",
        order_class="bracket",
        qty=qty,
        status="filled",
        legs=[take_profit, stop_leg],
    )
    return [parent, take_profit]


def _patched_signal_store(monkeypatch, captured: list[LiveSignal]) -> None:
    def _save(signal: LiveSignal):
        captured.append(signal)
        return str(signal.id or uuid4()), True

    monkeypatch.setattr(alpaca_module, "save_live_signal", _save)
    monkeypatch.setattr(
        alpaca_module, "set_live_signal_broker_order_id", lambda *_a, **_k: True
    )


def _exit_signal_full() -> LiveSignal:
    return LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="sell",
        theoretical_price=200.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "exit_only": True,
            "risk_sizing_mode": "exit_only",
            "signal_intent": "exit",
            "exit_fraction": 1.0,
            "qty": 10.0,
            "explicit_qty": 10.0,
        },
    )


def test_full_exit_on_bracketed_position_cancels_legs_and_closes(
    monkeypatch,
) -> None:
    """The bracket legs reserve the shares; the exit must cancel them first."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    broker_order_id = asyncio.run(adapter.submit_order(_exit_signal_full(), qty=10.0))

    assert broker_order_id
    # Both legs went before the close; the position is flat afterwards.
    assert set(client.cancelled) == {"tp-1", "sl-1"}
    assert client.positions == []
    market_orders = [
        order for order in client.submitted if _type_text(order) == "market"
    ]
    assert len(market_orders) == 1
    # A full exit leaves nothing to re-protect.
    assert not [
        order for order in client.submitted if _class_text(order) == "oco"
    ]


def test_full_exit_over_a_stop_limit_protection_is_not_refused(
    monkeypatch,
) -> None:
    """A stop-limit leg's limit price belongs to the plan's signature too.

    The flat-remainder branch used to leave ``stop_limit_price`` unset while
    the in-lock signature always derived it from the candidates, so every
    full exit over a stop-limit protection was refused as "the working
    protection changed" before any cancel.
    """
    stop_leg = _FakeOrder(
        id="sl-1",
        symbol="AAPL",
        side="sell",
        order_type="stop_limit",
        order_class="bracket",
        qty=10.0,
        stop_price=190.0,
        limit_price=189.0,
        status="held",
    )
    parent = _FakeOrder(
        id="parent-1",
        symbol="AAPL",
        side="buy",
        order_type="market",
        order_class="bracket",
        qty=10.0,
        status="filled",
        legs=[stop_leg],
    )
    take_profit = _FakeOrder(
        id="tp-1",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        qty=10.0,
        limit_price=210.0,
        status="new",
    )
    client = _FakeTradingClient(
        orders=[parent, take_profit],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])

    broker_order_id = asyncio.run(adapter.submit_order(_exit_signal_full(), qty=10.0))

    assert broker_order_id
    assert client.positions == []
    market_orders = [
        order for order in client.submitted if _type_text(order) == "market"
    ]
    assert len(market_orders) == 1


def test_partial_exit_reprotects_remainder_at_original_levels(
    monkeypatch,
) -> None:
    """Partial exit: remaining qty gets SL/TP again at the legs' own levels."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 4.0, "explicit_qty": 4.0}}
    )
    asyncio.run(adapter.submit_order(signal, qty=4.0))

    assert set(client.cancelled) == {"tp-1", "sl-1"}
    # Position went 10 -> 6; the OCO re-protection covers exactly the remainder.
    assert client.positions == [_FakePosition("AAPL", 6.0)] or client.positions[0].qty == 6.0
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 6.0
    assert float(oco[0].take_profit.limit_price) == 210.0
    assert float(oco[0].stop_loss.stop_price) == 190.0
    assert _side_text(oco[0]) == "sell"
    # The persisted signal carried the recovery marker. The market exit is
    # already proven terminal and fully filled when the re-place returns, so
    # the watchdog marker is spent immediately rather than left for the next
    # connect or stream update (#350 review).
    assert captured
    assert "exit_reprotection" in (captured[0].metadata or {})
    assert len(cleared) == 1


def test_partial_exit_reprotects_at_current_trailing_level(monkeypatch) -> None:
    """Trailing amended the broker stop: the remainder keeps THAT level (#145)."""
    orders = _filled_bracket()
    # Trailing moved the held stop leg from the entry's 190 to 195.
    stop_leg = next(leg for leg in orders[0].legs if leg.order_type == "stop")
    stop_leg.stop_price = 195.0
    client = _FakeTradingClient(
        orders=orders,
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 4.0, "explicit_qty": 4.0}}
    )
    asyncio.run(adapter.submit_order(signal, qty=4.0))

    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].stop_loss.stop_price) == 195.0
    assert float(oco[0].take_profit.limit_price) == 210.0


def test_second_partial_exit_releases_the_oco_pair(monkeypatch) -> None:
    """An exit over a position protected by a re-placed OCO releases it too.

    Alpaca's real OCO shape: the parent IS the take-profit (a limit order
    carrying ``limit_price``); the stop is its only leg. Both levels must be
    found - the parent's take-profit price is what the remainder's new OCO
    re-places, per the #145 decision.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id=str(uuid4()),
                symbol="AAPL",
                side="sell",
                order_type="limit",
                order_class="oco",
                qty=6.0,
                limit_price=210.0,
                status="new",
                legs=[
                    _FakeOrder(
                        id=str(uuid4()),
                        symbol="AAPL",
                        side="sell",
                        order_type="stop",
                        order_class="oco",
                        qty=6.0,
                        stop_price=190.0,
                        status="held",
                    ),
                ],
            )
        ],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 2.0, "explicit_qty": 2.0}}
    )
    asyncio.run(adapter.submit_order(signal, qty=2.0))

    # The OCO parent and its stop leg were cancelled; the remainder is
    # re-protected with BOTH recorded levels.
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 4.0
    assert float(oco[0].take_profit.limit_price) == 210.0
    assert float(oco[0].stop_loss.stop_price) == 190.0
    assert client.positions[0].qty == 4.0


def test_partial_exit_refuses_ambiguous_protection_levels(monkeypatch) -> None:
    """Two different stop prices: which tranche the exit hits is unknowable."""
    orders = _filled_bracket()
    second_stop = _FakeOrder(
        id="sl-2",
        symbol="AAPL",
        side="sell",
        order_type="stop",
        qty=5.0,
        stop_price=185.0,
        status="new",
    )
    orders.append(second_stop)
    client = _FakeTradingClient(
        orders=orders,
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 4.0, "explicit_qty": 4.0}}
    )
    submission = adapter.submit_order(signal, qty=4.0)
    with pytest.raises(ValueError, match="ambiguous") as raised:
        asyncio.run(submission)

    # Refused before any broker write: nothing cancelled, nothing submitted,
    # and the failure is marked so the caller may release its submission lease.
    assert client.cancelled == []
    assert client.submitted == []
    assert is_order_not_submitted(raised.value) is True


def test_failed_exit_submit_restores_protection(monkeypatch) -> None:
    """Cancel succeeded but the exit order failed: put the protection back."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    real_submit = client.submit_order

    def _fail_exit(order_data):
        if _type_text(order_data) == "market":
            raise RuntimeError("broker rejected the exit")
        return real_submit(order_data)

    client.submit_order = _fail_exit  # type: ignore[method-assign]

    submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
    with pytest.raises(RuntimeError, match="broker rejected the exit"):
        asyncio.run(submission)

    # The protection the strategy had is back on the still-open position
    # (SL+TP go back as one OCO pair, so the stop lives on its leg).
    flat_orders = list(client.orders)
    for order in client.orders:
        flat_orders.extend(order.legs)
    stops = [
        order
        for order in flat_orders
        if order.order_type == "stop" and _status_text(order) not in _TERMINAL_ORDER_STATUSES
    ]
    assert len(stops) == 1
    assert stops[0].stop_price == 190.0
    assert stops[0].qty == 10.0


def test_failed_reprotection_is_critical_and_marker_survives(
    monkeypatch, caplog
) -> None:
    """Re-place fails after the exit filled: CRITICAL alert, marker kept."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )
    real_submit = client.submit_order

    def _fail_oco(order_data):
        if _class_text(order_data) == "oco":
            raise RuntimeError("oco rejected")
        return real_submit(order_data)

    client.submit_order = _fail_oco  # type: ignore[method-assign]

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 4.0, "explicit_qty": 4.0}}
    )
    with caplog.at_level("CRITICAL"):
        asyncio.run(adapter.submit_order(signal, qty=4.0))

    # The exit itself went through; the remainder is unprotected and alerted.
    assert client.positions[0].qty == 6.0
    assert any("unprotected" in record.message.lower() or "re-protect" in record.message.lower()
               for record in caplog.records if record.levelname == "CRITICAL")
    assert cleared == []


def test_exit_without_protection_is_unchanged(monkeypatch) -> None:
    """A naked position exits exactly as before: no cancels, plain market order."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    asyncio.run(adapter.submit_order(_exit_signal_full(), qty=10.0))

    assert client.cancelled == []
    assert client.positions == []
    assert not [order for order in client.submitted if _class_text(order) == "oco"]


def test_recovery_replaces_missing_protection_for_marked_exit(
    monkeypatch,
) -> None:
    """After a crash mid-exit, connect() re-places what the marker recorded."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-1",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                    "position_qty": 10.0,
                    "exit_qty": 4.0,
                    "reprotect_qty": 6.0,
                },
            }
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 6.0
    assert float(oco[0].stop_loss.stop_price) == 190.0
    assert float(oco[0].take_profit.limit_price) == 210.0
    assert cleared == ["sig-1"]


def test_recovery_leaves_existing_protection_alone(monkeypatch) -> None:
    """A stop already working (e.g. trailing moved it) is never moved back."""
    orders = [
        _FakeOrder(
            id="sl-new",
            symbol="AAPL",
            side="sell",
            order_type="stop",
            qty=6.0,
            stop_price=195.0,
            status="new",
        )
    ]
    client = _FakeTradingClient(
        orders=orders, positions=[_FakePosition("AAPL", 6.0)]
    )
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-1",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                    "position_qty": 10.0,
                    "exit_qty": 4.0,
                    "reprotect_qty": 6.0,
                },
            }
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    # Stop exists -> only the missing TP piece is reported, nothing resubmitted
    # at the stale marker price, and the marker stays for the operator.
    assert client.submitted == []
    assert cleared == []


def test_list_protective_stops_sees_an_oco_stop_leg() -> None:
    """Re-protected positions stay trailable: the OCO stop leg is a stop."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="oco-1",
                symbol="AAPL",
                side="sell",
                order_type="limit",
                order_class="oco",
                qty=6.0,
                limit_price=210.0,
                status="new",
                legs=[
                    _FakeOrder(
                        id="oco-1-sl",
                        symbol="AAPL",
                        side="sell",
                        order_type="stop",
                        order_class="oco",
                        qty=6.0,
                        stop_price=190.0,
                        status="held",
                    )
                ],
            )
        ],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)

    stops = asyncio.run(adapter.list_protective_stops())

    assert len(stops) == 1
    assert stops[0].order_id == "oco-1-sl"
    assert stops[0].stop_price == 190.0
    assert stops[0].side == "sell"


def test_partial_exit_submits_beyond_a_full_order_history_page(
    monkeypatch,
) -> None:
    """500 newer orders on the symbol must not blind the exit (#350 blocker).

    ``status=all`` is paged backwards with ``until``: the filled bracket
    parent owning the held stop leg sits on the second page and is still
    found, where the old single-page read raised and refused every exit on a
    long-lived symbol.
    """
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    history = [
        _FakeOrder(
            id=f"hist-{index}",
            symbol="AAPL",
            side="buy",
            order_type="limit",
            status="canceled",
            qty=1.0,
            submitted_at=base + timedelta(seconds=600 - index),
        )
        for index in range(500)
    ]
    bracket = _filled_bracket()
    for order in bracket:
        order.submitted_at = base
        for leg in order.legs:
            leg.submitted_at = base
    client = _FakeTradingClient(
        orders=history + bracket,
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    market_orders = [
        order for order in client.submitted if _type_text(order) == "market"
    ]
    assert len(market_orders) == 1
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 6.0


def _reprotect_row(marker: dict, **overrides) -> dict:
    row = {
        "signal_id": "sig-1",
        "symbol": "AAPL",
        "deployment_id": "dep-1",
        "timestamp": datetime.now(timezone.utc),
        "broker_order_id": "",
        "marker": marker,
    }
    row.update(overrides)
    return row


def _working_oco(qty: float = 6.0) -> _FakeOrder:
    return _FakeOrder(
        id=str(uuid4()),
        symbol="AAPL",
        side="sell",
        order_type="limit",
        order_class="oco",
        qty=qty,
        limit_price=210.0,
        status="new",
        legs=[
            _FakeOrder(
                id=str(uuid4()),
                symbol="AAPL",
                side="sell",
                order_type="stop",
                order_class="oco",
                qty=qty,
                stop_price=190.0,
                status="held",
            )
        ],
    )


def _patch_pending_reprotections(monkeypatch, rows: list[dict]) -> None:
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: rows,
    )


def _patch_marker_clears(monkeypatch) -> list[str]:
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )
    return cleared


def _patch_own_account(monkeypatch, adapter: AlpacaLiveAdapter) -> None:
    """Resolve every signal to the adapter's own account (#524 ownership check)."""
    monkeypatch.setattr(
        alpaca_module, "get_live_signal_account_id", lambda _sid: adapter.account_id
    )


def test_recovery_tops_up_shares_an_underfilled_exit_left_naked(
    monkeypatch,
) -> None:
    """Exit expired after re-place: 6 of 10 shares protected, 4 naked.

    The persisted marker used to be cleared the moment re-protection was
    placed, so an exit that later expired or filled short left the uncovered
    shares unprotected with no record. The marker now survives until replay
    proves the exit order terminal; the uncovered quantity is topped up at
    the recorded levels (#350 review).
    """
    client = _FakeTradingClient(
        orders=[
            _working_oco(qty=6.0),
            _FakeOrder(
                id="exit-1",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="expired",
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch,
        [
            _reprotect_row(
                {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                    "entry_signal_id": "entry-1",
                },
                broker_order_id="exit-1",
            )
        ],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    top_ups = [
        order
        for order in client.submitted
        if _class_text(order) == "oco" and float(order.qty) == 4.0
    ]
    assert len(top_ups) == 1
    assert float(top_ups[0].stop_loss.stop_price) == 190.0
    assert float(top_ups[0].take_profit.limit_price) == 210.0
    assert cleared == ["sig-1"]


def test_recovery_keeps_marker_while_the_exit_order_still_works(
    monkeypatch,
) -> None:
    """A resting exit is not terminal: nothing is topped up, marker stays."""
    client = _FakeTradingClient(
        orders=[
            _working_oco(qty=6.0),
            _FakeOrder(
                id="exit-1",
                symbol="AAPL",
                side="sell",
                order_type="limit",
                qty=4.0,
                status="new",
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch,
        [
            _reprotect_row(
                {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                },
                broker_order_id="exit-1",
            )
        ],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert client.submitted == []
    assert cleared == []


def test_recovery_alerts_but_keeps_marker_when_exit_outcome_unknown(
    monkeypatch, caplog
) -> None:
    """No persisted order id: cannot prove the exit finished - alert, keep."""
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch,
        [
            _reprotect_row(
                {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                }
            )
        ],
    )
    cleared = _patch_marker_clears(monkeypatch)

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._recover_exit_reprotections())

    assert client.submitted == []
    assert cleared == []
    assert any("unprotected" in record.message for record in caplog.records)


# ─── #350 review: whole-share exits, pinned guards, attribution ─────────────


def _partial_signal(qty: float) -> LiveSignal:
    base = _exit_signal_full()
    return base.model_copy(
        update={
            "metadata": {
                **base.metadata,
                "qty": qty,
                "explicit_qty": qty,
            }
        }
    )


def test_partial_exit_floors_qty_so_the_remainder_stays_whole(monkeypatch) -> None:
    """3 shares, exit 1.5: the OCO/GTC re-place rejects fractions, so the exit
    floors to 1 and the remainder 2 is re-protected as whole shares."""
    client = _FakeTradingClient(
        orders=_filled_bracket(qty=3.0),
        positions=[_FakePosition("AAPL", 3.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    asyncio.run(adapter.submit_order(_partial_signal(1.5), qty=1.5))

    market_orders = [
        order for order in client.submitted if _type_text(order) == "market"
    ]
    assert len(market_orders) == 1
    assert float(market_orders[0].qty) == 1.0
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 2.0
    # The persisted signal records the floored qty that was actually sent.
    assert captured[0].metadata["explicit_qty"] == 1.0
    marker = captured[0].metadata["exit_reprotection"]
    assert marker["exit_qty"] == 1.0
    assert marker["reprotect_qty"] == 2.0


def test_partial_exit_refuses_when_flooring_leaves_less_than_one_share(
    monkeypatch,
) -> None:
    """A sub-share requested exit cannot floor to a whole share: refuse before
    any broker write rather than leave an unprotectable remainder."""
    client = _FakeTradingClient(
        orders=_filled_bracket(qty=3.0),
        positions=[_FakePosition("AAPL", 3.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    submission = adapter.submit_order(_partial_signal(0.5), qty=0.5)
    with pytest.raises(ValueError, match="floors"):
        asyncio.run(submission)

    assert client.cancelled == []
    assert client.submitted == []


def test_partial_exit_refuses_a_fractional_broker_position(monkeypatch) -> None:
    """No whole-share exit leaves a whole remainder of a fractional position:
    refuse before any broker write."""
    client = _FakeTradingClient(
        orders=_filled_bracket(qty=3.5),
        positions=[_FakePosition("AAPL", 3.5)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    submission = adapter.submit_order(_partial_signal(1.0), qty=1.0)
    with pytest.raises(ValueError, match="fractional"):
        asyncio.run(submission)

    assert client.cancelled == []
    assert client.submitted == []


def test_position_change_during_release_refuses_and_restores(monkeypatch) -> None:
    """The position moved between planning and release: refuse the exit and
    put the recorded protection back on the position that remains."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    calls = {"n": 0}

    async def _qty(symbol: str) -> float | None:
        calls["n"] += 1
        # First read plans against 10; every later read sees 9.
        return 10.0 if calls["n"] == 1 else 9.0

    monkeypatch.setattr(adapter, "_symbol_position_qty", _qty)

    submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
    with pytest.raises(RuntimeError, match="position changed"):
        asyncio.run(submission)

    # The exit never went out; the restore re-protected the 9 that remain.
    assert not [
        order for order in client.submitted if _type_text(order) == "market"
    ]
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 9.0


def test_still_working_protection_after_cancel_refuses_the_exit(
    monkeypatch, caplog
) -> None:
    """A cancel Alpaca accepted but has not settled still reserves the shares.

    The bounded re-read refuses the exit - and must NOT restore protection:
    the still-working orders already reserve the quantity, so a re-place
    would double-reserve it. The marker stays pending and a CRITICAL alert
    asks for operator action (#350 review).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.001)
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
        cancel_settles=False,
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    with caplog.at_level("CRITICAL"):
        submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
        with pytest.raises(RuntimeError, match="still"):
            asyncio.run(submission)

    # The exit never went out and NOTHING was re-placed: the pending-cancel
    # orders still reserve the shares.
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "still working after the bounded" in record.message
        for record in caplog.records
    )


def test_exit_order_rejected_on_submission_restores_protection(monkeypatch) -> None:
    """The broker answering 'rejected' at submit means the exit never happened:
    the cancelled protection must be re-placed."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    real_submit = client.submit_order

    def _reject_exit(order_data):
        if _type_text(order_data) == "market":
            return SimpleNamespace(
                id=str(uuid4()), symbol="AAPL", status="rejected"
            )
        return real_submit(order_data)

    client.submit_order = _reject_exit  # type: ignore[method-assign]

    submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
    with pytest.raises(RuntimeError, match="rejected on submission"):
        asyncio.run(submission)

    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 10.0


def test_changed_protection_between_plan_and_release_refuses_before_cancel(
    monkeypatch,
) -> None:
    """Trailing replaced the stop after the plan was computed: the in-lock
    re-read sees a different book and refuses BEFORE the first cancel, so no
    restore is needed and nothing is written."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    real_candidates = adapter._exit_protection_candidates
    calls = {"n": 0}

    async def _candidates(client_, symbol, side):
        calls["n"] += 1
        result = await real_candidates(client_, symbol, side)
        if calls["n"] == 2:
            # The second read (inside _order_book_lock) sees the protection
            # gone - e.g. trailing replaced it a moment ago.
            return []
        return result

    monkeypatch.setattr(adapter, "_exit_protection_candidates", _candidates)

    submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
    with pytest.raises(RuntimeError, match="changed"):
        asyncio.run(submission)

    assert client.cancelled == []
    assert client.submitted == []


def test_filled_bracket_legs_carry_the_parent_class_and_are_found() -> None:
    """Paper 2026-11-24: a filled bracket's legs carry ``order_class='bracket'``
    like their parent, the take-profit leg is ALSO top-level in the open
    listing, and the stop leg stays ``held`` under the filled parent. The class
    alone cannot tell them from the entry parent - structure must (#350 fix).
    """
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    candidates = asyncio.run(adapter._exit_protection_candidates(client, "AAPL", "sell"))

    assert {candidate["order_id"] for candidate in candidates} == {"tp-1", "sl-1"}


def test_working_entry_bracket_is_not_exit_protection() -> None:
    """A still-working bracket ENTRY parent with legs protects nothing yet.

    Same ``bracket`` class on parent and legs, but the parent is not ``filled``
    and not ``oco``, so neither it nor its legs may be cancelled for an exit -
    they belong to a pending entry, not to open-position protection.
    """
    take_profit = _FakeOrder(
        id="tp-wip",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        order_class="bracket",
        qty=10.0,
        limit_price=210.0,
        status="new",
    )
    stop_leg = _FakeOrder(
        id="sl-wip",
        symbol="AAPL",
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=10.0,
        stop_price=190.0,
        status="held",
    )
    entry_parent = _FakeOrder(
        id="entry-wip",
        symbol="AAPL",
        side="buy",
        order_type="market",
        order_class="bracket",
        qty=10.0,
        status="new",
        legs=[take_profit, stop_leg],
    )
    client = _FakeTradingClient(orders=[entry_parent])
    adapter = _adapter(client)

    candidates = asyncio.run(adapter._exit_protection_candidates(client, "AAPL", "sell"))

    assert candidates == []


class _DelayedCancelClient(_FakeTradingClient):
    """Alpaca's asynchronous cancel: an accepted cancel sits ``pending_cancel``
    (still working) for a few working-book reads before it settles to
    ``canceled`` (#350 paper fix)."""

    def __init__(self, *args: Any, settle_after_reads: int = 2, **kwargs: Any) -> None:
        super().__init__(*args, cancel_settles=False, **kwargs)
        self._settle_after_reads = settle_after_reads
        self._post_cancel_reads = 0
        self._cancel_seen = False

    def cancel_order_by_id(self, order_id: str) -> None:
        self._cancel_seen = True
        super().cancel_order_by_id(order_id)

    def get_orders(self, filter=None):  # noqa: A002 - mirrors alpaca-py
        if self._cancel_seen:
            self._post_cancel_reads += 1
            if self._post_cancel_reads > self._settle_after_reads:
                resting = [
                    *self.orders,
                    *[leg for parent in self.orders for leg in getattr(parent, "legs", [])],
                ]
                for resting_order in resting:
                    if _status_text(resting_order) == "pending_cancel":
                        resting_order.status = "canceled"
        return super().get_orders(filter)


def test_partial_exit_succeeds_when_the_cancel_lands_a_few_reads_late(
    monkeypatch,
) -> None:
    """Paper 2026-11-24: one immediate re-read still listed the cancelled
    take-profit as working (``pending_cancel``) and the exit was refused. The
    bounded re-read wait lets a cancel that lands within it through."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.001)
    client = _DelayedCancelClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
        settle_after_reads=3,
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 4.0, "explicit_qty": 4.0}}
    )
    broker_order_id = asyncio.run(adapter.submit_order(signal, qty=4.0))

    assert broker_order_id
    assert client.positions[0].qty == 6.0
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 6.0


def test_partial_exit_still_refuses_and_does_not_restore_when_the_cancel_never_lands(
    monkeypatch, caplog
) -> None:
    """The wait is bounded: a cancel that never settles still refuses the exit.

    And it must NOT restore: the orders stuck in ``pending_cancel`` still
    reserve the shares, so a re-place would double-reserve them. The marker
    stays pending for the connect replay and a CRITICAL alert asks for
    operator action (#350 review).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.001)
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
        cancel_settles=False,
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    signal = _exit_signal_full().model_copy(
        update={"metadata": {**_exit_signal_full().metadata, "qty": 4.0, "explicit_qty": 4.0}}
    )
    with caplog.at_level("CRITICAL"):
        submission = adapter.submit_order(signal, qty=4.0)
        with pytest.raises(RuntimeError, match="still working after cancel"):
            asyncio.run(submission)

    # The exit order never went out and no protection was re-placed: the
    # still-working orders already reserve the whole position.
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "still working after the bounded" in record.message
        for record in caplog.records
    )


def test_unknown_exit_submit_outcome_is_logged_and_protection_restored(
    monkeypatch, caplog
) -> None:
    """A timeout is not a refusal: the log must say the outcome is unknown,
    and protection is still restored for whatever position remains."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    def _timeout(order_data):
        if _type_text(order_data) == "market":
            raise TimeoutError("read timed out")
        return _FakeTradingClient.submit_order(client, order_data)

    client.submit_order = _timeout  # type: ignore[method-assign]

    with caplog.at_level("WARNING"):
        submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
        with pytest.raises(TimeoutError):
            asyncio.run(submission)

    assert any("outcome is unknown" in record.message for record in caplog.records)
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].qty) == 10.0


def test_definite_broker_rejection_does_not_claim_unknown_outcome(
    monkeypatch, caplog
) -> None:
    """An alpaca-py APIError is the broker answering 'no': no unknown-outcome
    warning, but the protection is still restored."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    def _reject(order_data):
        if _type_text(order_data) == "market":
            raise APIError("insufficient qty available for order to be filled")
        return _FakeTradingClient.submit_order(client, order_data)

    client.submit_order = _reject  # type: ignore[method-assign]

    with caplog.at_level("WARNING"):
        submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
        with pytest.raises(APIError):
            asyncio.run(submission)

    assert not any(
        "outcome is unknown" in record.message for record in caplog.records
    )
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1


def test_lone_stop_limit_leg_is_replaced_as_a_stop_limit(monkeypatch) -> None:
    """A stop-limit protection goes back as a stop-limit, not a plain stop:
    re-placing it as a stop would widen the trigger into a market order."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="sl-1",
                symbol="AAPL",
                side="sell",
                order_type="stop_limit",
                qty=10.0,
                stop_price=190.0,
                limit_price=189.5,
                status="new",
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    stops = [
        order
        for order in client.submitted
        if _type_text(order) == "stop_limit"
    ]
    assert len(stops) == 1
    assert float(stops[0].stop_price) == 190.0
    assert float(stops[0].limit_price) == 189.5
    assert float(stops[0].qty) == 6.0


def test_reprotect_order_names_the_parent_entry_signal(monkeypatch) -> None:
    """The re-placed OCO's client_order_id embeds the entry signal id so a
    later broker-side close of the remainder can be booked against the
    parent's ledger (#277 attribution contract)."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    monkeypatch.setattr(
        alpaca_module,
        "find_latest_filled_live_entry_signals",
        lambda deployment_ids, symbols: {
            "AAPL": {"signal_id": "entry-sig-1", "deployment_id": "dep-1"}
        },
    )

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    client_order_id = str(getattr(oco[0], "client_order_id", ""))
    entry_part, _, exit_part = client_order_id.partition("-reprotect-")
    assert entry_part == "entry-sig-1"
    assert exit_part  # the exit signal id keeps the key unique per exit
    marker = captured[0].metadata["exit_reprotection"]
    assert marker["entry_signal_id"] == "entry-sig-1"


def test_recovery_replays_only_the_newest_marker_per_symbol(monkeypatch) -> None:
    """Two pending markers on one symbol: the newest (first row) is replayed;
    the older one is left pending rather than placing stale protection."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-new",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "sell",
                    "stop_price": 195.0,
                    "take_profit_price": 215.0,
                },
            },
            {
                "signal_id": "sig-old",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "sell",
                    "stop_price": 180.0,
                    "take_profit_price": 220.0,
                },
            },
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 1
    assert float(oco[0].stop_loss.stop_price) == 195.0
    assert cleared == ["sig-new"]


def test_recovery_sees_a_held_stop_leg_nested_under_a_filled_parent(
    monkeypatch,
) -> None:
    """The held stop leg is only reachable nested under its filled parent
    (status=all listing); without nested reads the marker looks half-missing
    and is never cleared."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-1",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                },
            }
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    # Both legs are seen (stop via the filled parent's held leg, tp working):
    # the marker is satisfied and cleared, nothing is re-placed.
    assert client.submitted == []
    assert cleared == ["sig-1"]


def test_recovery_clears_a_marker_whose_side_no_longer_matches(monkeypatch) -> None:
    """A marker for the opposite side is stale: alert, then clear it so it
    cannot pile up ahead of recoverable markers."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-1",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "buy",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                },
            }
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    assert client.submitted == []
    assert cleared == ["sig-1"]


def test_recovery_clears_a_marker_with_no_recorded_levels(monkeypatch) -> None:
    """A marker that never recorded levels and finds no protection can never
    place anything: alert, then clear it."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-1",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {"side": "sell"},
            }
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    assert client.submitted == []
    assert cleared == ["sig-1"]


# ─── #350 bundle-32 review: real OCO shape, ambiguous-level restore ────────


def test_a_working_market_exit_is_never_cancelled_as_protection() -> None:
    """A working market order on the reducing side is an exit in flight, not
    bracket protection: it must not be collected as a cancel candidate."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="mkt-1",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="new",
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    candidates = asyncio.run(adapter._exit_protection_candidates(client, "AAPL", "sell"))

    assert candidates == []


def test_recovery_replaces_a_lone_recorded_stop(monkeypatch) -> None:
    """A marker carrying only a stop level and no working stop gets that stop
    re-placed as a lone order on recovery."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda account_id, *, limit=50: [
            {
                "signal_id": "sig-1",
                "symbol": "AAPL",
                "deployment_id": "dep-1",
                "timestamp": datetime.now(timezone.utc),
                "marker": {
                    "side": "sell",
                    "stop_price": 190.0,
                    "stop_limit_price": None,
                    "take_profit_price": None,
                    "position_qty": 10.0,
                    "exit_qty": 4.0,
                    "reprotect_qty": 6.0,
                },
            }
        ],
    )
    cleared: list[str] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_live_signal_metadata_key",
        lambda signal_id, key: cleared.append(signal_id) or True,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    assert not [order for order in client.submitted if _class_text(order) == "oco"]
    stops = [
        order
        for order in client.submitted
        if "stop" in _type_text(order) or getattr(order, "stop_price", None) is not None
    ]
    assert len(stops) == 1
    assert float(stops[0].stop_price) == 190.0
    assert float(stops[0].qty) == 6.0
    assert cleared == ["sig-1"]


def _filled_bracket_tranche(
    symbol: str, qty: float, *, stop_id: str, tp_id: str, parent_id: str,
    stop_price: float, tp_price: float,
) -> list[_FakeOrder]:
    """One filled bracket tranche with distinct order ids (pyramided entries)."""
    stop_leg = _FakeOrder(
        id=stop_id,
        symbol=symbol,
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=qty,
        stop_price=stop_price,
        status="held",
    )
    take_profit = _FakeOrder(
        id=tp_id,
        symbol=symbol,
        side="sell",
        order_type="limit",
        order_class="bracket",
        qty=qty,
        limit_price=tp_price,
        status="new",
    )
    parent = _FakeOrder(
        id=parent_id,
        symbol=symbol,
        side="buy",
        order_type="market",
        order_class="bracket",
        qty=qty,
        status="filled",
        legs=[take_profit, stop_leg],
    )
    return [parent, take_profit]


def test_a_full_exit_over_ambiguous_levels_restores_each_recorded_candidate(
    monkeypatch,
) -> None:
    """Pyramided protection (two stops, two take-profits) on a FULL exit whose
    submit is then refused: the marker's per-candidate record lets the restore
    re-place each tranche as its own OCO - nothing is left unprotected."""
    orders = _filled_bracket_tranche(
        "AAPL", 5.0, stop_id="sl-a", tp_id="tp-a", parent_id="parent-a",
        stop_price=190.0, tp_price=210.0,
    ) + _filled_bracket_tranche(
        "AAPL", 5.0, stop_id="sl-b", tp_id="tp-b", parent_id="parent-b",
        stop_price=185.0, tp_price=215.0,
    )
    client = _FakeTradingClient(
        orders=orders,
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    real_submit = client.submit_order

    def _fail_exit(order_data):
        if _type_text(order_data) == "market":
            raise RuntimeError("broker rejected the exit")
        return real_submit(order_data)

    client.submit_order = _fail_exit  # type: ignore[method-assign]

    submission = adapter.submit_order(_exit_signal_full(), qty=10.0)
    with pytest.raises(RuntimeError, match="broker rejected the exit"):
        asyncio.run(submission)

    # The marker recorded every candidate, not just the ambiguous Nones.
    marker = captured[0].metadata["exit_reprotection"]
    assert marker["stop_price"] is None
    assert marker["take_profit_price"] is None
    assert len(marker["protection"]) == 4

    # The restore re-placed both tranches as OCO pairs at their own levels.
    oco = [order for order in client.submitted if _class_text(order) == "oco"]
    assert len(oco) == 2
    assert sorted(float(order.qty) for order in oco) == [5.0, 5.0]
    assert sorted(float(order.stop_loss.stop_price) for order in oco) == [185.0, 190.0]
    assert sorted(float(order.take_profit.limit_price) for order in oco) == [210.0, 215.0]


# ─── #350 review round 3: marker lifecycle, stream watchdog, scan bounds ────


def test_stream_expired_exit_alerts_without_placing_orders(monkeypatch, caplog) -> None:
    """A DAY exit that expires while the daemon runs must alert, not replay.

    Maintainer decision (2026-11-22): the stream watchdog alerts only - the
    marker replay moved to the connect-time recovery task because it raced
    the exit path's own cancel/submit/re-place under ``_order_book_lock``.
    An exit order going working -> ``expired`` with ``filled_qty < qty``
    raises the ERROR alert once per (signal, order); no orders are placed
    and the marker stays pending for the next connect (#350 review).
    """
    exit_order = _FakeOrder(
        id="exit-1",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        qty=4.0,
        status="expired",
        filled_qty=1.0,
    )
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0), exit_order],
        # The expired exit's 1.0 fill already left the position: 10 - 1 = 9.
        positions=[_FakePosition("AAPL", 9.0)],
    )
    adapter = _adapter(client)
    signal_id = str(uuid4())
    marker = {
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "entry_signal_id": "entry-1",
        "exit_qty": 4.0,
    }
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda sid: {
            "risk_sizing_mode": "exit_only",
            "signal_intent": "exit",
            "exit_reprotection": marker,
        }
        if str(sid) == signal_id
        else {},
    )
    _patch_own_account(monkeypatch, adapter)
    cleared = _patch_marker_clears(monkeypatch)
    update = SimpleNamespace(
        event="expired",
        order=SimpleNamespace(
            id="exit-1",
            client_order_id=signal_id,
            status="expired",
            symbol="AAPL",
            filled_qty=1.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=1.0,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))

    # The stream placed NOTHING: no top-up, no cancel, marker untouched.
    assert client.submitted == []
    assert client.cancelled == []
    assert cleared == []
    alerts = [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "re-protection marker is pending" in record.message
    ]
    assert len(alerts) == 1

    # A redelivered terminal update for the same order does not re-alert.
    caplog.clear()
    asyncio.run(adapter._on_trade_update(update))
    assert not [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "re-protection marker is pending" in record.message
    ]
    assert client.submitted == []


def test_stream_filled_exit_with_full_coverage_is_quiet_for_the_stream(
    monkeypatch, caplog
) -> None:
    """A fully filled exit raises no alert; the marker is left for connect.

    The stream cannot prove coverage (it does not re-read the book), so even
    a fully filled exit keeps its marker: the connect-time recovery replays
    it, verifies coverage and spends it. The stream's only job here is to
    stay silent when the fill provably covered the recorded exit quantity.
    """
    exit_order = _FakeOrder(
        id="exit-2",
        symbol="AAPL",
        side="sell",
        order_type="market",
        qty=4.0,
        status="filled",
        filled_qty=4.0,
    )
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0), exit_order],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    signal_id = str(uuid4())
    marker = {
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "entry_signal_id": "entry-1",
        "exit_qty": 4.0,
    }
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda sid: {
            "risk_sizing_mode": "exit_only",
            "signal_intent": "exit",
            "exit_reprotection": marker,
        }
        if str(sid) == signal_id
        else {},
    )
    _patch_own_account(monkeypatch, adapter)
    cleared = _patch_marker_clears(monkeypatch)
    update = SimpleNamespace(
        event="new",
        order=SimpleNamespace(
            id="exit-2",
            client_order_id=signal_id,
            status="filled",
            symbol="AAPL",
            filled_qty=4.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=4.0,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))

    assert client.submitted == []
    assert cleared == []
    assert not [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "re-protection marker is pending" in record.message
    ]


def test_stream_filled_exit_short_of_recorded_qty_still_alerts(
    monkeypatch, caplog
) -> None:
    """``filled`` with ``filled_qty < exit_qty`` is an under-fill: alert."""
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    signal_id = str(uuid4())
    marker = {
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "entry_signal_id": "entry-1",
        "exit_qty": 4.0,
    }
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda sid: {
            "risk_sizing_mode": "exit_only",
            "exit_reprotection": marker,
        }
        if str(sid) == signal_id
        else {},
    )
    _patch_own_account(monkeypatch, adapter)
    _patch_marker_clears(monkeypatch)
    update = SimpleNamespace(
        event="new",
        order=SimpleNamespace(
            id="exit-3",
            client_order_id=signal_id,
            status="filled",
            symbol="AAPL",
            filled_qty=2.5,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=2.5,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))

    assert client.submitted == []
    assert any(
        record.levelname == "ERROR" and "re-protection marker is pending" in record.message
        for record in caplog.records
    )


def test_stream_terminal_update_on_a_non_exit_only_signal_does_not_alert(
    monkeypatch, caplog
) -> None:
    """A marker on a signal that is not ``exit_only`` is inert: no alert.

    The watchdog's ``risk_sizing_mode == exit_only`` gate is what keeps a
    forged or stale marker on an entry-sized signal from paging the operator
    (#350 W6 alert-path equivalent).
    """
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    signal_id = str(uuid4())
    marker = {
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "entry_signal_id": "entry-1",
        "exit_qty": 4.0,
    }
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda sid: {
            "risk_sizing_mode": "full",
            "exit_reprotection": marker,
        }
        if str(sid) == signal_id
        else {},
    )
    _patch_own_account(monkeypatch, adapter)
    _patch_marker_clears(monkeypatch)
    update = SimpleNamespace(
        event="new",
        order=SimpleNamespace(
            id="exit-4",
            client_order_id=signal_id,
            status="expired",
            symbol="AAPL",
            filled_qty=0.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=0.0,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))

    assert client.submitted == []
    assert not [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "re-protection marker is pending" in record.message
    ]


def test_stream_watchdog_ignores_another_accounts_exit_signal(
    monkeypatch, caplog
) -> None:
    """#524: a terminal update naming ANOTHER account's exit-only signal must
    neither read its re-protection marker nor alert this account's operator -
    the same cross-account attribution gap #429 closed for fills."""
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    adapter.account_id = "acc-1"
    signal_id = str(uuid4())
    metadata_calls: list[str] = []

    def _metadata(sid: object) -> dict:
        metadata_calls.append(str(sid))
        return {
            "risk_sizing_mode": "exit_only",
            "exit_reprotection": {
                "side": "sell",
                "stop_price": 190.0,
                "take_profit_price": 210.0,
                "entry_signal_id": "entry-1",
                "exit_qty": 4.0,
            },
        }

    monkeypatch.setattr(alpaca_module, "get_live_signal_metadata", _metadata)
    # `get_live_signal_account_id` is imported by the fix under test; raising=False
    # keeps this a clean assertion failure on the unfixed code.
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_account_id",
        lambda _sid: "acc-OTHER",
        raising=False,
    )
    cleared = _patch_marker_clears(monkeypatch)
    update = SimpleNamespace(
        event="new",
        order=SimpleNamespace(
            id="exit-foreign",
            client_order_id=signal_id,
            status="expired",
            symbol="AAPL",
            filled_qty=0.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=0.0,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))

    # The foreign signal's metadata is never read, nothing is replayed or
    # submitted, and no re-protection alert fires for a signal this account
    # does not own.
    assert metadata_calls == []
    assert client.submitted == []
    assert cleared == []
    assert not [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "re-protection marker is pending" in record.message
    ]


@pytest.mark.parametrize(
    "account_lookup",
    ["raises", "returns_none", "none_account_none_signal"],
)
def test_stream_watchdog_fails_closed_on_account_lookup_failure(
    monkeypatch, caplog, account_lookup
) -> None:
    """#524 fail-closed branches of the account-ownership check.

    A lookup that raises, one that returns ``None``, and a ``None`` signal
    account on an adapter with no ``account_id`` (where ``str(None) ==
    str(None)`` would otherwise count as owned) must all resolve to "not
    owned": no metadata read, no alert, and no exception escaping
    ``_on_trade_update``.
    """
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    adapter.account_id = None if account_lookup == "none_account_none_signal" else "acc-1"
    signal_id = str(uuid4())
    metadata_calls: list[str] = []

    def _metadata(sid: object) -> dict:
        metadata_calls.append(str(sid))
        return {
            "risk_sizing_mode": "exit_only",
            "signal_intent": "exit",
            "exit_reprotection": {
                "side": "sell",
                "stop_price": 190.0,
                "take_profit_price": 210.0,
                "entry_signal_id": "entry-1",
                "exit_qty": 4.0,
            },
        }

    monkeypatch.setattr(alpaca_module, "get_live_signal_metadata", _metadata)
    if account_lookup == "raises":
        def _lookup_raises(_sid: object) -> str:
            raise RuntimeError("account lookup failed")

        monkeypatch.setattr(
            alpaca_module, "get_live_signal_account_id", _lookup_raises, raising=False
        )
    else:
        monkeypatch.setattr(
            alpaca_module, "get_live_signal_account_id", lambda _sid: None, raising=False
        )
    cleared = _patch_marker_clears(monkeypatch)
    update = SimpleNamespace(
        event="expired",
        order=SimpleNamespace(
            id="exit-1",
            client_order_id=signal_id,
            status="expired",
            symbol="AAPL",
            filled_qty=0.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=0.0,
    )

    with caplog.at_level("ERROR"):
        # Must return normally: the lookup failure fails closed, it does not
        # propagate into the stream handler.
        asyncio.run(adapter._on_trade_update(update))

    assert metadata_calls == []
    assert client.submitted == []
    assert cleared == []
    assert not [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "re-protection marker is pending" in record.message
    ]


def test_list_orders_status_all_pages_until_plus_one_microsecond() -> None:
    """``until`` steps one microsecond past the page's oldest ``submitted_at``.

    ``until`` is inclusive, so the +1µs can only *widen* the next page by the
    boundary timestamp; the id dedupe absorbs the repeat and no order can
    fall into a gap between pages (#350 nit).
    """
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    orders = [
        _FakeOrder(
            id=f"ord-{index}",
            symbol="AAPL",
            side="buy",
            order_type="limit",
            status="canceled",
            qty=1.0,
            submitted_at=base + timedelta(seconds=1000 - index),
        )
        for index in range(501)
    ]
    client = _FakeTradingClient(orders=orders)
    adapter = _adapter(client)
    filters: list[object] = []
    original = client.get_orders

    def _record(filter=None):  # noqa: A002 - mirrors alpaca-py
        filters.append(filter)
        return original(filter)

    client.get_orders = _record  # type: ignore[method-assign]

    collected = asyncio.run(adapter._list_orders_status_all(client))

    assert len(collected) == 501
    assert len({order.id for order in collected}) == 501
    assert len(filters) == 2
    page1_oldest = orders[499].submitted_at
    assert filters[1].until == page1_oldest + timedelta(microseconds=1)


def test_list_orders_status_all_refuses_a_page_that_cannot_advance() -> None:
    """A full page with no ``submitted_at`` can never move ``until`` forward.

    Without the stall check the same page would repeat until the page cap
    and only then fail with a vaguer error; the check refuses on the first
    stalled page instead (#350 review, bot mutation #7).
    """
    orders = [
        _FakeOrder(
            id=f"ord-{index}",
            symbol="AAPL",
            side="buy",
            order_type="limit",
            status="canceled",
            qty=1.0,
        )
        for index in range(_ALPACA_HELD_LEG_LOOKUP_LIMIT)
    ]
    client = _FakeTradingClient(orders=orders)
    adapter = _adapter(client)

    with pytest.raises(RuntimeError, match="cannot advance"):
        asyncio.run(adapter._list_orders_status_all(client))

    assert len(client.order_filters) == 1


def test_held_leg_lookup_bounds_the_scan_at_the_ledger(monkeypatch) -> None:
    """The ``status=all`` held-leg scan passes the ledger ``after`` bound."""
    bound = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_signal_timestamp",
        lambda account_id, symbols: bound,
    )
    client = _FakeTradingClient(orders=_filled_bracket())
    adapter = _adapter(client)
    adapter.account_id = "acct-bound"

    asyncio.run(adapter._list_filled_parents_with_held_legs(client, {"AAPL"}))

    assert client.last_order_filter.after == bound - timedelta(minutes=5)


def _patch_per_symbol_held_leg_bounds(monkeypatch) -> tuple[datetime, datetime]:
    """AAA has an open lot at T2; BBB's ledger shows no open lot back to T1.

    The per-symbol ``status=all`` bound must keep BBB's own all-signals
    fallback window: a single account-wide open-lot bound at T2 would
    exclude BBB's held legs submitted between T1 and T2 - the ledger/broker
    drift ``ledger_reconciliation_required`` exists for (#350 review).
    """
    t_lot = datetime(2026, 2, 1, tzinfo=timezone.utc)
    t_signal = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_open_lot_entry_timestamp",
        lambda account_id, symbols: t_lot if "AAA" in symbols else None,
    )
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_signal_timestamp",
        lambda account_id, symbols: t_signal,
    )
    return t_lot, t_signal


def _flat_symbol_held_bracket(
    symbol: str = "BBB", *, submitted_at: datetime | None = None
) -> tuple[_FakeOrder, _FakeOrder]:
    """A filled bracket parent whose held stop leg only ``status=all`` shows."""
    stop_leg = _FakeOrder(
        id=f"sl-{symbol.lower()}",
        symbol=symbol,
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=5.0,
        stop_price=90.0,
        status="held",
    )
    parent = _FakeOrder(
        id=f"parent-{symbol.lower()}",
        symbol=symbol,
        side="buy",
        order_type="market",
        order_class="bracket",
        qty=5.0,
        status="filled",
        legs=[stop_leg],
        submitted_at=submitted_at,
    )
    return parent, stop_leg


def test_held_leg_lookup_keeps_the_flat_symbols_fallback_window(
    monkeypatch,
) -> None:
    """``after`` is the MIN over per-symbol bounds, fallbacks included."""
    _, t_signal = _patch_per_symbol_held_leg_bounds(monkeypatch)
    client = _FakeTradingClient(orders=[])
    adapter = _adapter(client)
    adapter.account_id = "acct-per-symbol"

    asyncio.run(
        adapter._list_filled_parents_with_held_legs(client, {"AAA", "BBB"})
    )

    # BBB's all-signals bound (T1) is older than AAA's open-lot bound (T2),
    # so the scan must reach back to T1 - not stop at AAA's T2.
    assert client.last_order_filter.after == t_signal - timedelta(minutes=5)


def test_list_protective_stops_finds_the_flat_symbols_held_leg(
    monkeypatch,
) -> None:
    """Trailing stops see BBB's held leg despite AAA's newer open lot.

    ``list_protective_stops`` is the trailing-stop path: with the old
    account-wide bound BBB's stop leg (submitted before AAA's open-lot
    entry) fell outside ``after`` and the position read as having no
    amendable stop.
    """
    _patch_per_symbol_held_leg_bounds(monkeypatch)
    # Between BBB's signal bound and AAA's open-lot bound: excluded by the
    # old shared bound, included by the per-symbol one.
    parent, _leg = _flat_symbol_held_bracket(
        submitted_at=datetime(2026, 1, 15, tzinfo=timezone.utc)
    )
    client = _FakeTradingClient(
        parents=[parent],
        positions=[
            _FakePosition("AAA", 10.0),
            _FakePosition("BBB", 5.0),
        ],
    )
    adapter = _adapter(client)
    adapter.account_id = "acct-trailing"

    stops = asyncio.run(adapter.list_protective_stops())

    assert {stop.order_id for stop in stops} == {"sl-bbb"}
    assert stops[0].symbol == "BBB"


def test_working_book_finds_the_flat_symbols_held_leg(monkeypatch) -> None:
    """The orphan sweep's verify re-read keeps BBB's resting leg visible.

    ``_list_working_book`` is what ``_cancel_orphaned_protections_locked``
    re-reads after cancelling: a still-resting orphan leg on the flat-ledger
    symbol must not fall outside the ``after`` bound, or the sweep reports
    complete over a leg that can still trigger.
    """
    _patch_per_symbol_held_leg_bounds(monkeypatch)
    parent, _leg = _flat_symbol_held_bracket(
        submitted_at=datetime(2026, 1, 15, tzinfo=timezone.utc)
    )
    client = _FakeTradingClient(parents=[parent], positions=[])
    adapter = _adapter(client)
    adapter.account_id = "acct-sweep"

    book = asyncio.run(
        adapter._list_working_book(client, symbols={"AAA", "BBB"})
    )

    assert "sl-bbb" in {getattr(order, "id", None) for order in book}


def test_working_book_finds_a_leg_whose_cancel_still_reads_new() -> None:
    """Paper kept an accepted cancel's leg listed as ``new`` (#322, #574).

    ``_list_resting_legs`` kept only ``held``/``pending_cancel`` legs, so a
    leg that read ``new`` - the status paper showed while the cancel
    settled, and one a leg can carry between the open and nested fetches of
    a single poll - was invisible to the flatten's verify re-read and the
    orphan sweep. Any non-terminal status still rests; only a terminal one
    is dropped.
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    for leg in client.parent.legs:
        leg.status = "new"
    adapter = _adapter(client)

    legs = asyncio.run(adapter._list_resting_legs(client, symbols=None))

    assert {getattr(resting.leg, "id", None) for resting in legs} == {
        "tp-leg",
        "sl-leg",
    }


@pytest.mark.parametrize("status", sorted(_NON_TERMINAL_LEG_STATUSES))
def test_a_leg_in_any_non_terminal_status_still_rests(status: str) -> None:
    """The sweeps' resting boundary itself, status by status (#574, #606).

    ``_list_resting_legs`` uses the sweeps' own gone set, not the adapter's
    general terminal set: ``done_for_day`` is terminal for order-state readers
    but resumes with the next session, so it still rests here. Widening the
    gone set for an unrelated reader - ``stopped`` and ``suspended`` are
    "accounted" rather than working elsewhere - would silently reclassify a
    leg for the flatten's verify and the orphan sweep alike: the verify reads
    clear over a leg that can still fill, and the sweep skips one that can
    open a short on a flat position. Pin the whole boundary rather than the
    one status paper happened to show.
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    for leg in client.parent.legs:
        leg.status = status

    legs = asyncio.run(_adapter(client)._list_resting_legs(client, symbols=None))

    assert {getattr(resting.leg, "id", None) for resting in legs} == {
        "tp-leg",
        "sl-leg",
    }


@pytest.mark.parametrize("status", sorted(_SWEEP_GONE_LEG_STATUSES))
def test_a_leg_in_a_terminal_status_no_longer_rests(status: str) -> None:
    """A leg in a sweep-gone status is off the book, in every gone spelling."""
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    for leg in client.parent.legs:
        leg.status = status

    legs = asyncio.run(_adapter(client)._list_resting_legs(client, symbols=None))

    assert legs == []


def test_a_leg_under_a_parent_that_has_not_filled_is_not_resting() -> None:
    """Only a filled parent's leg protects a position that exists.

    A leg of a pending entry belongs to that entry: amending or cancelling it
    would leave the entry with no protection while the log says the stop was
    placed. The resting predicate is about the parent having filled, not only
    about the leg being non-terminal, so the ``filled`` guard has to stay
    load-bearing.
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    client.parent.status = "new"
    for leg in client.parent.legs:
        leg.status = "new"

    legs = asyncio.run(_adapter(client)._list_resting_legs(client, symbols=None))

    assert legs == []


@pytest.mark.parametrize("status", sorted(_SWEEP_GONE_LEG_STATUSES))
def test_working_ids_for_symbol_excludes_terminal_parents_and_legs(status: str) -> None:
    """The post-cancel re-read names only items that can still work.

    ``_working_ids_for_symbol`` feeds the exit plan's bounded cancel wait; a
    filled parent or a settled sibling leg is not "still working" just because
    it shares a listing with a live leg (#606 review nit). Parametrized over
    the whole sweeps' gone set: a filter spelled as a subset - ``replaced`` is
    the one a hardcoded list drops - holds the exit open on an order the plan
    never cancelled, and the live leg is asserted visible so the test cannot
    pass by excluding everything. ``done_for_day`` is NOT gone here - it
    resumes next session (#606 review, Opus bundle 127 B1).
    """
    client = _BracketPositionClient(positions=[_FakePosition("AAPL", 10.0)])
    client.parent.legs[1].status = status

    ids = asyncio.run(_adapter(client)._working_ids_for_symbol(client, "AAPL"))

    assert "sl-leg" not in ids
    assert "tp-leg" in ids


def test_the_exits_cancel_readers_agree_on_done_for_day() -> None:
    """The exit plan and the post-cancel re-read both keep a ``done_for_day`` leg.

    Maintainer decision on #632 (2026-12-22): the exit cancels such a leg and
    re-places it for the remainder like any other stop. The plan used to skip
    it. The re-read must keep it too, so a refused cancel holds the exit
    (``test_an_exit_is_not_released_over_a_planned_leg_reading_done_for_day``).

    The first assertions pin that the two sets differ by exactly that status.
    """
    assert (
        alpaca_module._TERMINAL_ORDER_STATUSES
        - alpaca_module._SWEEP_GONE_LEG_STATUSES
        == frozenset({"done_for_day"})
    )
    assert not alpaca_module._SWEEP_GONE_LEG_STATUSES - (
        alpaca_module._TERMINAL_ORDER_STATUSES
    )

    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], take_profit_filled=True
    )
    client.parent.legs[1].status = "done_for_day"
    adapter = _adapter(client)

    candidates = adapter._exit_protection_candidates_from_orders(
        client.orders + client.parents, symbol="AAPL", side="sell"
    )
    ids = asyncio.run(adapter._working_ids_for_symbol(client, "AAPL"))

    assert [candidate["order_id"] for candidate in candidates] == ["sl-leg"]
    assert "sl-leg" in ids


def test_the_sweep_boundaries_match_the_adapter() -> None:
    """The status-boundary copies cannot drift apart unnoticed.

    This file mirrors the adapter's general terminal set and the sweeps' own
    gone set as literals, so editing only one side would make this file's
    mirror describe a broker production no longer agrees with, and the
    divergence would land green. The shared Alpaca fake's copy is tied back in
    ``tests/fakes/test_alpaca.py``, where a contract test may import the
    fakes - a module outside ``tests/fakes`` that does so loses its
    money-path gating.
    """
    assert frozenset(_TERMINAL_ORDER_STATUSES) == alpaca_module._TERMINAL_ORDER_STATUSES
    assert frozenset(_SWEEP_GONE_LEG_STATUSES) == alpaca_module._SWEEP_GONE_LEG_STATUSES


def test_the_resting_boundary_names_every_alpaca_status() -> None:
    """The two sides of the sweeps' boundary account for all alpaca-py statuses.

    A status named on neither side is unclassified, and an unclassified leg
    status is whatever the current predicate happens to do with it - the sweep
    boundary would move without anyone editing it. The union also makes moving
    a status across the boundary a visible edit: it has to be removed from one
    of the two lists here, not just added to the adapter's set.
    """
    from alpaca.trading.enums import OrderStatus

    assert frozenset(_SWEEP_GONE_LEG_STATUSES) | frozenset(
        _NON_TERMINAL_LEG_STATUSES
    ) == {status.value for status in OrderStatus}


def test_working_ids_for_symbol_excludes_an_unreadable_id() -> None:
    """An order nobody could name is not "still working".

    ``_control_order_id`` reads a missing or unreadable id as ``None``; adding
    it to the set would let the exit's cancel wait intersect with ``None``
    and hold the exit open on nothing (#606 mutation survivor). A leg without
    an id is still cancelled by its parent's cancel - the re-read is only
    asked about ids, so the failure mode here is a stall, not a missed
    cancel.
    """
    client = _FakeTradingClient(
        positions=[_FakePosition("AAPL", 10.0)],
        orders=[
            _FakeOrder(
                None, "AAPL", "sell", order_type="stop", stop_price=190.0, qty=1.0
            )
        ],
    )

    ids = asyncio.run(_adapter(client)._working_ids_for_symbol(client, "AAPL"))

    assert ids == set()


@pytest.mark.parametrize("status", sorted(_SWEEP_GONE_LEG_STATUSES))
def test_a_parent_whose_legs_are_all_gone_is_not_a_resting_parent(status: str) -> None:
    """A filled bracket with nothing left to protect is not held open.

    ``_parents_with_resting_legs`` keeps a filled parent only while one of its
    legs still rests. Without that guard the flatten's verify and the orphan
    sweep carry a settled bracket's parent around as though a leg could still
    fill, and the sweep spends its page budget on a bracket that ended
    (#606 mutation survivor on the N1/B1 predicate).
    """
    client = _BracketPositionClient(
        positions=[_FakePosition("AAPL", 10.0)], take_profit_filled=True
    )
    for leg in client.parent.legs:
        leg.status = status

    parents = asyncio.run(
        _adapter(client)._list_filled_parents_with_held_legs(client, None)
    )

    assert [parent.id for parent in parents] == []


def test_iter_working_items_keeps_a_done_for_day_order() -> None:
    """It resumes and can fill, so an exit marker is not spent over it (#632)."""
    order = _FakeOrder(
        "dfd-1", "AAPL", "sell", order_type="stop", status="done_for_day", qty=1.0
    )

    items = list(AlpacaLiveAdapter._iter_working_items([order], "AAPL"))

    assert [item.id for _parent, item in items] == ["dfd-1"]


@pytest.mark.parametrize("status", sorted(_SWEEP_GONE_LEG_STATUSES))
def test_iter_working_items_excludes_terminal_orders(status: str) -> None:
    """The working-items iterator ends where the resting boundary does.

    ``_iter_working_items`` feeds the exit marker, the heal and the reprotect
    reconcile; a terminal item in that stream is a parent or leg the platform
    has already settled, and treating it as working holds protection markers
    pending over a book that is already quiet (#606 mutation survivor). The
    live item is asserted alongside, so the test cannot pass by yielding
    nothing.
    """
    terminal = _FakeOrder(
        "dead-1", "AAPL", "sell", order_type="stop", status=status, qty=1.0
    )
    working = _FakeOrder(
        "live-1", "AAPL", "sell", order_type="stop", status="held", qty=1.0
    )

    items = list(AlpacaLiveAdapter._iter_working_items([terminal, working], "AAPL"))

    assert [item.id for _parent, item in items] == ["live-1"]


def test_the_exit_cancel_reader_is_account_wide_and_the_plan_scopes_it() -> None:
    """The re-read is not per-symbol, and the plan is what makes it safe.

    ``_working_ids_for_symbol`` reads an account-wide ``status=open`` page and
    applies no symbol filter of its own, so a foreign symbol's working id is
    in its answer. Nothing today can act on that: both call sites intersect
    the set with ``plan["order_ids"]``, and the plan is built from
    ``_exit_protection_candidates`` on one symbol. Pinning both halves keeps
    that from being read as per-symbol by a future caller (#606 pre-mortem):
    the reader's breadth is deliberate, the plan's narrowness is the guard.
    """
    client = _FakeTradingClient(
        positions=[_FakePosition("AAPL", 10.0), _FakePosition("MSFT", 4.0)],
        orders=[
            _FakeOrder(
                "aapl-stop",
                "AAPL",
                "sell",
                order_type="stop",
                stop_price=190.0,
                qty=10.0,
            ),
            _FakeOrder(
                "msft-stop",
                "MSFT",
                "sell",
                order_type="stop",
                stop_price=300.0,
                qty=4.0,
            ),
        ],
    )
    adapter = _adapter(client)

    ids = asyncio.run(adapter._working_ids_for_symbol(client, "AAPL"))
    planned = {
        order_id
        for candidate in adapter._exit_protection_candidates_from_orders(
            client.orders, symbol="AAPL", side="sell"
        )
        for order_id in candidate["cancel_ids"]
    }

    assert "aapl-stop" in ids
    assert "msft-stop" in ids, "the listing is account-wide; the reader does not filter"
    assert planned == {"aapl-stop"}
    assert set(ids) & planned == {"aapl-stop"}, "the plan is what scopes the answer"


def test_the_held_leg_scan_is_scoped_to_the_symbols_asked_for() -> None:
    """The ``status=all`` held-leg scan reads only the symbols it was given.

    Both sweeps hand this scan a symbol set - the flatten its position's, the
    orphan sweep ``None`` because account-wide is its whole job - and the
    scan's 20-page budget is what bounds a mature account's history. An
    unscoped scan spends that budget on other symbols' orders and then fails
    the sweep closed on a page it never needed, so the scope is pinned rather
    than left to the API filter (#606 mutation survivors).
    """
    aapl_stop = _FakeOrder(
        "aapl-stop", "AAPL", "sell", order_type="stop", status="held", qty=1.0
    )
    msft_stop = _FakeOrder(
        "msft-stop", "MSFT", "sell", order_type="stop", status="held", qty=1.0
    )
    aapl_parent = _FakeOrder(
        "aapl-parent",
        "AAPL",
        "buy",
        order_type="market",
        status="filled",
        legs=[aapl_stop],
    )
    msft_parent = _FakeOrder(
        "msft-parent",
        "MSFT",
        "buy",
        order_type="market",
        status="filled",
        legs=[msft_stop],
    )
    client = _FakeTradingClient(
        parents=[aapl_parent, msft_parent],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    parents = asyncio.run(adapter._list_filled_parents_with_held_legs(client, {"AAPL"}))
    legs = asyncio.run(adapter._list_resting_legs(client, symbols={"AAPL"}))

    assert [order.id for order in parents] == ["aapl-parent"]
    assert [leg.leg.id for leg in legs] == ["aapl-stop"]


def test_the_sweep_gone_set_never_names_a_working_order() -> None:
    """No status the platform still calls working is gone for the sweeps.

    ``_ALPACA_WORKING_ORDER_STATUSES`` is what ``order_state`` reports as
    working, so a status in both sets would let the sweeps treat as gone an
    order the rest of the platform believes is still reserving quantity
    (#606 review). The two sets are spelled independently - a denylist here,
    an allowlist there - and this is what keeps the spelling from drifting
    into contradicting each other. Read off the adapter's sets rather than
    this file's mirror, so the production boundary is what is checked.
    """
    assert not alpaca_module._SWEEP_GONE_LEG_STATUSES & frozenset(
        alpaca_module._ALPACA_WORKING_ORDER_STATUSES
    )
    # The reconciliation boundary is the same story in the other direction: an
    # order cannot be both "accounted for" (a missing-order mismatch is not a
    # failure) and "working" (still reserving quantity), or ``order_state``
    # answers one question two ways and the reconcile's answer depends on the
    # order the two sets are spelled in.
    assert not alpaca_module._ALPACA_ACCOUNTED_ORDER_STATUSES & frozenset(
        alpaca_module._ALPACA_WORKING_ORDER_STATUSES
    )


@pytest.mark.parametrize("status", ["new", "done_for_day"])
def test_reconcile_reprotect_orders_uses_and_advances_the_watermark(
    monkeypatch, status
) -> None:
    """The account-wide reprotect scan is bounded by a persisted watermark.

    Without it a minute-bar account passes the 12,500-order page cap within
    weeks and every connect's reconcile raises - the #277 defect returns.
    The bound is the earliest still-working ``-reprotect`` order's
    ``submitted_at`` (minus the shared margin), or the pass start when none
    worked; a failed pass never moves it (#350 review). A ``done_for_day``
    order can still fill next session and bounds it too (#632).
    """
    store: dict[str, dict] = {}
    monkeypatch.setattr(
        alpaca_module,
        "get_live_adapter_state",
        lambda account_id, key: store.get(f"{account_id}|{key}"),
    )
    monkeypatch.setattr(
        alpaca_module,
        "set_live_adapter_state",
        lambda account_id, key, value: store.__setitem__(
            f"{account_id}|{key}", dict(value)
        ),
    )
    monkeypatch.setattr(
        alpaca_module, "get_live_signal_metadata", lambda _sid: {}
    )
    working_at = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    reprotect = _FakeOrder(
        id=str(uuid4()),
        symbol="AAPL",
        side="sell",
        order_type="stop",
        qty=6.0,
        stop_price=190.0,
        status=status,
        submitted_at=working_at,
        client_order_id=f"{uuid4()}-reprotect-{uuid4()}",
    )
    client = _FakeTradingClient(orders=[reprotect])
    adapter = _adapter(client)
    adapter.account_id = "acct-wm"
    seen_after: list[object] = []
    original = client.get_orders

    def _record(filter=None):  # noqa: A002 - mirrors alpaca-py
        seen_after.append(getattr(filter, "after", None))
        return original(filter)

    client.get_orders = _record  # type: ignore[method-assign]

    asyncio.run(adapter._reconcile_reprotect_orders())

    # First pass: no watermark -> unbounded; the working order bounds it.
    assert seen_after == [None]
    expected = (working_at - timedelta(minutes=5)).isoformat()
    assert store["acct-wm|alpaca_reprotect_reconcile_after"]["after"] == expected

    asyncio.run(adapter._reconcile_reprotect_orders())

    # Second pass: the persisted bound reaches the broker as ``after``.
    assert seen_after[1] == datetime.fromisoformat(expected)


def test_recover_exit_reprotections_clears_superseded_markers(monkeypatch) -> None:
    """Once a symbol's newest marker resolves, its older markers are spent."""
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch,
        [
            _reprotect_row(
                {
                    "side": "sell",
                    "stop_price": 190.0,
                    "take_profit_price": 210.0,
                },
                signal_id="sig-new",
            )
        ],
    )
    _patch_marker_clears(monkeypatch)
    superseded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda _sid: {},  # marker gone -> the newest row resolved
    )
    monkeypatch.setattr(
        alpaca_module,
        "clear_superseded_exit_reprotection_markers",
        lambda account_id, symbol, *, keep_signal_id: superseded.append(
            (account_id, symbol, keep_signal_id)
        )
        or 2,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    assert superseded == [(adapter.account_id, "AAPL", "sig-new")]


def test_recovery_clears_superseded_markers_only_for_the_resolved_symbol(
    monkeypatch,
) -> None:
    """Two symbols, each with an older and a newest marker (#350 review).

    AAPL's newest resolves (its position is flat); MSFT's newest stays
    pending (its exit order still works). Only AAPL's superseded markers may
    be cleared - and the clear must be keyed on AAPL's OWN resolved signal,
    not on whatever row the listing loop happened to leave behind: passing
    the stale ``row`` would check MSFT's still-pending signal metadata and
    spend nothing, or worse clear under the wrong ``keep_signal_id``.
    """
    rows = [
        _reprotect_row(
            {"side": "sell", "stop_price": 190.0},
            signal_id="sig-aapl-new",
            symbol="AAPL",
        ),
        _reprotect_row(
            {"side": "sell", "stop_price": 180.0},
            signal_id="sig-aapl-old",
            symbol="AAPL",
        ),
        _reprotect_row(
            {"side": "sell", "stop_price": 100.0},
            signal_id="sig-msft-new",
            symbol="MSFT",
            broker_order_id="exit-msft",
        ),
        # Last row on purpose: a stale loop variable names THIS signal.
        _reprotect_row(
            {"side": "sell", "stop_price": 90.0},
            signal_id="sig-msft-old",
            symbol="MSFT",
        ),
    ]
    _patch_pending_reprotections(monkeypatch, rows)
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-msft",
                symbol="MSFT",
                side="sell",
                order_type="limit",
                qty=5.0,
                status="new",
            )
        ],
        positions=[_FakePosition("MSFT", 5.0)],
    )
    adapter = _adapter(client)
    adapter.account_id = "acct-two-symbol"
    _patch_marker_clears(monkeypatch)

    def _metadata(signal_id):
        # Only AAPL's resolved signal reads as marker-free; every MSFT
        # signal still carries its marker, so a stale-row lookup early-
        # returns instead of clearing.
        if str(signal_id).startswith("sig-msft"):
            return {"exit_reprotection": {"side": "sell"}}
        return {}

    monkeypatch.setattr(
        alpaca_module, "get_live_signal_metadata", _metadata
    )
    superseded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_superseded_exit_reprotection_markers",
        lambda account_id, symbol, *, keep_signal_id: superseded.append(
            (account_id, symbol, keep_signal_id)
        )
        or 1,
    )

    asyncio.run(adapter._recover_exit_reprotections())

    # AAPL resolved -> its older markers are spent, kept apart from the
    # resolved signal. MSFT stayed pending -> no clear call for it at all.
    assert superseded == [("acct-two-symbol", "AAPL", "sig-aapl-new")]


def test_reconciliation_orders_do_not_mark_market_exits_as_protection() -> None:
    """#303: a working exit is a market order; "reduces a position" alone must
    not mark it protection, or the reconciler reports it missing and halts
    entries on a healthy account."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("exit-1", "AAPL", "sell", order_type="market"),
            _FakeOrder("tp-1", "AAPL", "sell", order_type="limit"),
            _FakeOrder("sl-1", "AAPL", "sell", order_type="stop", stop_price=90.0),
            _FakeOrder("entry-1", "MSFT", "buy", order_type="limit"),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    views = {
        view.order_id: view
        for view in asyncio.run(_adapter(client).list_reconciliation_orders())
    }

    assert views["exit-1"].protection is False
    assert views["tp-1"].protection is True
    assert views["sl-1"].protection is True
    assert views["entry-1"].protection is False


def test_reconciliation_orders_mark_bracket_legs_as_protection() -> None:
    legs = [
        _FakeOrder("leg-tp", "AAPL", "sell", order_type="limit"),
        _FakeOrder("leg-sl", "AAPL", "sell", order_type="stop", stop_price=90.0),
    ]
    client = _FakeTradingClient(
        orders=[_FakeOrder("parent-1", "AAPL", "buy", order_type="market", legs=legs)],
        positions=[_FakePosition("AAPL", 10.0)],
    )

    views = {
        view.order_id: view
        for view in asyncio.run(_adapter(client).list_reconciliation_orders())
    }

    assert views["leg-tp"].protection is True
    assert views["leg-sl"].protection is True


def test_order_remaining_qty_reports_qty_minus_filled() -> None:
    from live_runner.alpaca_adapter import _order_remaining_qty

    order = _FakeOrder("o1", "AAPL", "buy", qty=10.0, filled_qty=4.0)
    assert _order_remaining_qty(order) == pytest.approx(6.0)


def test_order_remaining_qty_is_none_when_qty_is_unreadable() -> None:
    from live_runner.alpaca_adapter import _order_remaining_qty

    assert _order_remaining_qty(_FakeOrder("o1", "AAPL", "buy", qty="junk", filled_qty=0.0)) is None
    assert _order_remaining_qty(_FakeOrder("o1", "AAPL", "buy", qty=None, filled_qty=0.0)) is None


def test_order_remaining_qty_is_none_when_filled_qty_is_unreadable() -> None:
    # An unreadable filled_qty is "unknown", never 0: guessing 0 would
    # overstate the working quantity.
    from live_runner.alpaca_adapter import _order_remaining_qty

    order = _FakeOrder("o1", "AAPL", "buy", qty=10.0, filled_qty="junk")
    assert _order_remaining_qty(order) is None
    order = _FakeOrder("o1", "AAPL", "buy", qty=10.0, filled_qty=None)
    assert _order_remaining_qty(order) is None


def test_order_remaining_qty_reports_zero_when_filled_covers_qty() -> None:
    # filled >= qty on an order still listed as working means "filled but not
    # yet off the book": the remaining working qty is 0, not the full qty.
    from live_runner.alpaca_adapter import _order_remaining_qty

    assert _order_remaining_qty(_FakeOrder("o1", "AAPL", "buy", qty=10.0, filled_qty=10.0)) == 0.0
    assert _order_remaining_qty(_FakeOrder("o1", "AAPL", "buy", qty=10.0, filled_qty=12.0)) == 0.0


def test_get_order_state_maps_broker_statuses() -> None:
    """Reconciliation lookups: accounted-for statuses drop the finding, the
    rest fail closed (#303)."""
    orders = {
        "ord-expired": SimpleNamespace(status="expired"),
        "ord-filled": SimpleNamespace(status="filled"),
        "ord-working": SimpleNamespace(status="new"),
        "ord-weird": SimpleNamespace(status="some_future_status"),
        "ord-done-for-day": SimpleNamespace(status="done_for_day"),
        "ord-stopped": SimpleNamespace(status="stopped"),
        "ord-suspended": SimpleNamespace(status="suspended"),
        "ord-replaced": SimpleNamespace(status="replaced"),
    }

    def get_order_by_id(order_id):
        order = orders.get(order_id)
        if order is None:
            raise RuntimeError("404 not found")
        return order

    client = SimpleNamespace(get_order_by_id=get_order_by_id)
    adapter = _adapter(client)

    assert asyncio.run(adapter.get_order_state("ord-expired")) == "terminal"
    # A fill is not a dead order: callers must never resubmit it as terminal.
    assert asyncio.run(adapter.get_order_state("ord-filled")) == "filled"
    assert asyncio.run(adapter.get_order_state("ord-working")) == "working"
    assert asyncio.run(adapter.get_order_state("ord-weird")) is None
    assert asyncio.run(adapter.get_order_state("ord-missing")) is None
    for order_id in (
        "ord-done-for-day",
        "ord-stopped",
        "ord-suspended",
        "ord-replaced",
    ):
        assert asyncio.run(adapter.get_order_state(order_id)) == "terminal"


def test_get_order_state_falls_back_to_client_order_id() -> None:
    def get_order_by_id(order_id):
        raise RuntimeError("404 not found")

    def get_order_by_client_id(client_order_id):
        if client_order_id != "sig-1":
            raise RuntimeError("404 not found")
        return SimpleNamespace(status="canceled")

    client = SimpleNamespace(
        get_order_by_id=get_order_by_id,
        get_order_by_client_id=get_order_by_client_id,
    )
    adapter = _adapter(client)

    assert (
        asyncio.run(adapter.get_order_state("broker-id", client_order_id="sig-1"))
        == "terminal"
    )


def test_install_http_timeout_wraps_the_session_once() -> None:
    from live_runner.alpaca_adapter import _install_http_timeout

    calls: list[dict] = []

    class _Session:
        def request(self, method, url, **kwargs):
            calls.append({"method": method, "kwargs": kwargs})
            return "ok"

    client = SimpleNamespace(_session=_Session())
    _install_http_timeout(client, 12.5)
    _install_http_timeout(client, 99.0)  # second call must not double-wrap

    assert client._session.request("GET", "https://example.invalid") == "ok"
    assert calls == [
        {"method": "GET", "kwargs": {"timeout": 12.5}}
    ]

# ── get_max_leverage (#240/#302) ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("multiplier", "expected"),
    [
        # multiplier=4 is intraday buying power only; Reg T caps overnight
        # marginable-stock positions at 2x, and no platform order is marked
        # intraday-only, so the ceiling is the conservative min(multiplier, 2).
        ("4", 2.0),
        ("2", 2.0),
        ("1", 1.0),
    ],
)
def test_get_max_leverage_returns_the_overnight_reg_t_ceiling(
    multiplier: str, expected: float
) -> None:
    client = _FakeTradingClient()
    client.account.multiplier = multiplier
    assert asyncio.run(_adapter(client).get_max_leverage("AAPL")) == pytest.approx(expected)


def test_get_max_leverage_crypto_stays_at_the_1x_default() -> None:
    # Alpaca offers no crypto margin: the multiplier does not apply, so the
    # lookup reports unknown and the caps fail closed to 1x.
    client = _FakeTradingClient()
    client.account.multiplier = "4"
    assert asyncio.run(_adapter(client).get_max_leverage("BTC/USD")) is None
    assert asyncio.run(_adapter(client).get_max_leverage("BTCUSD")) is None


def test_get_max_leverage_unreadable_multiplier_fails_closed() -> None:
    client = _FakeTradingClient()
    client.account = SimpleNamespace(cash=1.0, equity=1.0, currency="USD")
    assert asyncio.run(_adapter(client).get_max_leverage("AAPL")) is None
    client.account.multiplier = "0"
    assert asyncio.run(_adapter(client).get_max_leverage("AAPL")) is None


# ── get_used_margin (#359) ────────────────────────────────────────────────────


def test_get_used_margin_prefers_the_brokers_initial_margin() -> None:
    # The broker's own figure already prices marginable vs non-marginable and
    # crypto positions; it wins over any local approximation.
    client = _FakeTradingClient()
    client.account.initial_margin = "1234.56"
    assert asyncio.run(_adapter(client).get_used_margin()) == pytest.approx(1234.56)


def test_get_used_margin_falls_back_to_position_notionals_over_leverage() -> None:
    # No initial_margin on the account: sum |market value| / effective
    # leverage — min(multiplier, 2) for marginable stocks, 1x for crypto and
    # non-marginable assets.
    client = _FakeTradingClient()
    client.positions = [
        SimpleNamespace(
            symbol="AAPL", market_value="100000", asset_class="us_equity",
            asset_marginable=True,
        ),
        SimpleNamespace(
            symbol="BTC/USD", market_value="-40000", asset_class="crypto",
            asset_marginable=False,
        ),
        SimpleNamespace(
            symbol="XYZ", market_value="30000", asset_class="us_equity",
            asset_marginable=False,
        ),
    ]
    # multiplier "2" -> overnight leverage 2 for the marginable stock only:
    # 100000/2 + 40000/1 + 30000/1 = 120000.
    assert asyncio.run(_adapter(client).get_used_margin()) == pytest.approx(120_000.0)


def test_get_used_margin_fallback_without_positions_is_zero() -> None:
    client = _FakeTradingClient()
    assert asyncio.run(_adapter(client).get_used_margin()) == 0.0


def test_get_used_margin_returns_none_when_positions_are_unreadable() -> None:
    client = _FakeTradingClient()

    def _boom():
        raise RuntimeError("positions endpoint down")

    client.get_all_positions = _boom
    assert asyncio.run(_adapter(client).get_used_margin()) is None


def test_get_used_margin_raises_on_an_unreadable_position_value() -> None:
    # A partial sum would understate used margin and overstate free margin:
    # ``parse_money`` raises ``MoneyParseError`` so the caps refuse.
    from shared.money import MoneyParseError

    client = _FakeTradingClient()
    client.positions = [
        SimpleNamespace(symbol="AAPL", market_value=None),
    ]
    with pytest.raises(MoneyParseError):
        asyncio.run(_adapter(client).get_used_margin())


def test_get_used_margin_raises_on_a_non_finite_position_value() -> None:
    # market_value is Optional[str] on the broker model; "nan" parses but is
    # not a usable notional, so the fallback must fail closed like any other
    # unreadable figure.
    from shared.money import MoneyParseError

    client = _FakeTradingClient()
    client.positions = [
        SimpleNamespace(symbol="AAPL", market_value="nan"),
    ]
    with pytest.raises(MoneyParseError):
        asyncio.run(_adapter(client).get_used_margin())


def test_get_used_margin_raises_on_a_garbage_initial_margin() -> None:
    # A present-but-unreadable ``initial_margin`` is not "absent": it raises
    # so the caps refuse, instead of silently degrading to the approximation.
    from shared.money import MoneyParseError

    client = _FakeTradingClient()
    client.account.initial_margin = "junk"
    with pytest.raises(MoneyParseError):
        asyncio.run(_adapter(client).get_used_margin())


def test_get_max_leverage_garbage_multiplier_raises_money_parse_error() -> None:
    # A present-but-unreadable multiplier is not "absent": it raises so the
    # caps' ``_safe_max_leverage`` maps it to the 1x ceiling, never to a guess.
    from shared.money import MoneyParseError

    client = _FakeTradingClient()
    client.account.multiplier = "junk"
    with pytest.raises(MoneyParseError):
        asyncio.run(_adapter(client).get_max_leverage("AAPL"))


# ── Money fields fail closed (#280) ──────────────────────────────────────────
#
# ``_to_float(..., default=0.0)`` used to map an unreadable money field onto
# zero: a malformed qty read as "flat", a malformed stop price as "no stop",
# a malformed cash balance as "0.00". Every money field below now parses
# through ``shared.money`` and raises on a value the broker did not really send.


def test_get_balance_raises_on_an_unreadable_cash_field() -> None:
    client = SimpleNamespace(
        get_account=lambda: SimpleNamespace(cash="not-a-number", equity=100.0)
    )
    adapter = _adapter(client)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_balance())


def test_get_balance_raises_on_an_unreadable_equity_field() -> None:
    client = SimpleNamespace(
        get_account=lambda: SimpleNamespace(cash=100.0, equity="not-a-number")
    )
    adapter = _adapter(client)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_balance())


def test_get_balance_falls_back_to_cash_when_equity_is_absent() -> None:
    client = SimpleNamespace(
        get_account=lambda: SimpleNamespace(cash=100.0, equity=None)
    )
    adapter = _adapter(client)  # type: ignore[arg-type]

    balance, equity = asyncio.run(adapter.get_balance())

    assert (balance, equity) == (100.0, 100.0)


def test_get_positions_raises_on_an_unreadable_required_money_field() -> None:
    # avg_entry_price is a required broker field; a garbage value still fails
    # the whole listing rather than reporting a guessed entry price.
    client = _FakeTradingClient(positions=[_position_row(avg_entry_price="junk")])
    adapter = _adapter(client)

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_positions())


def test_get_positions_tolerates_absent_display_money_fields() -> None:
    # current_price/unrealized_pl are Optional[str] on the Alpaca model: null
    # is a legitimate broker answer and no risk path reads them, so the row
    # must list with None rather than take down get_positions — and with it
    # the flatten and exit-sizing paths.
    client = _FakeTradingClient(
        positions=[_position_row(current_price=None, unrealized_pl=None)]
    )
    adapter = _adapter(client)

    positions = asyncio.run(adapter.get_positions())

    assert positions[0]["current_price"] is None
    assert positions[0]["unrealized_pnl"] is None
    assert "current_price_unparseable" not in positions[0]


def test_get_positions_marks_garbage_display_money_fields() -> None:
    client = _FakeTradingClient(
        positions=[_position_row(current_price="junk", unrealized_pl="junk")]
    )
    adapter = _adapter(client)

    positions = asyncio.run(adapter.get_positions())

    assert positions[0]["current_price"] is None
    assert positions[0]["current_price_unparseable"] is True
    assert positions[0]["unrealized_pnl"] is None
    assert positions[0]["unrealized_pnl_unparseable"] is True


def test_flatten_completes_with_null_display_money_fields() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=1.0, stop_price=90.0
            )
        ],
        positions=[_position_row(current_price=None, unrealized_pl=None, qty=1.0)],
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert client.close_calls == ["AAPL"]


def test_flatten_completes_with_a_garbage_stop_leg_price() -> None:
    # _best_stop_price only picks a price to *restore* a protection if the
    # close fails; one unreadable leg must not abort the flatten for every
    # remaining symbol.
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=1.0, stop_price="junk"
            )
        ],
        positions=[_position_row(qty=1.0)],
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is True
    assert client.cancelled == ["sl-1"]
    assert client.close_calls == ["AAPL"]


def test_protective_stop_skips_an_unreadable_stop_price() -> None:
    from live_runner.alpaca_adapter import _protective_stop_of

    order = {
        "id": "stop-1",
        "symbol": "AAPL",
        "side": "sell",
        "order_type": "stop",
        "stop_price": "junk",
        "qty": 1.0,
    }

    # Skipped, not raised: the symbol then lists zero stops and the trailing
    # path refuses to amend on anything but exactly one — fail closed per
    # symbol instead of downing the whole account's listing.
    assert _protective_stop_of(order, order, {"AAPL": "sell"}) is None


def test_protective_stop_tolerates_an_unreadable_qty() -> None:
    from live_runner.alpaca_adapter import _protective_stop_of

    order = {
        "id": "stop-1",
        "symbol": "AAPL",
        "side": "sell",
        "order_type": "stop",
        "stop_price": 190.0,
        "qty": "junk",
    }

    stop = _protective_stop_of(order, order, {"AAPL": "sell"})

    assert stop is not None
    assert stop.qty is None


@pytest.mark.parametrize("status", sorted(_TERMINAL_ORDER_STATUSES))
def test_protective_stop_ignores_a_terminal_candidate(status: str) -> None:
    """No terminal stop is amendable, in every terminal spelling.

    ``_TERMINAL_ORDER_STATUSES`` now decides what the trailing path may amend
    as well as what the order-state readers see, so a status is only ever
    added to it by a decision about both. Parametrized over the whole set -
    not the one status a test happened to use - because a stop the broker
    already filled or cancelled cannot be re-priced, and offering one for
    amendment moves a protection that no longer exists while the log says it
    was trailed.
    """
    from live_runner.alpaca_adapter import _protective_stop_of

    order = {
        "id": "stop-1",
        "symbol": "AAPL",
        "side": "sell",
        "order_type": "stop",
        "status": status,
        "stop_price": 190.0,
        "qty": 1.0,
    }

    assert _protective_stop_of(order, order, {"AAPL": "sell"}) is None


def test_protective_stop_still_offers_a_working_stop() -> None:
    """The guard above does not hide a stop that is still working.

    Without this the parametrized test would pass on a candidate filter that
    rejects everything, which is the same fail-closed-looking bug in the
    other direction: the trailing path refuses to amend a live stop.
    """
    from live_runner.alpaca_adapter import _protective_stop_of

    order = {
        "id": "stop-1",
        "symbol": "AAPL",
        "side": "sell",
        "order_type": "stop",
        "status": "held",
        "stop_price": 190.0,
        "qty": 1.0,
    }

    assert _protective_stop_of(order, order, {"AAPL": "sell"}) is not None


def test_protective_stop_rejects_a_candidate_on_the_wrong_side() -> None:
    """A stop that does not reduce the position is not the position's stop.

    ``reducing_sides`` is what says a sell order protects a long position; a
    buy-side stop on a long is somebody else's order, and amending it moves a
    protection this position does not have (#606 mutation survivor).
    """
    from live_runner.alpaca_adapter import _protective_stop_of

    order = {
        "id": "stop-1",
        "symbol": "AAPL",
        "side": "buy",
        "order_type": "stop",
        "stop_price": 190.0,
        "qty": 1.0,
    }

    assert _protective_stop_of(order, order, {"AAPL": "sell"}) is None


@pytest.mark.parametrize("stop_price", [0.0, -1.0])
def test_protective_stop_rejects_a_non_positive_stop_price(stop_price: float) -> None:
    """A stop nobody could trail is not offered for amendment.

    A zero or negative ``stop_price`` is not a level anything can be trailed
    to: offering it means the amend path is asked to move protection to a
    price that cannot trigger (#606 mutation survivor).
    """
    from live_runner.alpaca_adapter import _protective_stop_of

    order = {
        "id": "stop-1",
        "symbol": "AAPL",
        "side": "sell",
        "order_type": "stop",
        "stop_price": stop_price,
        "qty": 1.0,
    }

    assert _protective_stop_of(order, order, {"AAPL": "sell"}) is None


def test_list_protective_stops_isolates_a_malformed_candidate() -> None:
    client = _FakeTradingClient(
        positions=[_FakePosition("AAPL", 10.0), _FakePosition("MSFT", 5.0)],
        orders=[
            _FakeOrder(
                "bad-1", "AAPL", "sell", order_type="stop", stop_price="junk"
            ),
            _FakeOrder(
                "ok-1", "MSFT", "sell", order_type="stop", stop_price=300.0
            ),
        ],
    )
    adapter = _adapter(client)

    stops = asyncio.run(adapter.list_protective_stops())

    assert [stop.order_id for stop in stops] == ["ok-1"]


def test_list_protective_stops_drops_a_symbol_with_an_unreadable_candidate() -> None:
    # A malformed stop on a symbol that also has a readable one is ambiguous:
    # listing only the readable stop would let trailing amend it while the
    # malformed one stays put. The whole symbol must list zero stops so the
    # trailing path fails closed.
    client = _FakeTradingClient(
        positions=[_FakePosition("AAPL", 10.0)],
        orders=[
            _FakeOrder(
                "bad-1", "AAPL", "sell", order_type="stop", stop_price="junk"
            ),
            _FakeOrder(
                "ok-1", "AAPL", "sell", order_type="stop", stop_price=190.0
            ),
        ],
    )
    adapter = _adapter(client)

    stops = asyncio.run(adapter.list_protective_stops())

    assert stops == []


def test_best_stop_price_skips_an_unreadable_stop_price() -> None:
    adapter = _adapter(_FakeTradingClient())
    bad = SimpleNamespace(id="bad-1", symbol="AAPL", stop_price="junk")
    good = SimpleNamespace(id="ok-1", symbol="AAPL", stop_price=190.0)

    assert adapter._best_stop_price([bad], "AAPL") is None
    assert adapter._best_stop_price([bad, good], "AAPL") == 190.0


def test_best_stop_reads_the_side_of_the_stop_it_picked() -> None:
    """#692 item 3: the side comes from the book's stops. A nested
    ``stop_loss`` on an entry bracket reduces the parent's fill, so its side is
    the opposite of the parent's. On an exit OCO it is the parent's own side.
    An unreadable side is ``None``, never a guess."""
    adapter = _adapter(_FakeTradingClient())
    plain = SimpleNamespace(id="sl-1", symbol="AAPL", side="sell", stop_price=190.0)
    bracket = SimpleNamespace(
        id="p-1",
        symbol="AAPL",
        side="buy",
        order_class="bracket",
        stop_price=None,
        stop_loss=SimpleNamespace(stop_price=185.0),
    )
    exit_oco = SimpleNamespace(
        id="oco-1",
        symbol="AAPL",
        side="sell",
        order_class="oco",
        stop_price=None,
        stop_loss=SimpleNamespace(stop_price=186.0),
    )
    unreadable = SimpleNamespace(id="sl-2", symbol="AAPL", side="??", stop_price=180.0)

    assert adapter._best_stop([plain], "AAPL") == (190.0, "sell")
    assert adapter._best_stop([bracket], "AAPL") == (185.0, "sell")
    assert adapter._best_stop([exit_oco], "AAPL") == (186.0, "sell")
    assert adapter._best_stop([unreadable], "AAPL") == (180.0, None)
    assert adapter._best_stop([], "AAPL") == (None, None)


def test_best_stop_reports_no_side_when_the_book_is_ambiguous() -> None:
    """#711 verify F1: ``_best_stop`` does not filter on the reducing side,
    so a long's book can hold a buy stop-entry ahead of the sell stop. Its side
    would gate a carried level wrongly: the next flatten reads it as "flipped"
    and silently drops the restore. A book whose stops disagree, or that holds
    an entry parent's own stop trigger, reports no side, so the level stays
    unsided and loud."""
    adapter = _adapter(_FakeTradingClient())
    sell_stop = SimpleNamespace(id="sl-1", symbol="AAPL", side="sell", stop_price=190.0)
    buy_stop = SimpleNamespace(id="se-1", symbol="AAPL", side="buy", stop_price=210.0)
    stop_entry = SimpleNamespace(
        id="se-2",
        symbol="AAPL",
        side="sell",
        order_class="bracket",
        stop_price=170.0,
    )

    assert adapter._best_stop([buy_stop, sell_stop], "AAPL") == (210.0, None)
    assert adapter._best_stop([stop_entry], "AAPL") == (170.0, None)
    assert adapter._best_stop([stop_entry, sell_stop], "AAPL") == (170.0, None)


def test_reconcile_skips_a_money_parse_error_and_continues() -> None:
    adapter = _adapter(_FakeTradingClient())

    async def _page(before, max_signals):
        return ["sig-1", "sig-2"] if before is None else []

    adapter._fetch_reconciliation_page = _page
    seen: list[str] = []

    async def _reconcile(signal_id):
        seen.append(signal_id)
        if signal_id == "sig-1":
            raise MoneyParseError("unreadable money value: 'junk'")
        return True

    adapter._reconcile_signal_fill = _reconcile

    assert asyncio.run(adapter.reconcile_executions()) == 1
    assert seen == ["sig-1", "sig-2"]


def test_reconcile_does_not_swallow_a_non_parse_value_error() -> None:
    # Only MoneyParseError is skipped per signal: a programming error or a
    # database ValueError must surface, not read as "unreadable order data".
    adapter = _adapter(_FakeTradingClient())

    async def _page(before, max_signals):
        return ["sig-1"] if before is None else []

    adapter._fetch_reconciliation_page = _page

    async def _reconcile(signal_id):
        raise ValueError("database constraint violated")

    adapter._reconcile_signal_fill = _reconcile

    with pytest.raises(ValueError, match="database constraint violated"):
        asyncio.run(adapter.reconcile_executions())


def test_reconcile_raises_on_an_unreadable_filled_qty() -> None:
    class _OrderClient:
        def get_order_by_client_id(self, _signal_id):
            return SimpleNamespace(filled_qty="junk")

    adapter = _adapter(_OrderClient())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter._reconcile_signal_fill("00000000-0000-0000-0000-000000000001"))


def test_order_filled_qty_reads_an_unreadable_quantity_as_unknown() -> None:
    """``None`` means "unknown", not zero: the refuse-cancel excusal must not
    read a quantity nobody could parse as "nothing filled" (#280)."""
    from live_runner.alpaca_adapter import _order_filled_qty

    assert _order_filled_qty(SimpleNamespace(filled_qty="junk")) is None
    assert _order_filled_qty(SimpleNamespace(filled_qty=float("nan"))) is None
    assert _order_filled_qty(SimpleNamespace()) is None
    assert _order_filled_qty(SimpleNamespace(filled_qty=2.5)) == 2.5


def test_a_refused_cancel_is_not_excused_by_an_unreadable_filled_qty() -> None:
    """A ``canceled`` order whose ``filled_qty`` cannot be read proves nothing:
    it may have executed, so the refusal stands (#280)."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "entry-1", "AAPL", "buy", status="canceled", filled_qty="junk"
            )
        ]
    )
    adapter = _adapter(client)

    assert asyncio.run(adapter._cancel_already_gone(client, "entry-1")) is False


# ── #382: cancel_orders adapter-level pins ───────────────────────────────────
#
# The runner-level tests only stub ``cancel_orders``; these pin the broker
# side. Only top-level working orders on the named symbol may be cancelled -
# nested bracket legs are position protection and are never even listed.


def test_cancel_orders_cancels_matching_orders_by_id_and_client_id() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("o1", "AAPL", "buy"),
            _FakeOrder("o2", "AAPL", "sell"),
            _FakeOrder("o3", "MSFT", "buy"),
        ]
    )
    client.orders[1].client_order_id = "sig-2"

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"o1", "sig-2"}, symbol="AAPL")
    )

    assert sorted(client.cancelled) == ["o1", "o2"]
    assert outcome.completed == 2
    assert outcome.unidentified == ()
    assert outcome.failed == ()


def test_cancel_orders_leaves_other_symbols_and_unmatched_orders() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("o1", "MSFT", "buy"),  # ref names it, wrong symbol
            _FakeOrder("o2", "AAPL", "buy"),  # right symbol, no ref names it
        ]
    )
    client.orders[0].client_order_id = "sig-1"

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"o1", "sig-1", "missing"}, symbol="AAPL")
    )

    assert client.cancelled == []
    assert outcome.completed == 0
    # None of the refs named a listed working order on AAPL: each is
    # ``unmatched`` - "already gone", which proves no retirement (#562 B2).
    assert outcome.unmatched == ("missing", "o1", "sig-1")
    # But o1 is a working order the refs DO name, on another symbol: a
    # cross-symbol collision this cancel cannot prove its own, so it is
    # reported ``unidentified`` instead of resting silently while the
    # outcome reads complete - mirroring cTrader's cancel_orders_by_symbol
    # (#642).
    assert outcome.unidentified == ("order:o1",)
    assert outcome.complete is False


def test_cancel_orders_a_crypto_pair_spelling_is_the_same_symbol() -> None:
    """Alpaca lists crypto orders as ``BTC/USD`` while the store says
    ``BTCUSD``: that is the wanted symbol, not a cross-symbol collision
    (#642) - reporting it ``unidentified`` would block the stamp forever."""
    client = _FakeTradingClient(orders=[_FakeOrder("o1", "BTC/USD", "buy")])

    outcome = asyncio.run(_adapter(client).cancel_orders({"o1"}, symbol="BTCUSD"))

    assert outcome.unidentified == ()
    assert client.cancelled == ["o1"]


def test_cancel_orders_a_symbol_less_or_hyphenated_listing_is_the_same_symbol() -> None:
    """An order listed without a symbol, or as ``BTC-USD``, is the wanted
    symbol's - read through ``_book_symbol_matches`` like every other book
    reader - never a cross-symbol collision that blocks the sweep (#642)."""
    client = _FakeTradingClient(
        orders=[_FakeOrder("o1", "", "buy"), _FakeOrder("o2", "BTC-USD", "buy")]
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"o1", "o2"}, symbol="BTCUSD")
    )

    assert outcome.unidentified == ()
    assert sorted(client.cancelled) == ["o1", "o2"]


def test_cancel_orders_a_terminal_order_on_another_symbol_is_not_a_collision() -> None:
    """Only WORKING orders are listed: a filled order a ref names on another
    symbol never reaches the cross-symbol branch, so it cannot block the
    sweep forever (#642 review)."""
    client = _FakeTradingClient(orders=[])
    filled = _FakeOrder("o1", "MSFT", "buy", status="filled")
    client.history[filled.id] = filled

    outcome = asyncio.run(_adapter(client).cancel_orders({"o1"}, symbol="AAPL"))

    assert outcome.unidentified == ()
    assert outcome.complete is True


def test_cancel_orders_reports_a_cross_symbol_client_id_match_as_unidentified() -> None:
    """A ref matching only the clientOrderId of an order on another symbol is
    the same collision (#642)."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("o1", "MSFT", "buy"),
            _FakeOrder("o2", "MSFT", "buy"),  # no ref names it: not ours
        ]
    )
    client.orders[0].client_order_id = "sig-1"

    outcome = asyncio.run(_adapter(client).cancel_orders({"sig-1"}, symbol="AAPL"))

    assert client.cancelled == []
    assert outcome.unidentified == ("order:o1",)
    assert outcome.unmatched == ("sig-1",)
    assert outcome.complete is False


def test_cancel_orders_reports_only_refs_that_named_nothing_as_unmatched() -> None:
    """A row's refs carry its signal id AND its broker id; the order matched
    on one is cancelled, and only the ref naming no listed order is
    ``unmatched`` (#562, Opus bundle 129 B2)."""
    client = _FakeTradingClient(orders=[_FakeOrder("o1", "AAPL", "buy")])
    client.orders[0].client_order_id = "sig-1"

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"sig-1", "bo-stale", "o1"}, symbol="AAPL")
    )

    assert client.cancelled == ["o1"]
    assert outcome.completed == 1
    assert outcome.unmatched == ("bo-stale",)


def test_cancel_orders_reports_an_unsettled_cancel_as_pending_cancel(
    monkeypatch,
) -> None:
    """An accepted cancel still listed ``pending_cancel`` can still fill, so
    ``cancel_orders`` must not report it as a settled completion: it is
    ``pending_cancel`` and the outcome is outstanding (#562, Opus bundle 130
    C3)."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    client = _FakeTradingClient(
        orders=[_FakeOrder("entry-1", "AAPL", "buy")], cancel_settles=False
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
    )

    assert outcome.outstanding, outcome
    assert outcome.pending_cancel == ("entry-1",)


def test_cancel_orders_never_lists_nested_bracket_legs() -> None:
    """A bracket leg's id in the refs must not reach it: legs are position
    protection, listed only under their parent - never by the open-orders
    read this sweep uses."""
    leg = _FakeOrder(
        "leg-1", "AAPL", "sell", order_type="stop", order_class="bracket"
    )
    parent = _FakeOrder(
        "parent-1", "AAPL", "buy", order_class="bracket", legs=[leg]
    )
    client = _FakeTradingClient(orders=[parent])

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"leg-1"}, symbol="AAPL")
    )

    assert client.cancelled == []
    assert outcome.completed == 0


def test_cancel_orders_reports_a_refused_cancel_as_failed() -> None:
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("o1", "AAPL", "buy"),
            _FakeOrder("o2", "AAPL", "buy"),
        ]
    )

    def _cancel(order_id: str) -> None:
        client.cancelled.append(order_id)
        if order_id == "o1":
            raise RuntimeError("broker refused the cancel")
        # An accepted cancel settles: the order leaves the open listing and
        # stays readable by id as ``canceled``, which the post-cancel re-read
        # checks (#562 bundle 130 C3, bundle 131 D2).
        for order in client.orders:
            if order.id == order_id:
                order.status = "canceled"
                client.history[order.id] = order
        client.orders = [order for order in client.orders if order.id != order_id]

    client.cancel_order_by_id = _cancel

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"o1", "o2"}, symbol="AAPL")
    )

    assert client.cancelled == ["o1", "o2"]
    assert outcome.completed == 1
    assert len(outcome.failed) == 1 and outcome.failed[0].startswith("o1:")


def test_cancel_orders_matched_order_without_id_is_unidentified() -> None:
    client = _FakeTradingClient(orders=[])
    client.orders.append(
        SimpleNamespace(
            id=None, client_order_id="sig-x", symbol="AAPL", side="buy"
        )
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"sig-x"}, symbol="AAPL")
    )

    assert client.cancelled == []
    assert outcome.unidentified == ("order:'sig-x'",)


def _pending_bracket_parent(
    *,
    filled: float,
    qty: float = 135.0,
    client_order_id: str | None = None,
    side: str = "buy",
    stop_price: float = 144.89,
    stop_order_type: str = "stop",
    stop_limit_price: float | None = None,
    take_profit_price: float = 160.0,
) -> _FakeOrder:
    """A working pending LIMIT entry bracket as the open listing returns it."""
    leg_side = "sell" if side == "buy" else "buy"
    stop = _FakeOrder(
        f"sl-{uuid4().hex[:8]}",
        "",
        leg_side,
        order_type=stop_order_type,
        order_class="bracket",
        qty=qty,
        stop_price=stop_price,
        limit_price=stop_limit_price,
        status="held",
    )
    take_profit = _FakeOrder(
        f"tp-{uuid4().hex[:8]}",
        "",
        leg_side,
        order_type="limit",
        order_class="bracket",
        qty=qty,
        limit_price=take_profit_price,
        status="held",
    )
    return _FakeOrder(
        f"pend-{uuid4().hex[:8]}",
        "NVDA",
        side,
        order_type="limit",
        order_class="bracket",
        qty=qty,
        limit_price=150.0,
        status="new",
        legs=[take_profit, stop],
        filled_qty=filled,
        client_order_id=client_order_id or str(uuid4()),
    )


def test_cancel_orders_reprotects_partial_fill_as_oco() -> None:
    """A partially filled pending bracket parent cancelled by name leaves its
    filled shares naked: Alpaca cascades the parent cancel onto the legs, so
    the adapter re-places the same SL/TP as one ``oco`` for exactly the filled
    quantity, attributed to the entry signal like the legs were (#562)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert outcome.completed == 1
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert _type_text(request) == "limit"
    assert request.qty == pytest.approx(40.0)
    assert _side_text(request) == "sell"
    assert str(request.symbol) == "NVDA"
    assert request.take_profit.limit_price == pytest.approx(160.0)
    assert request.stop_loss.stop_price == pytest.approx(144.89)
    assert request.client_order_id == f"{entry_id}-reprotect"


def test_cancel_orders_reports_a_partially_filled_parent_as_executed() -> None:
    """A pending that partially filled before its cancel is acted on (its
    remainder cancelled, its fill re-protected) but it is NOT a fill-less
    retirement: its refs come back ``executed`` so the runner never frees its
    slot (#562, Opus bundle 131 D1). ``executed`` is neutral, like
    ``unmatched``: the sweep is still complete."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert outcome.completed == 1
    assert entry_id in outcome.executed
    assert outcome.outstanding is False


def test_cancel_orders_reports_an_accepted_cancel_that_filled_as_executed(
    monkeypatch,
) -> None:
    """Alpaca accepts the DELETE, then the order FILLS instead of cancelling.
    It leaves the open listing just like a cancelled one, so the settle
    re-read clears - the read by id shows ``filled``, and the ref is
    ``executed``, never a proven retirement (#562, Opus bundle 131 D2)."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    class _FillsInstead(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            self.cancelled.append(order_id)
            for order in list(self.orders):
                if order.id == order_id:
                    order.status = "filled"
                    order.filled_qty = 1.0
                    self.orders = [o for o in self.orders if o is not order]
                    self.history[order.id] = order

    client = _FillsInstead(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
    )

    assert outcome.executed == ("entry-1",), outcome
    retired = {"entry-1"} - set(outcome.unmatched) - set(outcome.executed)
    assert not retired


def test_cancel_orders_a_settled_cancel_is_not_executed(monkeypatch) -> None:
    """The ordinary case stays a proven retirement: the cancel settles
    ``canceled`` with nothing filled, so nothing is ``executed``."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    client = _FakeTradingClient(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
    )

    assert outcome.completed == 1
    assert outcome.executed == ()
    assert not outcome.outstanding


def test_cancel_orders_an_unreadable_settled_order_fails_closed(monkeypatch) -> None:
    """The order cleared the listing but cannot be read by id: whether it
    was cancelled or filled is unknown, so the outcome is outstanding
    (``failed`` with a ``verify:`` reason)."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    class _Unreadable(_FakeTradingClient):
        def get_order_by_id(self, order_id: str, request: object = None):
            raise RuntimeError("503")

    client = _Unreadable(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
    )

    assert outcome.outstanding
    assert any(item.startswith("verify:") for item in outcome.failed), outcome


def test_cancel_orders_partial_fill_reprotect_failure_alerts(
    monkeypatch, caplog
) -> None:
    """A failed re-protection is loud, never silent: the position is left for
    the flatten/kill-switch path and the cancel itself still completes."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        submit_error=RuntimeError("broker refused the oco"),
        faithful_leg_nesting=True,
    )

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert any(
        record.levelname == "CRITICAL" and "UNPROTECTED" in record.message
        for record in caplog.records
    )


def test_cancel_orders_unfilled_pending_cancel_places_nothing() -> None:
    """A pending entry that never filled protects no shares: its cancel must
    not place an order."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert outcome.completed == 1
    assert client.submitted == []


def test_cancel_orders_partial_fill_stuck_parent_alerts_and_places_nothing(
    monkeypatch, caplog
) -> None:
    """#562 pre-mortem / review blocker: a parent whose cancel never settles.

    Alpaca's cancel is asynchronous, so the re-protection OCO is sized from
    the parent's FINAL ``filled_qty`` after the cancel reads terminal. A
    parent that stays ``pending_cancel`` for the whole settle budget cannot
    be read, so no OCO is placed and a CRITICAL alert fires instead: guessing
    a size (smaller than the fill) would leave the difference silently
    naked. The alert is the operator's signal, and the
    ``canceled_stop_unproven`` maintenance scan is the backstop for the
    naked shares.
    """
    from live_runner import alpaca_adapter as module

    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    def _never_settles(order_id: str) -> _FakeOrder:
        return _FakeOrder(
            order_id,
            "NVDA",
            "buy",
            order_type="limit",
            order_class="bracket",
            qty=135.0,
            limit_price=150.0,
            status="pending_cancel",
            filled_qty=40.0,
            client_order_id=entry_id,
        )

    client.get_order_by_id = _never_settles  # type: ignore[method-assign]
    monkeypatch.setattr(module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    # The cancel itself is reported complete ...
    assert outcome.completed == 1
    # ... nothing is placed on an unreadable fill ...
    assert client.submitted == []
    # ... and the operator is told, loudly, exactly what could not be read.
    assert any(
        record.levelname == "CRITICAL"
        and "final fill could not be confirmed" in record.message
        for record in caplog.records
    )


def test_cancel_orders_partial_fill_without_position_places_nothing() -> None:
    """filled_qty > 0 but the broker reports no position (the fill was already
    closed out): there is nothing to protect, so nothing is placed."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent], positions=[], faithful_leg_nesting=True
    )

    outcome = asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert outcome.completed == 1
    assert client.submitted == []


# ─── #562 review round 4: cancel-settle sizing and mutation pins ──────────


class _FillsDuringCancelClient(_FakeTradingClient):
    """The remainder partly fills while the cancel request is in flight.

    Alpaca's cancel is asynchronous (``pending_cancel``) and the re-protection
    plan is read from the ``status=open`` listing BEFORE the cancel, so fills
    can land in between; the OCO must be sized from the parent's FINAL
    ``filled_qty`` once the cancel settles (#562 review).
    """

    def __init__(self, *, extra_fill: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.extra_fill = extra_fill

    def cancel_order_by_id(self, order_id: str) -> None:
        for order in self.orders:
            if order.id == order_id:
                order.filled_qty = float(order.filled_qty) + self.extra_fill
                for position in self.positions:
                    if position.symbol == order.symbol:
                        position.qty = float(position.qty) + self.extra_fill
        super().cancel_order_by_id(order_id)


def test_reprotect_covers_fills_that_land_during_the_cancel(caplog) -> None:
    """A partial fill that GROWS while the cancel is in flight must not leave
    the extra shares unprotected: the listing snapshot said 40, the settled
    parent says 100, and the OCO covers all 100."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FillsDuringCancelClient(
        extra_fill=60.0,
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    with caplog.at_level("WARNING"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert len(client.submitted) == 1
    assert client.submitted[0].qty == pytest.approx(100.0)


def test_refused_cancel_places_no_reprotection() -> None:
    """A cancel the broker refuses never reached a settled state, so no
    re-protection is sized from it; the bracket legs stay live instead."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _RefusingClient(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            raise RuntimeError("422 order is already filled")

    client = _RefusingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    outcome = asyncio.run(
        _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
    )
    assert outcome.completed == 0
    assert client.submitted == []


def test_reprotect_unreadable_final_fill_alerts_and_places_nothing(
    monkeypatch, caplog
) -> None:
    """The cancel settled but the parent's FINAL ``filled_qty`` cannot be
    read: sizing would be a guess, so nothing is placed and the gap is a
    CRITICAL alert (#562 review)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _UnreadableFillClient(_FakeTradingClient):
        def get_order_by_id(self, order_id: str, request: object = None):
            if order_id == parent.id and not getattr(request, "nested", False):
                return SimpleNamespace(
                    id=parent.id,
                    symbol="NVDA",
                    side="buy",
                    status="canceled",
                    filled_qty="not-a-number",
                )
            return super().get_order_by_id(order_id, request)

    client = _UnreadableFillClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "filled_qty" in record.getMessage()
        for record in caplog.records
    )


def test_reprotect_cancel_that_never_settles_alerts_and_places_nothing(
    monkeypatch, caplog
) -> None:
    """A cancel still ``pending_cancel`` after the settle budget proves
    nothing about the final fill: CRITICAL, no guessed size."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        cancel_settles=False,
        faithful_leg_nesting=True,
    )
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "unprotected" in record.getMessage()
        for record in caplog.records
    )


def test_reprotect_waits_for_bracket_legs_to_read_terminal(
    monkeypatch, caplog
) -> None:
    """The parent reading ``canceled`` is not enough: its bracket legs cancel
    asynchronously too, and a leg still able to work could still fill. The
    re-protection OCO is placed only once every leg reads terminal; legs
    that never settle inside the budget are a CRITICAL alert and nothing is
    placed (#562 review)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _ParentOnlyCancelClient(_FakeTradingClient):
        """The parent settles ``canceled`` but its legs never do."""

        def cancel_order_by_id(self, order_id: str) -> None:
            for order in self.orders:
                if order.id == order_id:
                    order.status = "canceled"
                    self.orders.remove(order)
                    self.history[order.id] = order
                    return
            super().cancel_order_by_id(order_id)

    client = _ParentOnlyCancelClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "bracket legs" in record.getMessage()
        for record in caplog.records
    )


#: Every Alpaca order status (alpaca-py ``OrderStatus``), fixed here so a
#: change to either status set in the adapter cannot shrink the test below.
_ALPACA_ORDER_STATUSES = frozenset(
    {
        "new",
        "partially_filled",
        "filled",
        "done_for_day",
        "canceled",
        "expired",
        "replaced",
        "pending_cancel",
        "pending_replace",
        "accepted",
        "pending_new",
        "accepted_for_bidding",
        "stopped",
        "rejected",
        "suspended",
        "calculated",
        "held",
    }
)


@pytest.mark.parametrize(
    "leg_status",
    sorted(_ALPACA_ORDER_STATUSES - alpaca_module._SWEEP_GONE_LEG_STATUSES),
)
def test_reprotect_does_not_treat_a_resumable_leg_as_gone(
    monkeypatch, caplog, leg_status: str
) -> None:
    """A bracket leg that reads ``done_for_day`` after the parent's cancel
    resumes with the next session, beside the re-protection OCO - two
    reducing stops over the same shares (#606's boundary). The leg check uses
    ``_SWEEP_GONE_LEG_STATUSES``, so it keeps waiting, alerts and places
    nothing (#562 review, Opus bundle 129 B3)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _LegsResumableClient(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            for order in self.orders:
                if order.id == order_id:
                    order.status = "canceled"
                    for leg in getattr(order, "legs", None) or []:
                        leg.status = leg_status
                    self.orders.remove(order)
                    self.history[order.id] = order
                    return
            super().cancel_order_by_id(order_id)

    client = _LegsResumableClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    with caplog.at_level("CRITICAL"):
        asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "bracket legs" in record.getMessage()
        for record in caplog.records
    )


def test_reprotect_flat_only_leg_reads_place_no_oco(monkeypatch, caplog) -> None:
    """#562 pin: when the settled parent's nested re-reads come back FLAT -
    no legs at all, e.g. a client or broker that cannot serve the nested
    shape - the leg check cannot prove the bracket legs are dead, so it
    fails closed exactly like legs that never read terminal: CRITICAL and
    NO OCO is placed on top of protection that may still be live."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _FlatOnlyLegsClient(_FakeTradingClient):
        """``get_order_by_id`` never nests: every re-read is leg-less."""

        def get_order_by_id(self, order_id: str, request: object = None):
            return _legless(super().get_order_by_id(order_id, request))

    client = _FlatOnlyLegsClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL"
        and "never read terminal" in record.getMessage()
        for record in caplog.records
    )


def test_reprotect_oco_rejected_on_submit_is_critical(caplog) -> None:
    """``submit_order`` answering a terminal ``rejected`` is a failed
    placement, not protection: the filled shares are UNPROTECTED and the
    alert is CRITICAL - for every caller of ``_place_exit_protection``,
    not only this path (#562 review)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _RejectingSubmitClient(_FakeTradingClient):
        def submit_order(self, order_data):
            self.submitted.append(order_data)
            return SimpleNamespace(
                id=str(uuid4()), symbol=str(order_data.symbol), status="rejected"
            )

    client = _RejectingSubmitClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert any(
        record.levelname == "CRITICAL" and "UNPROTECTED" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("parent_side", "position_qty"),
    [("buy", -40.0), ("sell", 40.0)],
    ids=["short_position", "long_position_sell_parent"],
)
def test_reprotect_skips_when_position_side_mismatches(
    parent_side: str, position_qty: float
) -> None:
    """The OCO is sized for the reducing side of the position the broker
    reports NOW: a flipped (short) or opposite-side position gets nothing -
    an OCO on the wrong side would open exposure, not protect it (#562)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(
        filled=40.0, client_order_id=entry_id, side=parent_side
    )
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", position_qty)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
    )

    assert outcome.completed == 1
    assert client.submitted == []


def test_reprotect_ignores_filled_non_entry_orders() -> None:
    """Only entry parents (``bracket``/``oto``/``mleg``) re-protect: a
    partially filled plain order's cancel must not sprout an OCO (#562)."""
    entry_id = str(uuid4())
    stop = _FakeOrder(
        f"sl-{uuid4().hex[:8]}",
        "",
        "sell",
        order_type="stop",
        order_class="simple",
        qty=135.0,
        stop_price=144.89,
        status="held",
    )
    take_profit = _FakeOrder(
        f"tp-{uuid4().hex[:8]}",
        "",
        "sell",
        order_type="limit",
        order_class="simple",
        qty=135.0,
        limit_price=160.0,
        status="held",
    )
    parent = _FakeOrder(
        f"pend-{uuid4().hex[:8]}",
        "NVDA",
        "buy",
        order_type="limit",
        order_class="simple",
        qty=135.0,
        limit_price=150.0,
        status="new",
        legs=[take_profit, stop],
        filled_qty=40.0,
        client_order_id=entry_id,
    )
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
    )

    assert outcome.completed == 1
    assert client.submitted == []


def test_reprotect_sub_share_fill_alerts_and_places_nothing(caplog) -> None:
    """A fill below one whole share cannot size an OCO/GTC leg: CRITICAL,
    nothing placed - the position may be unprotected and that is said."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.5, client_order_id=entry_id)
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 0.5)],
        faithful_leg_nesting=True,
    )

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL"
        and "the cancel's re-protection cannot be sized" in record.getMessage()
        for record in caplog.records
    )


def test_reprotect_ocho_is_capped_at_the_live_position() -> None:
    """The settled fill can exceed the position the broker reports now
    (shares closed while the cancel settled): the OCO is capped at the
    actual position quantity, never sized past it (#562 review)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _FillOutrunsPositionClient(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            for order in self.orders:
                if order.id == order_id:
                    order.filled_qty = 100.0
            super().cancel_order_by_id(order_id)

    client = _FillOutrunsPositionClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
    )

    assert outcome.completed == 1
    assert len(client.submitted) == 1
    assert client.submitted[0].qty == pytest.approx(40.0)


def test_reprotect_carries_a_stop_limit_leg() -> None:
    """A stop-LIMIT bracket leg re-protects as a stop-limit, not a plain
    stop: dropping the limit price would widen the trigger into a market
    order the original protection never was (#562 review)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(
        filled=40.0,
        client_order_id=entry_id,
        stop_order_type="stop_limit",
        stop_limit_price=145.5,
    )
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    outcome = asyncio.run(
        _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
    )

    assert outcome.completed == 1
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert request.stop_loss.stop_price == pytest.approx(144.89)
    assert request.stop_loss.limit_price == pytest.approx(145.5)


def test_reprotect_position_read_failure_is_critical_alert(caplog) -> None:
    """The broker position cannot be re-read after the cancel: the filled
    shares may be unprotected, so the alert is CRITICAL and nothing is
    placed on a guessed size (#562 review)."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)

    class _PositionsDownClient(_FakeTradingClient):
        def get_all_positions(self):
            raise RuntimeError("positions endpoint down")

    client = _PositionsDownClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    with caplog.at_level("CRITICAL"):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert outcome.completed == 1
    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL"
        and record.getMessage().startswith("ALERT:")
        and "could not re-read the position" in record.getMessage()
        for record in caplog.records
    )


def test_expired_parent_with_unreadable_filled_qty_still_heals(
    monkeypatch,
) -> None:
    """``_terminal_parent_has_fills`` fails CLOSED on an unreadable
    ``filled_qty``: a parent that cannot prove it filled nothing still
    counts as filled, so the expired leg heals rather than staying lost
    silently (#562 review)."""
    entry_id = str(uuid4())
    leg = _FakeOrder(
        f"sl-{uuid4().hex[:8]}",
        "",
        "sell",
        order_type="stop",
        order_class="bracket",
        qty=40.0,
        stop_price=144.89,
        status="expired",
    )
    parent = _FakeOrder(
        f"parent-{uuid4().hex[:8]}",
        "NVDA",
        "buy",
        order_type="limit",
        order_class="bracket",
        qty=40.0,
        limit_price=150.0,
        status="expired",
        legs=[leg],
        filled_qty="unreadable",
        client_order_id=entry_id,
    )
    client = _naked_position_client(parents=[parent], qty=40.0)
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=40.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    assert client.submitted[0].qty == pytest.approx(40.0)


def test_expired_partially_filled_pending_parent_heals_filled_qty(
    monkeypatch, caplog
):
    """An EXPIRED partially filled pending parent reaches the heal: its
    expired stop leg is ``lost`` and the replacement stop is sized at the
    filled quantity the ledger proves (#562 review)."""
    entry_id = str(uuid4())
    leg = _FakeOrder(
        f"sl-{uuid4().hex[:8]}", "", "sell", order_type="stop",
        order_class="bracket", qty=135.0, stop_price=144.89, status="expired",
    )
    parent = _FakeOrder(
        f"parent-{uuid4().hex[:8]}", "NVDA", "buy", order_type="limit",
        order_class="bracket", qty=135.0, limit_price=150.0, status="expired",
        legs=[leg], filled_qty=40.0, client_order_id=entry_id,
    )
    client = _naked_position_client(parents=[parent], qty=40.0)
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=40.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert request.qty == pytest.approx(40.0)
    assert request.stop_price == pytest.approx(144.89)
    assert _side_text(request) == "sell"


# ─── #350 review round 4: recovery task, coverage union, flatten fills ────


def test_recovery_logs_the_failing_symbols_own_signal_id(monkeypatch, caplog) -> None:
    """Two pending markers: a failure on one must name ITS signal id.

    ``_recover_exit_reprotections`` used to read ``signal_id`` from a stale
    loop variable - the LAST row of the pending list - so the CRITICAL alert
    for a failed symbol named another symbol's signal (#350 review).
    """
    rows = [
        _reprotect_row(
            {"side": "sell", "stop_price": 190.0},
            signal_id="sig-aapl",
            symbol="AAPL",
        ),
        _reprotect_row(
            {"side": "sell", "stop_price": 100.0},
            signal_id="sig-msft",
            symbol="MSFT",
        ),
    ]
    _patch_pending_reprotections(monkeypatch, rows)
    client = _FakeTradingClient(
        positions=[
            _FakePosition("AAPL", 5.0),
            _FakePosition("MSFT", 5.0),
        ]
    )
    adapter = _adapter(client)
    real = adapter._recover_exit_reprotection

    async def _boom(row):
        if row["symbol"] == "AAPL":
            raise RuntimeError("boom")
        return await real(row)

    monkeypatch.setattr(adapter, "_recover_exit_reprotection", _boom)

    with caplog.at_level("CRITICAL"):
        asyncio.run(adapter._recover_exit_reprotections())

    critical = [
        record
        for record in caplog.records
        if record.levelname == "CRITICAL"
        and "re-protection recovery failed" in record.message
    ]
    assert len(critical) == 1
    data = getattr(critical[0], "data", {})
    assert data.get("signal_id") == "sig-aapl"
    assert data.get("symbol") == "AAPL"


def test_covered_exit_protection_qty_counts_a_filled_brackets_legs_once() -> None:
    """TP leg top-level + held SL leg under the filled parent = N, not 2N.

    Paper shape (2026-11-24): the take-profit leg lists top-level in
    ``status=open`` with no ancestors, the stop leg is reachable only nested
    under the filled parent in ``status=all``. Before ``coverage_ids`` the
    two legs shared no cancel id and counted as two units - 20 covered
    shares for a 10-share position (#350 review, 2N double-count).
    """
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)

    async def _run():
        return await adapter._exit_protection_candidates(client, "AAPL", "sell")

    candidates = asyncio.run(_run())
    assert {c["order_id"] for c in candidates} == {"tp-1", "sl-1"}
    assert _covered_exit_protection_qty(candidates) == pytest.approx(10.0)


def test_a_working_limit_bracket_parent_is_not_exit_protection() -> None:
    """An entry-class parent WITH legs is never itself a candidate.

    Alpaca stamps bracket legs with the parent's class, so the class alone
    cannot separate parent from leg - the leg heuristic (``ancestors`` or
    ``not legs``) does. A parent carrying legs fails both and is skipped;
    only the market-type filter would have saved a leg-less pending entry.
    """
    adapter = _adapter(_FakeTradingClient())
    leg = _FakeOrder(
        id="leg-1",
        symbol="AAPL",
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=10.0,
        stop_price=190.0,
        status="held",
    )
    parent = _FakeOrder(
        id="parent-lim",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        order_class="bracket",
        qty=10.0,
        limit_price=210.0,
        status="new",
        legs=[leg],
    )
    found: dict = {}
    adapter._collect_exit_protection(
        parent, symbol="AAPL", side="sell", found=found
    )
    assert found == {}


def test_a_top_level_filled_bracket_leg_without_legs_is_a_candidate() -> None:
    """The TP leg of a filled bracket lists top-level with NO legs of its own.

    ``not legs`` is what marks it a leg: reached without ancestors it must
    still count as protection, or the exit would cancel nothing and the
    position would keep resting orders it cannot see (#350 review).
    """
    adapter = _adapter(_FakeTradingClient())
    tp = _FakeOrder(
        id="tp-top",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        order_class="bracket",
        qty=10.0,
        limit_price=210.0,
        status="new",
    )
    found: dict = {}
    adapter._collect_exit_protection(tp, symbol="AAPL", side="sell", found=found)
    assert "tp-top" in found


def test_a_leg_reached_through_ancestors_is_a_leg_even_with_own_legs() -> None:
    """An order reached via ``ancestors`` is a leg regardless of its own legs.

    Defensive nesting (an OCO leg that itself carries legs): ``is_leg`` must
    come from ``ancestors`` too, not only from ``not legs`` (#350 review).
    """
    adapter = _adapter(_FakeTradingClient())
    inner = _FakeOrder(
        id="inner-1",
        symbol="AAPL",
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=10.0,
        stop_price=180.0,
        status="held",
    )
    leg = _FakeOrder(
        id="leg-nested",
        symbol="AAPL",
        side="sell",
        order_type="stop",
        order_class="bracket",
        qty=10.0,
        stop_price=190.0,
        status="new",
        legs=[inner],
    )
    parent = _FakeOrder(
        id="oco-p",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        order_class="oco",
        qty=10.0,
        limit_price=210.0,
        status="new",
        legs=[leg],
    )
    found: dict = {}
    adapter._collect_exit_protection(
        parent, symbol="AAPL", side="sell", found=found
    )
    assert "leg-nested" in found


def test_flatten_fill_is_classified_not_flagged_unattributed(
    monkeypatch, caplog
) -> None:
    """A kill-switch flatten fill must not raise the unattributed ERROR.

    ``close_position`` orders carry a broker-generated client order id that
    names no signal; the adapter remembers the returned broker order id under
    ``_order_book_lock`` so the fill is classified as a flatten: the
    ``ledger_reconciliation_required`` audit row is still written (a flatten
    IS a reconciliation event) at WARNING, once per order (#350 review).
    """
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    adapter = _adapter(client)
    asyncio.run(adapter.close_all_positions())
    assert adapter._flatten_order_ids
    flatten_order_id = next(iter(adapter._flatten_order_ids))

    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    update = SimpleNamespace(
        event="fill",
        order=SimpleNamespace(
            id=flatten_order_id,
            client_order_id=str(uuid4()),
            status="filled",
            symbol="AAPL",
            order_type="market",
            filled_qty=10.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=10.0,
    )

    with caplog.at_level("WARNING"):
        asyncio.run(adapter._on_trade_update(update))

    assert flagged
    assert flagged[0]["cause"] == "alpaca_flatten_fill"
    assert flagged[0]["symbol"] == "AAPL"
    assert any(
        record.levelname == "WARNING" and "flatten fill" in record.message
        for record in caplog.records
    )
    assert not any(
        record.levelname == "ERROR" and "could not be attributed" in record.message
        for record in caplog.records
    )

    # A second fill event for the same flatten order does not re-flag.
    flagged.clear()
    with caplog.at_level("WARNING"):
        asyncio.run(adapter._on_trade_update(update))
    assert flagged == []


def test_flatten_fill_arriving_before_the_order_id_is_remembered(
    monkeypatch, caplog
) -> None:
    """The stream can deliver the flatten fill BEFORE ``close_position``
    returns the broker order id (#350 review).

    ``close_position`` runs in a worker thread; the fake emits the fill
    update from inside it - exactly the race the in-flight marker covers -
    so the fill reaches the unattributed branch with no remembered id. It
    must still classify as ``alpaca_flatten_fill`` at WARNING, never the
    ERROR unattributed alert.
    """
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    adapter = _adapter(client)

    def _close_position(symbol: str, close_options=None):
        # The broker accepts the close and the fill streams back before the
        # HTTP response returns the order id to remember.
        order_id = str(uuid4())
        update = SimpleNamespace(
            event="fill",
            order=SimpleNamespace(
                id=order_id,
                client_order_id=str(uuid4()),
                status="filled",
                symbol=symbol,
                side="sell",
                order_type="market",
                filled_qty=10.0,
            ),
            timestamp=datetime.now(timezone.utc),
            qty=10.0,
        )
        # Runs on the worker thread's own loop, like the trading stream's.
        asyncio.run(adapter._on_trade_update(update))
        client.positions = [
            position for position in client.positions if position.symbol != symbol
        ]
        return SimpleNamespace(id=order_id, symbol=symbol)

    client.close_position = _close_position  # type: ignore[method-assign]

    with caplog.at_level("WARNING"):
        outcome = asyncio.run(adapter.close_all_positions())

    assert outcome.complete
    assert flagged
    assert flagged[0]["cause"] == "alpaca_flatten_fill"
    assert flagged[0]["symbol"] == "AAPL"
    assert any(
        record.levelname == "WARNING" and "flatten fill" in record.message
        for record in caplog.records
    )
    assert not any(
        record.levelname == "ERROR" and "could not be attributed" in record.message
        for record in caplog.records
    )


def test_an_unknown_order_fill_still_flags_unattributed(monkeypatch, caplog) -> None:
    """Only remembered flatten ids are excused; anything else still alerts."""
    client = _FakeTradingClient(positions=[])
    adapter = _adapter(client)
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    order_id = str(uuid4())
    client_order_id = str(uuid4())
    update = SimpleNamespace(
        event="fill",
        order=SimpleNamespace(
            id=order_id,
            client_order_id=client_order_id,
            status="filled",
            symbol="AAPL",
            order_type="market",
            filled_qty=1.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=1.0,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))
        asyncio.run(adapter._on_trade_update(update))  # redelivery alerts once

    assert flagged
    assert flagged[0]["cause"] == "alpaca_foreign_order_fill"
    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and "fill for a signal not owned by this account" in record.message
    ]
    assert len(errors) == 1
    assert errors[0].data["broker_order_id"] == order_id
    assert errors[0].data["client_order_id"] == client_order_id
    assert errors[0].data["alert"] == "foreign_order_fill_not_booked"


def test_a_flatten_flagged_order_does_not_reflag_as_foreign(
    monkeypatch, caplog
) -> None:
    """#429 pre-mortem: the reconciliation flag sets share one once-per-order guard.

    A flatten fill flagged first must not be re-flagged ERROR foreign when a
    redelivery arrives after the remembered broker order id is gone.
    """
    adapter = _adapter(_FakeTradingClient(positions=[]))
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    order_id = str(uuid4())
    update = _unknown_uuid_fill("AAPL", side="sell", order_type="market")
    update.order.id = order_id

    adapter._flatten_order_ids[order_id] = None
    with caplog.at_level("WARNING"):
        asyncio.run(adapter._on_trade_update(update))
    assert [flag["cause"] for flag in flagged] == ["alpaca_flatten_fill"]

    adapter._flatten_order_ids.pop(order_id, None)
    with caplog.at_level("WARNING"):
        asyncio.run(adapter._on_trade_update(update))

    assert [flag["cause"] for flag in flagged] == ["alpaca_flatten_fill"]
    assert not any(
        record.levelname == "ERROR"
        and "fill for a signal not owned by this account" in record.getMessage()
        for record in caplog.records
    )


def test_a_foreign_flagged_order_does_not_reflag_as_flatten(
    monkeypatch, caplog
) -> None:
    """The same once-per-order guard must hold in the other direction."""
    adapter = _adapter(_FakeTradingClient(positions=[]))
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    order_id = str(uuid4())
    update = _unknown_uuid_fill("AAPL", side="sell", order_type="market")
    update.order.id = order_id

    with caplog.at_level("WARNING"):
        asyncio.run(adapter._on_trade_update(update))
    assert [flag["cause"] for flag in flagged] == ["alpaca_foreign_order_fill"]

    adapter._flatten_order_ids[order_id] = None
    with caplog.at_level("WARNING"):
        asyncio.run(adapter._on_trade_update(update))

    assert [flag["cause"] for flag in flagged] == ["alpaca_foreign_order_fill"]
    assert not any(
        "flatten fill" in record.getMessage() for record in caplog.records
    )


def test_another_accounts_signal_fill_is_not_absorbed_by_the_flatten_marker(
    monkeypatch, caplog
) -> None:
    """#429 pre-mortem: the flatten marker may only classify fills that name NO
    signal; a client order id that exists on ANOTHER account is foreign even
    when the marker's symbol/side match."""
    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acc-1"
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    monkeypatch.setattr(
        alpaca_module, "get_live_signal_account_id", lambda _sid: "other-account"
    )
    adapter._flatten_in_flight["AAPL"] = (time.monotonic(), "sell")
    update = _unknown_uuid_fill("AAPL", side="sell", order_type="market")

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))

    assert [flag["cause"] for flag in flagged] == ["alpaca_foreign_order_fill"]
    assert any(
        record.levelname == "ERROR"
        and "fill for a signal not owned by this account" in record.getMessage()
        for record in caplog.records
    )
    assert not any("flatten fill" in record.getMessage() for record in caplog.records)


def test_recovery_task_holds_account_lock_then_book_lock(monkeypatch) -> None:
    """The connect-time replay takes the account lock BEFORE the book lock.

    Lock order is fixed everywhere an Alpaca order is placed: account
    order-placement lock, then ``_order_book_lock`` (#362). The recovery
    task must hold both while it replays markers (#350 review).
    """
    from live_runner.account_order_lock import account_order_lock

    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acct-recovery"
    seen: dict[str, bool] = {}

    async def _spy(self) -> None:
        seen["account_locked"] = account_order_lock("acct-recovery").locked()
        seen["book_locked"] = self._order_book_lock().locked()

    monkeypatch.setattr(
        AlpacaLiveAdapter, "_recover_exit_reprotections", _spy
    )
    asyncio.run(adapter._run_exit_reprotection_recovery())
    assert seen == {"account_locked": True, "book_locked": True}


def test_recovery_takes_the_account_lock_before_the_book_lock(monkeypatch) -> None:
    """Lock ORDER is pinned: account lock first, ``_order_book_lock`` second.

    The daemon's exit path holds the account lock and then takes the book
    lock inside ``_submit_exit_releasing_protection``; a recovery that took
    them in the opposite order would deadlock against it - the recovery
    would hold the book lock while waiting up to 120 s for the account
    lock, and the daemon would hold the account lock while waiting on the
    book lock with no timeout (#350 review).
    """
    from live_runner.account_order_lock import account_order_lock

    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acct-order-pin"
    ran: list[str] = []

    async def _spy(self) -> None:
        ran.append("replayed")

    monkeypatch.setattr(
        AlpacaLiveAdapter, "_recover_exit_reprotections", _spy
    )

    async def _run() -> None:
        async with account_order_lock("acct-order-pin"):
            task = asyncio.create_task(
                adapter._run_exit_reprotection_recovery()
            )
            # Let the task start and block on the account lock.
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
            # Still waiting for the ACCOUNT lock: the book lock must NOT be
            # held yet - holding it here is exactly the swapped-order
            # deadlock.
            assert not adapter._order_book_lock().locked()
        await asyncio.wait_for(task, 2)
        assert ran == ["replayed"]

    asyncio.run(_run())


def test_recovery_retries_when_the_account_lock_times_out(monkeypatch) -> None:
    """A lock wait that times out is retried, not left for the next connect.

    ``AccountOrderLockTimeoutError`` (120 s default) used to be swallowed by
    the generic handler: markers stayed pending possibly for days. The task
    now retries a bounded number of times, so a lock that frees up inside
    the retry window still replays (#350 review).
    """
    import live_runner.account_order_lock as lock_module
    from live_runner.account_order_lock import account_order_lock

    monkeypatch.setattr(
        lock_module, "ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS", 0.05
    )
    monkeypatch.setattr(alpaca_module, "_RECOVERY_LOCK_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(alpaca_module, "_RECOVERY_LOCK_ATTEMPTS", 50)

    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acct-lock-retry"
    ran: list[str] = []

    async def _spy(self) -> None:
        ran.append("replayed")

    monkeypatch.setattr(
        AlpacaLiveAdapter, "_recover_exit_reprotections", _spy
    )

    async def _run() -> None:
        async with account_order_lock("acct-lock-retry"):
            task = asyncio.create_task(
                adapter._run_exit_reprotection_recovery()
            )
            # Several attempts time out while the lock is held.
            await asyncio.sleep(0.2)
            assert ran == []
        await asyncio.wait_for(task, 2)
        assert ran == ["replayed"]

    asyncio.run(_run())


def test_recovery_gives_up_after_bounded_lock_retries(
    monkeypatch, caplog
) -> None:
    """Exhausted retries alert and stop - markers wait for the next connect."""
    import live_runner.account_order_lock as lock_module
    from live_runner.account_order_lock import account_order_lock

    monkeypatch.setattr(
        lock_module, "ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS", 0.02
    )
    monkeypatch.setattr(alpaca_module, "_RECOVERY_LOCK_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(alpaca_module, "_RECOVERY_LOCK_ATTEMPTS", 2)

    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acct-lock-giveup"
    ran: list[str] = []

    async def _spy(self) -> None:
        ran.append("replayed")

    monkeypatch.setattr(
        AlpacaLiveAdapter, "_recover_exit_reprotections", _spy
    )

    async def _run() -> None:
        async with account_order_lock("acct-lock-giveup"):
            task = asyncio.create_task(
                adapter._run_exit_reprotection_recovery()
            )
            await asyncio.wait_for(task, 2)

    with caplog.at_level("ERROR"):
        asyncio.run(_run())

    assert ran == []
    assert any(
        record.levelname == "ERROR"
        and "until the next connect" in record.message
        for record in caplog.records
    )


def test_connect_inside_both_locks_does_not_deadlock(monkeypatch) -> None:
    """``connect`` may run inside the account lock AND ``_order_book_lock``.

    The daemon's submit section and ``cancel_orders`` both call ``connect``
    while holding those locks; the marker replay must therefore be a
    separate task that takes the locks itself once they are free - never
    inline on the connect path (#350 review, maintainer decision).
    """
    from live_runner.account_order_lock import account_order_placement

    client = _FakeTradingClient(positions=[])
    adapter = _adapter(client)
    adapter.account_id = "acct-connect"

    async def _noop_reconcile(self, **kwargs) -> None:
        return None

    # connect() rebuilds real alpaca clients; stub the account read and the
    # reconcile pass, then swap the fake client back in before the replay.
    monkeypatch.setattr(
        AlpacaLiveAdapter, "reconcile_executions", _noop_reconcile
    )
    monkeypatch.setattr(
        "alpaca.trading.client.TradingClient.get_account",
        lambda self: SimpleNamespace(),
    )

    async def _run() -> None:
        async with account_order_placement("acct-connect"):
            async with adapter._order_book_lock():
                await adapter.connect()
                # connect returned while holding both locks: no deadlock,
                # and the replay is queued, not running inline.
                task = adapter._exit_reprotection_recovery_task
                assert task is not None
                assert not task.done()
                adapter._trading_client = client
        await task

    asyncio.run(_run())


def test_disconnect_cancels_a_pending_recovery_task() -> None:
    """A queued/running replay task is cancelled AND awaited on disconnect.

    The assertion keeps a reference to the hang task itself: reading the
    adapter attribute afterwards always sees ``None`` (disconnect clears it
    first), which made the old ``task is None or ...`` check vacuous - with
    ``task.cancel()`` removed the test still passed after a 60 s hang
    (#350 review).
    """
    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acct-disc"

    async def _hang() -> None:
        await asyncio.sleep(60)

    async def _run() -> None:
        hang = asyncio.create_task(_hang())
        adapter._exit_reprotection_recovery_task = hang
        # Bounded: without the cancel+await the hang would stall disconnect
        # for its full 60 s (well past the suite's patience here).
        await asyncio.wait_for(adapter.disconnect(), 2)
        assert hang.cancelled()
        assert adapter._exit_reprotection_recovery_task is None

    asyncio.run(_run())


def test_superseded_markers_are_not_cleared_while_the_newest_stays_pending(
    monkeypatch,
) -> None:
    """A pending newest marker keeps its symbol's older markers (#350 W12).

    The superseded clear used to run after ANY non-raising replay; it must
    run only on a "resolved" verdict - a marker whose exit order is still
    working stays pending and its superseded siblings stay as history.
    """
    rows = [
        _reprotect_row(
            {"side": "sell", "stop_price": 190.0},
            signal_id="sig-aapl",
            symbol="AAPL",
            broker_order_id="exit-working",
        )
    ]
    _patch_pending_reprotections(monkeypatch, rows)
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-working",
                symbol="AAPL",
                side="sell",
                order_type="limit",
                qty=4.0,
                status="new",
            )
        ],
        positions=[_FakePosition("AAPL", 5.0)],
    )
    adapter = _adapter(client)
    superseded_calls: list[tuple] = []
    monkeypatch.setattr(
        alpaca_module,
        "clear_superseded_exit_reprotection_markers",
        lambda *args, **kwargs: superseded_calls.append((args, kwargs)) or 0,
    )
    # The metadata re-read must not be what saves the markers: return a dict
    # WITHOUT the marker so only the verdict gate can prevent the clear.
    monkeypatch.setattr(
        alpaca_module, "get_live_signal_metadata", lambda sid: {}
    )

    asyncio.run(adapter._recover_exit_reprotections())

    assert superseded_calls == []


def test_marker_survives_when_re_read_shows_a_short_fill(monkeypatch) -> None:
    """``filled`` but ``filled_qty < exit_qty`` keeps the marker (#350 W2)."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-short",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="filled",
                filled_qty=2.0,
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    order = client.orders[0]
    plan = {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0}

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client, order, plan, signal_id="sig-1"
        )
    )

    assert cleared == []


def test_marker_survives_when_re_read_shows_a_working_order(monkeypatch) -> None:
    """A still-working re-read keeps the marker even at full ``filled_qty`` (#350 W3).

    ``pending_replace`` is NOT terminal, so the terminal-status guard alone
    must keep the marker: with ``filled_qty == exit_qty`` the under-fill
    guard passes, and removing the terminal check is what this test kills.
    The re-read sleeps between attempts are injected away - this test is
    about the verdict, not the wait (#350 N3).
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-live",
                symbol="AAPL",
                side="sell",
                order_type="limit",
                qty=4.0,
                status="pending_replace",
                filled_qty=4.0,
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    order = client.orders[0]
    plan = {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0}

    async def _no_sleep(_seconds: float) -> None:
        return None

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client, order, plan, signal_id="sig-1", sleep=_no_sleep
        )
    )

    assert cleared == []


def test_marker_clears_when_re_read_shows_terminal_full_fill(monkeypatch) -> None:
    """Positive control for the two guards above: proven full fill spends it."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-full",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="filled",
                filled_qty=4.0,
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    order = client.orders[0]
    plan = {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0}

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client, order, plan, signal_id="sig-1"
        )
    )

    assert cleared == ["sig-1"]


def test_marker_survives_when_flat_book_still_has_a_working_order(
    monkeypatch,
) -> None:
    """A full exit does not spend the marker over a working book (#367 review).

    The plan is the real full-exit shape (``reprotect_qty`` 0.0) and the
    re-read proves a terminal full fill on a flat book - but a reducing-side
    order still works on the symbol. A full-exit plan accounts for no
    protection, so that order is not the plan's to ignore: if it fires it
    opens the opposite position with the marker already spent. The replay
    path keeps the marker in exactly this state, so the immediate clear
    must too.
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-full",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="filled",
                filled_qty=4.0,
            ),
            _FakeOrder(
                id="stray-sell",
                symbol="AAPL",
                side="sell",
                order_type="limit",
                qty=4.0,
                limit_price=195.0,
                status="new",
            ),
        ],
        positions=[],
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    order = client.orders[0]
    plan = {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0}

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client, order, plan, signal_id="sig-1"
        )
    )

    assert cleared == []


# ─── #350 bundle-82 finish: in-flight guards, crypto key, scan bound ────


def _unknown_uuid_fill(
    symbol: str, *, side: str, order_type: str
) -> SimpleNamespace:
    """A fill whose client order id is a UUID naming no persisted signal."""
    return SimpleNamespace(
        event="fill",
        order=SimpleNamespace(
            id=str(uuid4()),
            client_order_id=str(uuid4()),
            status="filled",
            symbol=symbol,
            side=side,
            order_type=order_type,
            filled_qty=1.0,
        ),
        timestamp=datetime.now(timezone.utc),
        qty=1.0,
    )


def _assert_unattributed_fill(
    monkeypatch, caplog, adapter: AlpacaLiveAdapter, update: SimpleNamespace
) -> None:
    """The fill must raise the unattributed ERROR, not a flatten WARNING."""
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    with caplog.at_level("ERROR"):
        asyncio.run(adapter._on_trade_update(update))
    assert flagged
    assert flagged[0]["cause"] == "alpaca_foreign_order_fill"
    assert any(
        record.levelname == "ERROR"
        and "fill for a signal not owned by this account" in record.message
        for record in caplog.records
    )


def test_in_flight_match_rejects_a_fill_on_the_wrong_side(
    monkeypatch, caplog
) -> None:
    """A foreign BUY during a long flatten's window is not the flatten's fill.

    The marker records the reducing side (``sell`` for a long position); a
    ``buy`` market fill - an operator's manual order, a lost-registration
    entry - must keep the unattributed ERROR severity (#350 S1).
    """
    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter._flatten_in_flight["AAPL"] = (time.monotonic(), "sell")

    _assert_unattributed_fill(
        monkeypatch,
        caplog,
        adapter,
        _unknown_uuid_fill("AAPL", side="buy", order_type="market"),
    )


def test_in_flight_match_rejects_a_non_market_fill(
    monkeypatch, caplog
) -> None:
    """A resting ``stop`` fill during the window is not the flatten's fill.

    ``close_position`` only ever submits market orders; a same-side stop
    fill is somebody else's order and keeps the unattributed ERROR (#350 S1).
    """
    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter._flatten_in_flight["AAPL"] = (time.monotonic(), "sell")

    _assert_unattributed_fill(
        monkeypatch,
        caplog,
        adapter,
        _unknown_uuid_fill("AAPL", side="sell", order_type="stop"),
    )


def test_in_flight_match_rejects_a_fill_past_the_ttl(
    monkeypatch, caplog
) -> None:
    """A marker older than the TTL no longer lends attribution (#350 S1).

    The window exists only to cover the submit/remember race; a same-symbol
    market fill long after it is unrelated and must stay an ERROR.
    """
    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter._flatten_in_flight["AAPL"] = (
        time.monotonic() - alpaca_module._FLATTEN_IN_FLIGHT_TTL_SECONDS - 1.0,
        "sell",
    )

    _assert_unattributed_fill(
        monkeypatch,
        caplog,
        adapter,
        _unknown_uuid_fill("AAPL", side="sell", order_type="market"),
    )
    # The stale marker is spent by the lookup, not left to match again.
    assert "AAPL" not in adapter._flatten_in_flight


def test_flatten_in_flight_marker_matches_across_crypto_symbol_forms(
    monkeypatch, caplog
) -> None:
    """``BTCUSD`` (position) and ``BTC/USD`` (order) name the same flatten.

    The marker is written under the position symbol but looked up under the
    order symbol; without canonicalisation a crypto flatten fill missed the
    marker and raised the unattributed ERROR (#350 N1).
    """
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )
    adapter = _adapter(_FakeTradingClient(positions=[]))
    # Written exactly the way ``close_all_positions`` writes it: keyed by
    # the position symbol through the canonicalising helper.
    adapter._flatten_in_flight[alpaca_module._flatten_marker_key("BTCUSD")] = (
        time.monotonic(),
        "sell",
    )

    with caplog.at_level("WARNING"):
        asyncio.run(
            adapter._on_trade_update(
                _unknown_uuid_fill("BTC/USD", side="sell", order_type="market")
            )
        )

    assert flagged
    assert flagged[0]["cause"] == "alpaca_flatten_fill"
    assert flagged[0]["symbol"] == "BTC/USD"
    assert not any(
        record.levelname == "ERROR" and "could not be attributed" in record.message
        for record in caplog.records
    )


def test_disconnect_does_not_self_await_the_recovery_task() -> None:
    """``connect`` failing inside the recovery task runs ``disconnect`` on it.

    ``_exit_reprotection_recovery_task`` can point at the CURRENT task; the
    self-await guard must return early instead of ``task.cancel()`` +
    ``await task`` raising ``RuntimeError``/``CancelledError`` (#350 S3).
    """
    adapter = _adapter(_FakeTradingClient(positions=[]))
    adapter.account_id = "acct-self-await"

    async def _run() -> None:
        me = asyncio.current_task()
        adapter._exit_reprotection_recovery_task = me
        await adapter._cancel_exit_reprotection_recovery()
        assert adapter._exit_reprotection_recovery_task is None
        assert me is not None
        assert not me.cancelling()
        assert not me.cancelled()

    asyncio.run(_run())


def test_held_leg_scan_after_is_unbounded_when_a_symbol_has_no_bound(
    monkeypatch,
) -> None:
    """A symbol with neither bound leaves the whole scan unbounded (#350 N2).

    AAA's open-lot bound must not narrow the window for BBB: with no open
    lot and no signal, BBB's held legs could be arbitrarily old, so
    ``after`` stays ``None`` - the page cap is the only backstop.
    """
    t_lot = datetime(2026, 2, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_open_lot_entry_timestamp",
        lambda account_id, symbols: t_lot if "AAA" in symbols else None,
    )
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_signal_timestamp",
        lambda account_id, symbols: None,
    )
    adapter = _adapter(_FakeTradingClient())
    adapter.account_id = "acct-unbounded"

    # Positive control: a fully bounded symbol still gets min - margin.
    assert asyncio.run(adapter._held_leg_scan_after({"AAA"})) == (
        t_lot - timedelta(minutes=5)
    )
    # BBB has no bound at all: the scan is unbounded, not AAA's window.
    assert asyncio.run(adapter._held_leg_scan_after({"AAA", "BBB"})) is None
    # ``None`` symbols is the account-wide orphan sweep: unbounded by design.
    assert asyncio.run(adapter._held_leg_scan_after(None)) is None

    client = _FakeTradingClient(orders=[])
    asyncio.run(
        adapter._list_filled_parents_with_held_legs(client, {"AAA", "BBB"})
    )
    assert client.last_order_filter.after is None


# ─── #350 bundle-84 review: money-path refusal guards pinned (B1) ────────────
#
# Each test below fails when its guard is removed: the guards are the only
# thing stopping a wrong-level or naked re-protection on a live account, so a
# silent deletion must turn a test red.


def test_partial_exit_refuses_ambiguous_tp_levels(monkeypatch) -> None:
    """Two working take-profit prices: which tranche the exit hits is
    unknowable, so the partial exit refuses before any broker write (#350 M2).
    """
    orders = _filled_bracket()
    orders.append(
        _FakeOrder(
            id="tp-2",
            symbol="AAPL",
            side="sell",
            order_type="limit",
            qty=5.0,
            limit_price=215.0,
            status="new",
        )
    )
    client = _FakeTradingClient(
        orders=orders,
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])

    submission = adapter.submit_order(_partial_signal(4.0), qty=4.0)
    with pytest.raises(ValueError, match="ambiguous take_profit") as raised:
        asyncio.run(submission)

    assert "ambiguous take_profit levels" in str(raised.value)
    assert client.cancelled == []
    assert client.submitted == []
    assert is_order_not_submitted(raised.value) is True


def test_partial_exit_refuses_unreadable_levels(monkeypatch) -> None:
    """A protection leg whose price cannot be read refuses the exit (#350 M3).

    Re-placing at a ``None`` level would submit a protection order with no
    price at all; the refusal fires before any cancel or submit.
    """
    orders = _filled_bracket()
    orders.append(
        _FakeOrder(
            id="sl-2",
            symbol="AAPL",
            side="sell",
            order_type="stop",
            qty=5.0,
            stop_price=None,
            status="new",
        )
    )
    client = _FakeTradingClient(
        orders=orders,
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])

    submission = adapter.submit_order(_partial_signal(4.0), qty=4.0)
    with pytest.raises(ValueError, match="unreadable") as raised:
        asyncio.run(submission)

    assert "stop_loss level unreadable" in str(raised.value)
    assert client.cancelled == []
    assert client.submitted == []
    assert is_order_not_submitted(raised.value) is True


def _underfilled_exit_client() -> _FakeTradingClient:
    """Position 10, OCO protecting 6, terminal exit order ``exit-1``: 4 naked."""
    return _FakeTradingClient(
        orders=[
            _working_oco(qty=6.0),
            _FakeOrder(
                id="exit-1",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="expired",
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )


def test_recovery_tops_up_refuses_per_candidate_recorded_levels(
    monkeypatch, caplog
) -> None:
    """Under-filled exit + marker that recorded protection per candidate.

    The top-up cannot pick which recorded tranche to re-place, so it alerts
    and keeps the marker pending rather than guessing a level (#350 M11).
    """
    client = _underfilled_exit_client()
    adapter = _adapter(client)
    row = _reprotect_row(
        {
            "side": "sell",
            "protection": [
                {
                    "kind": "stop",
                    "order_type": "stop",
                    "stop_price": 190.0,
                    "limit_price": None,
                    "qty": 6.0,
                },
                {
                    "kind": "tp",
                    "order_type": "limit",
                    "stop_price": None,
                    "limit_price": 210.0,
                    "qty": 6.0,
                },
            ],
        },
        broker_order_id="exit-1",
    )
    cleared = _patch_marker_clears(monkeypatch)

    with caplog.at_level("ERROR"):
        verdict = asyncio.run(adapter._recover_exit_reprotection(row))

    assert verdict == "pending"
    assert client.submitted == []
    assert client.cancelled == []
    assert cleared == []
    assert any(
        "per-candidate" in record.message for record in caplog.records
    )


def test_recovery_tops_up_clears_a_marker_that_recorded_no_levels(
    monkeypatch, caplog
) -> None:
    """Under-filled exit + marker with no recorded levels at all.

    There is nothing the top-up could place, so it alerts and spends the
    marker as ``unverified`` instead of leaving it to pile up (#350 M12).
    """
    client = _underfilled_exit_client()
    adapter = _adapter(client)
    row = _reprotect_row({"side": "sell"}, broker_order_id="exit-1")
    cleared = _patch_marker_clears(monkeypatch)

    with caplog.at_level("ERROR"):
        verdict = asyncio.run(adapter._recover_exit_reprotection(row))

    assert verdict == "unverified"
    assert client.submitted == []
    assert client.cancelled == []
    assert cleared == ["sig-1"]
    assert any(
        "recorded no levels" in record.message for record in caplog.records
    )


def test_recovery_keeps_marker_and_places_nothing_on_an_unreadable_qty(
    monkeypatch, caplog
) -> None:
    """One OCO leg whose qty cannot be read: coverage is unmeasurable.

    ``_covered_exit_protection_qty`` counts an unreadable qty as 0, which
    inflates ``uncovered`` and would top up protection on shares already
    covered - over-protection, the opposite of fail-closed. Recovery must
    alert, keep the marker pending and place nothing (#350 S2).
    """
    oco = _working_oco(qty=6.0)
    oco.legs[0].qty = "unreadable"
    client = _FakeTradingClient(
        orders=[
            oco,
            _FakeOrder(
                id="exit-1",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="expired",
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    row = _reprotect_row(
        {"side": "sell", "stop_price": 190.0, "take_profit_price": 210.0},
        broker_order_id="exit-1",
    )
    cleared = _patch_marker_clears(monkeypatch)

    with caplog.at_level("ERROR"):
        verdict = asyncio.run(adapter._recover_exit_reprotection(row))

    assert verdict == "pending"
    assert cleared == []
    assert client.submitted == []
    assert client.cancelled == []
    assert any(
        "quantity is unreadable" in record.message for record in caplog.records
    )


def test_recovery_clears_an_unusable_marker(monkeypatch, caplog) -> None:
    """A marker with an empty symbol or an unknown side can never be replayed.

    Both halves of the guard end ``unverified``: the empty symbol would
    otherwise read as "position flat" (``resolved``) and spend superseded
    markers on a record that proved nothing, and the bad side must alert as
    unusable rather than as a side mismatch - on a FLAT position in
    particular, where without the side check the marker would be recorded
    ``resolved`` (#350 M14/S1).
    """
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)

    verdict = asyncio.run(
        adapter._recover_exit_reprotection(_reprotect_row({"side": "sell"}, symbol=""))
    )
    assert verdict == "unverified"

    # Flat position + bad side: the side-mismatch path needs a live position
    # on the other side, so with the side half of the guard deleted this
    # marker falls through to "position flat" and reads ``resolved``. caplog
    # is cleared first so the "unusable" assertion below can only come from
    # THIS call, not the empty-symbol call above.
    flat_adapter = _adapter(_FakeTradingClient(positions=[]))
    with caplog.at_level("ERROR"):
        caplog.clear()
        verdict = asyncio.run(
            flat_adapter._recover_exit_reprotection(
                _reprotect_row({"side": "hold", "stop_price": 190.0})
            )
        )
    assert verdict == "unverified"

    assert cleared == ["sig-1", "sig-1"]
    assert client.submitted == []
    assert client.cancelled == []
    assert any("unusable" in record.message for record in caplog.records)


def test_recovery_clears_recorded_protection_with_no_recognisable_kind(
    monkeypatch, caplog
) -> None:
    """Recorded candidates whose ``kind`` is neither ``stop`` nor ``tp``.

    No kind means coverage can be neither verified nor rebuilt, so the
    marker is cleared ``unverified`` - NOT ``resolved``, which would spend
    the symbol's superseded markers on a check that never ran (#350 M17).
    """
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    row = _reprotect_row(
        {
            "side": "sell",
            "protection": [
                {
                    "kind": "mleg",
                    "order_type": "mleg",
                    "stop_price": None,
                    "limit_price": None,
                    "qty": 6.0,
                }
            ],
        }
    )

    with caplog.at_level("ERROR"):
        verdict = asyncio.run(adapter._recover_exit_reprotection(row))

    assert verdict == "unverified"
    assert cleared == ["sig-1"]
    assert client.submitted == []
    assert client.cancelled == []
    assert any(
        "no recognisable kind" in record.message for record in caplog.records
    )


def test_recovery_clears_marker_with_no_levels_and_no_working_protection(
    monkeypatch,
) -> None:
    """No recorded levels AND no working protection: ``unverified``, not
    ``resolved``.

    Both branches clear the marker, so only the verdict tells them apart -
    ``resolved`` would also spend the symbol's superseded markers on a
    coverage check that never ran (#350 M18).
    """
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    row = _reprotect_row({"side": "sell"})

    verdict = asyncio.run(adapter._recover_exit_reprotection(row))

    assert verdict == "unverified"
    assert cleared == ["sig-1"]
    assert client.submitted == []
    assert client.cancelled == []


# ─── #350 bundle-84 review: bounded marker re-read (S-A) ─────────────────────


def _exit_reread_client(reads: list[_FakeOrder]) -> _FakeTradingClient:
    """A client whose ``get_order_by_id`` walks ``reads`` in order."""
    client = _FakeTradingClient(positions=[])
    queue = list(reads)

    def _get(order_id: str):
        if not queue:
            return reads[-1]
        return queue.pop(0)

    client.get_order_by_id = _get  # type: ignore[method-assign]
    return client


def _reread_order(status: str, *, filled_qty: float = 0.0) -> _FakeOrder:
    return _FakeOrder(
        id="exit-1",
        symbol="AAPL",
        side="sell",
        order_type="market",
        qty=4.0,
        status=status,
        filled_qty=filled_qty,
    )


def test_marker_clear_retries_the_exit_read_until_terminal(monkeypatch) -> None:
    """First re-read ``new``, second ``filled``: the marker is spent (#350 S-A).

    A market exit is usually still working on the first read right after the
    re-place; the bounded retry is what lets the proven full fill clear the
    marker instead of stranding it until the next connect.
    """
    client = _exit_reread_client(
        [_reread_order("new"), _reread_order("filled", filled_qty=4.0)]
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client,
            _reread_order("new"),
            {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0},
            signal_id="sig-1",
            sleep=_sleep,
        )
    )

    assert cleared == ["sig-1"]
    assert sleeps == [0.5]


def test_marker_stays_when_the_exit_never_reads_terminal(monkeypatch) -> None:
    """Three non-terminal reads: the marker stays, and the loop stops at the
    bound - it does not poll forever under the account order lock (#350 S-A).

    The bound itself is pinned, not the constants read back: at most 3 reads
    and a total sleep budget of 1.5 s, so raising the attempts or the
    interval fails here (#350 N1).
    """
    reads: list[str] = []
    client = _FakeTradingClient(positions=[])

    def _get(order_id: str):
        reads.append(order_id)
        return _reread_order("new")

    client.get_order_by_id = _get  # type: ignore[method-assign]
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client,
            _reread_order("new"),
            {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0},
            signal_id="sig-1",
            sleep=_sleep,
        )
    )

    assert cleared == []
    assert reads == ["exit-1"] * 3
    assert sleeps == [0.5, 0.5]
    assert sum(sleeps) <= 1.5


def test_marker_stays_and_stops_reading_when_the_re_read_fails(
    monkeypatch,
) -> None:
    """A failed re-read keeps the marker and ends the retry loop at once:
    the outcome is unknown, so no further reads are made (#350 S-A)."""
    reads: list[str] = []
    client = _FakeTradingClient(positions=[])

    def _get(order_id: str):
        reads.append(order_id)
        raise RuntimeError("broker read failed")

    client.get_order_by_id = _get  # type: ignore[method-assign]
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client,
            _reread_order("new"),
            {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0},
            signal_id="sig-1",
            sleep=_sleep,
        )
    )

    assert cleared == []
    assert reads == ["exit-1"]
    assert sleeps == []


def test_a_failed_clear_check_keeps_the_marker_and_still_returns_the_order(
    monkeypatch, caplog
) -> None:
    """The clear-check listing raising must not fail a filled exit's submit.

    ``_exit_marker_clear_is_safe`` runs inside ``_submit_exit_releasing_protection``
    AFTER the exit order was submitted and the remainder re-protected: an
    exception escaping there would surface a filled exit as a failed submit to
    the daemon. The ``except`` keeps the marker (the connect replay re-verifies)
    and logs a WARNING; ``submit_order`` still returns the order (#367 review).
    """
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    captured: list[LiveSignal] = []
    _patched_signal_store(monkeypatch, captured)
    cleared = _patch_marker_clears(monkeypatch)
    # The listings before the exit submit must keep working; only the
    # clear-check listing - the first get_orders after the market exit was
    # accepted - fails.
    exploding = {"on": False}
    real_get_orders = client.get_orders
    real_submit = client.submit_order

    def _get_orders(filter=None):  # noqa: A002 - mirrors alpaca-py
        if exploding["on"]:
            raise RuntimeError("503 listing orders")
        return real_get_orders(filter)

    def _submit(order_data):
        result = real_submit(order_data)
        if _type_text(order_data) == "market":
            exploding["on"] = True
        return result

    client.get_orders = _get_orders  # type: ignore[method-assign]
    client.submit_order = _submit  # type: ignore[method-assign]

    with caplog.at_level("WARNING"):
        broker_order_id = asyncio.run(adapter.submit_order(_exit_signal_full(), qty=10.0))

    assert broker_order_id
    assert cleared == []
    assert any(
        record.levelname == "WARNING"
        and "exit marker clear check failed" in record.message
        for record in caplog.records
    )


# ─── #350 bundle-84 review: crypto flatten attribution through the real path ──


def test_close_all_positions_attributes_a_crypto_flatten_fill(
    monkeypatch, caplog
) -> None:
    """A ``BTCUSD`` position flatten is matched by fills naming ``BTC/USD``.

    ``close_all_positions`` writes the in-flight marker under the *position*
    symbol and the stream looks it up under the *order* symbol; both go
    through ``_flatten_marker_key`` so the crypto forms meet (#350 N-a). The
    second fill uses the position's own ``BTCUSD`` spelling on purpose: a
    lookup that skipped canonicalisation would still match ``BTC/USD`` but
    miss this one, so both call sites stay pinned.
    """
    client = _FakeTradingClient(positions=[_FakePosition("BTCUSD", 0.5)])
    adapter = _adapter(client)
    flagged: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )

    outcome = asyncio.run(adapter.close_all_positions())

    assert outcome.completed == 1
    assert client.close_calls == ["BTCUSD"]
    assert client.positions == []
    # Written by the real flatten path, under the canonicalised key.
    assert (
        alpaca_module._flatten_marker_key("BTCUSD") in adapter._flatten_in_flight
    )

    with caplog.at_level("ERROR"):
        for symbol in ("BTC/USD", "BTCUSD"):
            asyncio.run(
                adapter._on_trade_update(
                    _unknown_uuid_fill(symbol, side="sell", order_type="market")
                )
            )

    assert [flag["cause"] for flag in flagged] == [
        "alpaca_flatten_fill",
        "alpaca_flatten_fill",
    ]
    assert flagged[0]["symbol"] == "BTC/USD"
    assert flagged[1]["symbol"] == "BTCUSD"
    assert not any(
        "could not be attributed" in record.message
        for record in caplog.records
    )


# ─── 2026-11-25 soak: entry/restore TIF and the expired stop-leg heal ────────
#
# A DAY bracket/OTO stop leg expired at the session close and left the filled
# position naked overnight. Entries and restored stops now submit GTC, and a
# throttled scan re-places a GTC stop for a position whose recorded entry leg
# expired or was lost (expired leg, aged-order cancel, or a protective order
# nearing its 90-day expiry).


def _tif_text(order_data: object) -> str:
    raw = getattr(order_data, "time_in_force", "")
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _unbounded_entry_signal() -> LiveSignal:
    return LiveSignal(
        deployment_id="11111111-1111-1111-1111-111111111111",
        symbol="NVDA",
        action="buy",
        theoretical_price=150.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "stop_loss": 144.0,
            "take_profit_policy": "unbounded_exit_on_opposite_signal",
        },
    )


def test_bracket_entry_request_is_gtc(monkeypatch) -> None:
    """The SL/TP legs must outlive the session: DAY expired the stop at the
    close and left the filled position naked overnight (2026-11-25 soak)."""
    client = _FakeTradingClient()
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])

    asyncio.run(adapter.submit_order(_entry_signal(), qty=10.0))

    request = client.submitted[0]
    assert _class_text(request) == "bracket"
    assert _tif_text(request) == "gtc"
    assert getattr(request, "extended_hours", None) in (False, None)


def test_oto_entry_request_is_gtc(monkeypatch) -> None:
    """The unbounded-TP OTO entry keeps its stop leg across sessions too."""
    client = _FakeTradingClient()
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])

    asyncio.run(adapter.submit_order(_unbounded_entry_signal(), qty=10.0))

    request = client.submitted[0]
    assert _class_text(request) == "oto"
    assert _tif_text(request) == "gtc"


def test_exit_only_market_order_stays_day(monkeypatch) -> None:
    """A bare exit-only market order carries no resting leg to protect, so it
    keeps DAY: it is meant to fill in the session it was submitted, and a DAY
    expiry surfaces an unfilled exit through terminal-order reconciliation
    rather than silently carrying a stale exit into a later session."""
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])

    asyncio.run(adapter.submit_order(_exit_signal_full(), qty=10.0))

    request = client.submitted[0]
    assert _class_text(request) == "simple"
    assert _tif_text(request) == "day"


def test_restored_stop_is_gtc() -> None:
    """The stop re-placed after a refused close must survive the next close
    too - a DAY restore expired at 21:00 UTC in the soak."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            )
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to close"),
    )

    outcome = asyncio.run(_adapter(client).close_all_positions())

    assert outcome.complete is False
    restored = [
        order for order in client.submitted if getattr(order, "stop_price", None) == 190.0
    ]
    assert len(restored) == 1
    assert _tif_text(restored[0]) == "gtc"


# ── #527 review: pending-entry trigger rounding ──────────────────────────────


@pytest.mark.parametrize(
    ("order_type", "action", "level", "expected"),
    [
        # Buy limit rounds DOWN: never pays more than the strategy asked.
        ("limit", "buy", 100.005, 100.00),
        ("limit", "buy", 100.999, 100.99),
        # Sell limit rounds UP.
        ("limit", "sell", 100.001, 100.01),
        # Buy stop rounds UP: never triggers earlier than asked.
        ("stop", "buy", 100.001, 100.01),
        # Sell stop rounds DOWN.
        ("stop", "sell", 100.009, 100.00),
        # Sub-dollar grid is $0.0001 (the same tick the bracket legs use).
        ("limit", "buy", 0.123456, 0.1234),
        ("stop", "buy", 0.123456, 0.1235),
        # Already on the tick: unchanged.
        ("limit", "buy", 100.50, 100.50),
    ],
)
def test_round_pending_entry_level_is_non_aggressive(
    order_type: str, action: str, level: float, expected: float
) -> None:
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)

    rounded = adapter.round_pending_entry_level(
        symbol="AAPL", order_type=order_type, action=action, level=level
    )

    assert rounded == pytest.approx(expected)



@pytest.mark.parametrize("level", [float("nan"), float("inf"), float("-inf")])
def test_round_pending_entry_level_refuses_a_non_finite_level(level: float) -> None:
    """#562 code-review: a resting trigger that is not a real price can never
    fire honestly. ``Decimal`` would raise ``InvalidOperation`` on NaN/inf -
    an unhandled decimal error instead of a named refusal - so the rounding
    hook fails closed here, the same direction the gate's finiteness guard
    already refuses."""
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)

    with pytest.raises(ValueError, match="must be finite"):
        adapter.round_pending_entry_level(
            symbol="AAPL", order_type="limit", action="buy", level=level
        )


def _expired_entry_parent(
    *,
    symbol: str = "NVDA",
    qty: float = 135.0,
    stop_price: float = 144.89,
    entry_signal_id: str | None = None,
    order_class: str = "oto",
    leg_status: str = "expired",
    leg_symbol: str = "",
) -> tuple[_FakeOrder, _FakeOrder]:
    """A filled entry parent whose stop leg sits in ``leg_status``."""
    leg = _FakeOrder(
        f"sl-{uuid4().hex[:8]}",
        leg_symbol,
        "sell",
        order_type="stop",
        order_class=order_class,
        qty=qty,
        stop_price=stop_price,
        status=leg_status,
    )
    parent = _FakeOrder(
        f"parent-{uuid4().hex[:8]}",
        symbol,
        "buy",
        order_type="market",
        order_class=order_class,
        qty=qty,
        status="filled",
        legs=[leg],
        client_order_id=entry_signal_id or str(uuid4()),
    )
    return parent, leg


def _naked_position_client(
    *,
    symbol: str = "NVDA",
    qty: float = 135.0,
    parents: list[_FakeOrder] | None = None,
    orders: list[_FakeOrder] | None = None,
) -> _FakeTradingClient:
    return _FakeTradingClient(
        positions=[_FakePosition(symbol, qty)],
        parents=list(parents or []),
        orders=list(orders or []),
    )


def _heal_lot(
    *,
    signal_id: str,
    symbol: str = "NVDA",
    qty: float = 135.0,
    deployment_id: str = "dep-1",
) -> dict:
    return {
        "deployment_id": deployment_id,
        "symbol": symbol,
        "signal_id": signal_id,
        "qty": qty,
        "action": "buy",
        "timestamp": datetime.now(timezone.utc),
        "broker_order_id": None,
    }


def _patch_heal_ledger(
    monkeypatch,
    *,
    ledger_qty: float | None,
    entry_signal_id: str | None = None,
    symbol: str = "NVDA",
    open_lots: list[dict] | None = None,
    pending_markers: list[dict] | None = None,
    persisted_cancels: list[dict] | None = None,
    quote_bid: float = 149.0,
    quote_ask: float = 149.5,
    market_state: str = "open",
) -> tuple[list[dict], AlpacaLiveAdapter]:
    """Stub every read the maintenance pass makes; returns (audit rows, adapter)."""
    audits: list[dict] = []
    ledger_value = (
        {"dep-1": ledger_qty}
        if ledger_qty is not None
        else (_ for _ in ()).throw(AssertionError("ledger must be stubbed"))
    )
    monkeypatch.setattr(
        alpaca_module,
        "get_account_net_filled_qty_by_deployment",
        lambda _account, _symbol: dict(ledger_value),
    )
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda signal_id: {} if entry_signal_id in (None, signal_id) else None,
    )
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_open_lot_entry_timestamp",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_signal_timestamp",
        lambda *_a, **_k: None,
    )
    if open_lots is None:
        open_lots = [
            _heal_lot(
                signal_id=entry_signal_id or str(uuid4()),
                symbol=symbol,
                qty=abs(ledger_qty or 1.0),
            )
        ]
    monkeypatch.setattr(
        alpaca_module,
        "list_live_account_open_position_lots",
        lambda _account: [dict(lot) for lot in open_lots],
    )
    monkeypatch.setattr(
        alpaca_module,
        "list_pending_exit_reprotections",
        lambda _account, **_k: list(pending_markers or []),
    )
    monkeypatch.setattr(
        alpaca_module,
        "list_live_control_audit",
        lambda action=None, **_k: [
            dict(row)
            for row in (persisted_cancels or [])
            if action is None or row.get("action") == action
        ],
    )
    monkeypatch.setattr(
        alpaca_module,
        "record_live_control_audit",
        lambda **kwargs: audits.append(kwargs) or {},
    )
    adapter = _adapter(_naked_position_client())
    adapter.account_id = "heal-test-account"

    async def _quote(_symbol: str):
        return alpaca_module.LiveQuote(
            bid=quote_bid,
            ask=quote_ask,
            timestamp=datetime.now(timezone.utc),
        )

    monkeypatch.setattr(adapter, "get_quote", _quote)
    monkeypatch.setattr(adapter, "_heal_market_state", lambda _symbol: market_state)
    return audits, adapter


def _run_heal(adapter: AlpacaLiveAdapter) -> None:
    asyncio.run(adapter.maintain_protective_stops(force=True))


def _working_stop(symbol: str, side: str = "sell", qty: float = 135.0) -> _FakeOrder:
    return _FakeOrder(
        f"working-{uuid4().hex[:8]}",
        symbol,
        side,
        order_type="stop",
        qty=qty,
        stop_price=140.0,
        status="new",
    )


def test_expired_entry_stop_leg_is_replaced_with_gtc_stop(monkeypatch, caplog) -> None:
    """The soak's exact shape: a filled OTO parent, expired stop leg, naked
    position whose ledger matches the broker -> exactly one GTC stop at the
    recorded price, attributed to the entry, plus an alert and an audit row."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    audits = _audits

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _tif_text(request) == "gtc"
    assert getattr(request, "stop_price", None) == pytest.approx(144.89)
    assert getattr(request, "qty", None) == pytest.approx(135.0)
    assert _side_text(request) == "sell"
    assert str(getattr(request, "symbol", "")) == "NVDA"
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-"
    )
    # Attribution: the new stop's broker id maps to the entry signal, so a
    # later fill is booked against the entry's ledger like a bracket leg.
    new_stop = next(
        order for order in client.orders if order.order_type == "stop"
    )
    assert (
        adapter._bracket_leg_order_id_to_signal_id.get(new_stop.id) == entry_id
    )
    assert any(
        record.message.startswith("ALERT:")
        and "protective order" in record.message
        for record in caplog.records
    )
    assert any(
        row.get("action") == alpaca_module._EXPIRED_STOP_HEAL_AUDIT_ACTION
        and row.get("detail", {}).get("outcome") == "stop_replaced"
        for row in audits
    )

    # A second pass finds the working GTC stop - our own - and places nothing.
    _run_heal(adapter)
    assert len(client.submitted) == 1


def _partial_pending_parent_with_canceled_leg(
    *, parent_status: str, filled: float
) -> tuple[_FakeOrder, _FakeOrder]:
    """A pending LIMIT bracket parent whose remainder was cancelled.

    Alpaca's documented bracket rule ("if any one of the orders is canceled,
    any remaining open order in the group is canceled") takes the stop leg
    with the parent, so the ``filled`` shares are left without a stop. The
    market-entry analogue is a ``filled`` parent whose leg was canceled.
    """
    leg = _FakeOrder(
        f"sl-{uuid4().hex[:8]}",
        "",
        "sell",
        order_type="stop",
        order_class="bracket",
        qty=135.0,
        stop_price=144.89,
        status="canceled",
    )
    parent = _FakeOrder(
        f"parent-{uuid4().hex[:8]}",
        "NVDA",
        "buy",
        order_type="limit" if parent_status == "canceled" else "market",
        order_class="bracket",
        qty=135.0,
        limit_price=150.0 if parent_status == "canceled" else None,
        status=parent_status,
        legs=[leg],
        filled_qty=filled,
        client_order_id=str(uuid4()),
    )
    return parent, leg


@pytest.mark.parametrize(
    ("parent_status", "filled"),
    [
        ("filled", 135.0),  # market entry analogue: alerted today
        ("canceled", 40.0),  # pending LIMIT partially filled, remainder canceled
    ],
    ids=["market_filled_parent", "pending_partial_then_canceled_parent"],
)
def test_partially_filled_pending_parent_canceled_leg_alerts(
    monkeypatch, caplog, parent_status, filled
) -> None:
    """A canceled stop leg on a position the ledger proves is open is never
    silent - whether the parent filled fully (market entry) or only in part
    before its remainder was cancelled (pending LIMIT entry, #562)."""
    parent, leg = _partial_pending_parent_with_canceled_leg(
        parent_status=parent_status, filled=filled
    )
    client = _naked_position_client(parents=[parent], qty=filled)
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=filled)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert any(
        leg.id in str(record.__dict__.get("data", {}))
        for record in caplog.records
        if record.levelname in {"ERROR", "CRITICAL"}
    ), (
        "a filled position whose bracket stop leg was canceled is "
        f"silently ignored (parent status={parent_status})"
    )


def test_expired_stop_heal_ignores_non_expired_and_canceled_legs(monkeypatch) -> None:
    """Only ``expired`` (or a proven aged cancel) counts: a ``held`` leg is
    still protection, a ``filled`` leg already fired, and an unproven
    ``canceled`` leg only alerts - it is never healed."""
    for leg_status in ("held", "filled"):
        parent, _leg = _expired_entry_parent(leg_status=leg_status)
        client = _naked_position_client(parents=[parent])
        _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
        adapter._trading_client = client

        _run_heal(adapter)

        assert client.submitted == [], leg_status


def test_expired_stop_heal_two_candidate_legs_alerts_only(monkeypatch, caplog) -> None:
    """Pyramided entries each with an expired stop: which price/qty to restore
    is ambiguous, so nothing is placed."""
    parent_a, _leg_a = _expired_entry_parent(stop_price=140.0)
    parent_b, _leg_b = _expired_entry_parent(stop_price=144.89)
    client = _naked_position_client(parents=[parent_a, parent_b])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "ambiguous_lost_stop_orders" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_expired_stop_heal_ledger_mismatch_alerts_only(monkeypatch, caplog) -> None:
    """A position the ledger cannot vouch for is not the platform's to
    re-protect; the broker reconciliation owns that finding."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=140.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "ledger_mismatch" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_expired_stop_heal_multi_deployment_alerts_only(monkeypatch, caplog) -> None:
    """Two deployments holding the symbol's ledger cannot prove which one
    owns the broker position: alert, never heal (SF4)."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(parents=[parent])
    audits: list[dict] = []
    monkeypatch.setattr(
        alpaca_module,
        "get_account_net_filled_qty_by_deployment",
        lambda _a, _s: {"dep-1": 70.0, "dep-2": 65.0},
    )
    monkeypatch.setattr(
        alpaca_module, "get_live_signal_metadata", lambda _sid: {}
    )
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_open_lot_entry_timestamp",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        alpaca_module,
        "earliest_live_signal_timestamp",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        alpaca_module, "list_pending_exit_reprotections", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        alpaca_module,
        "record_live_control_audit",
        lambda **kwargs: audits.append(kwargs) or {},
    )
    adapter = _adapter(client)
    adapter.account_id = "heal-test-account"

    async def _quote(_symbol: str):
        return alpaca_module.LiveQuote(
            bid=149.0, ask=149.5, timestamp=datetime.now(timezone.utc)
        )

    monkeypatch.setattr(adapter, "get_quote", _quote)
    monkeypatch.setattr(adapter, "_heal_market_state", lambda _s: "open")

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "ledger_multi_deployment" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_expired_stop_heal_working_stop_alerts_only(monkeypatch, caplog) -> None:
    """A protective stop already working means the position is not naked;
    placing a second one would orphan it when the first fills. The stop
    here covers only part of the position and is attributed to nothing, so
    it is foreign protection: still an ERROR, still no heal."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(
        parents=[parent], orders=[_working_stop("NVDA", qty=100.0)]
    )
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "stop_already_working" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_expired_stop_heal_own_reprotect_stop_is_informational(
    monkeypatch, caplog
) -> None:
    """A working stop carrying our own ``-reprotect`` client order id means
    an earlier heal already covered the position: informational only - no
    ERROR alert and no audit row (SF5). The stop covers only PART of the
    position, so the position-covering clause cannot answer "protected" -
    the ``-reprotect`` clause alone does."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    own_stop = _working_stop("NVDA", qty=100.0)
    own_stop.client_order_id = f"{entry_id}-reprotect-earlier"
    client = _naked_position_client(parents=[parent], orders=[own_stop])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert audits == []
    assert not any(
        record.message.startswith("ALERT:") for record in caplog.records
    )


def test_expired_stop_heal_unverifiable_entry_with_ambiguous_lots_alerts(
    monkeypatch, caplog
) -> None:
    """An expired leg whose parent names no verifiable entry is healed only
    when the ledger proves a single open lot; two open lots make the entry
    ambiguous and nothing is placed (SF4)."""
    parent, _leg = _expired_entry_parent(entry_signal_id="not-a-signal-id")
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        open_lots=[
            _heal_lot(signal_id=str(uuid4())),
            _heal_lot(signal_id=str(uuid4())),
        ],
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "entry_ambiguous" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_expired_stop_heal_single_open_lot_attributes_to_it(
    monkeypatch,
) -> None:
    """When the parent coid verifies nothing but the ledger proves exactly
    one open lot on the one non-zero deployment, the heal attributes to
    that lot's entry signal - the position is provably the platform's."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id="not-a-signal-id")
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        open_lots=[_heal_lot(signal_id=entry_id)],
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    assert str(getattr(client.submitted[0], "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-"
    )
    assert any(
        row.get("detail", {}).get("entry_signal_id") == entry_id
        for row in audits
    )


def test_maintain_protective_stops_throttles_periodic_scans(monkeypatch) -> None:
    """The periodic path scans at most once per interval; ``force`` (the
    connect-time recovery) always scans."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    scans = _status_all_requests(client)
    asyncio.run(adapter.maintain_protective_stops())
    assert len(_status_all_requests(client)) > len(scans)
    after_first = len(_status_all_requests(client))

    # Inside the interval the pass returns before touching the broker.
    asyncio.run(adapter.maintain_protective_stops())
    assert len(_status_all_requests(client)) == after_first

    # The connect-time path always scans.
    asyncio.run(adapter.maintain_protective_stops(force=True))
    assert len(_status_all_requests(client)) > after_first


def test_maintain_protective_stops_lock_timeout_skips_without_throttle(
    monkeypatch, caplog
) -> None:
    """A busy account order-placement lock skips the symbol's writes and
    must NOT consume the throttle: the next pass retries the scan (N2)."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    class _BusyLock:
        async def __aenter__(self):
            raise alpaca_module.AccountOrderLockTimeoutError("busy")

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        alpaca_module, "account_order_placement", lambda *_a, **_k: _BusyLock()
    )
    with caplog.at_level("WARNING"):
        asyncio.run(adapter.maintain_protective_stops(force=True))

    assert client.submitted == []
    assert adapter._expired_stop_heal_last_run == float("-inf")

    # The throttle was not consumed: the very next pass scans and heals.
    monkeypatch.undo()
    _audits2, adapter2 = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter2._trading_client = client
    asyncio.run(adapter2.maintain_protective_stops())
    assert len(client.submitted) == 1


def test_protective_stop_near_aged_expiry_is_replaced(monkeypatch, caplog) -> None:
    """Decision 3: a working GTC stop inside the lead window before its
    ~90-day aged cancel is canceled and re-placed at the same level."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    expiring = _working_stop("NVDA", qty=135.0)
    expiring.id = "expiring-stop-1"
    expiring.stop_price = 141.0
    expiring.created_at = created
    expiring.submitted_at = created
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="filled"
    )
    client = _naked_position_client(orders=[expiring], parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert "expiring-stop-1" in client.cancelled
    # The aged replacement is an ALERT, unlike the routine #258 resize that
    # shares its code path.
    assert any(
        record.levelname == "ERROR" and "was lost or expiring" in record.getMessage()
        for record in caplog.records
    )
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _tif_text(request) == "gtc"
    assert getattr(request, "stop_price", None) == pytest.approx(141.0)
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-"
    )
    assert any(
        row.get("detail", {}).get("outcome") == "stop_replaced_before_aged_cancel"
        for row in audits
    )
    # The cancel leaves a durable intent row so a crash before the
    # replacement still reads as OUR cancel on the next process.
    assert any(
        row.get("action") == alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_ACTION
        and row.get("target_id") == "expiring-stop-1"
        for row in audits
    )


def test_protective_stop_aged_policy_cancel_leg_heals(monkeypatch) -> None:
    """Decision 3: a ``canceled`` leg whose ``canceled_at`` lands at its
    computed expiry is the aged-order policy, not an operator - it heals."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=91)
    expiry = created + timedelta(days=90)
    canceled_at = expiry + timedelta(hours=1)
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="canceled"
    )
    leg.created_at = created
    leg.canceled_at = canceled_at
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    assert _tif_text(client.submitted[0]) == "gtc"
    assert any(
        row.get("detail", {}).get("outcome") == "stop_replaced"
        for row in audits
    )


def test_protective_stop_unproven_canceled_leg_alerts_only(
    monkeypatch, caplog
) -> None:
    """A ``canceled`` stop with no readable timestamps cannot be proven to
    be the aged policy or ours: one alert, never a heal."""
    parent, _leg = _expired_entry_parent(leg_status="canceled")
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "canceled_stop_unproven" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_protective_stop_crash_between_replace_cancel_and_place_heals(
    monkeypatch,
) -> None:
    """Crash window: the process died after canceling an expiring stop but
    before placing its replacement. ``_heal_replaced_order_ids`` is empty in
    the new process; the persisted cancel intent is the proof that lets the
    ``canceled`` order heal instead of alerting as an operator cancel."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="canceled"
    )
    leg.id = "crashed-replace-stop"
    leg.created_at = created
    leg.canceled_at = datetime.now(timezone.utc)
    client = _naked_position_client(parents=[parent])
    persisted = [
        {
            "action": alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_ACTION,
            "target_id": "crashed-replace-stop",
            "succeeded": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "detail": {"account_id": "heal-test-account"},
        }
    ]
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        persisted_cancels=persisted,
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    assert _tif_text(client.submitted[0]) == "gtc"


def test_protective_stop_through_market_closes_at_market(
    monkeypatch, caplog
) -> None:
    """Decision 2: a recorded stop already through the market closes the
    position at market through the attributed ``-reprotect`` order id."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "market"
    assert _side_text(request) == "sell"
    assert _tif_text(request) == "day"
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-"
    )
    # The fake fills the market order: the position is gone.
    assert client.positions == []
    assert any(
        row.get("detail", {}).get("outcome") == "closed_at_market"
        for row in audits
    )


def test_protective_stop_through_market_stale_quote_still_places_stop(
    monkeypatch, caplog
) -> None:
    """Maintainer decision: an unusable quote never blocks protection. Only
    the through-market CLOSE decision is quote-gated; the stop itself goes
    in at its recorded price - a stale feed must not leave the position
    naked."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client

    async def _stale_quote(_symbol: str):
        return alpaca_module.LiveQuote(
            bid=149.0,
            ask=149.5,
            timestamp=datetime.now(timezone.utc) - timedelta(seconds=120),
        )

    monkeypatch.setattr(adapter, "get_quote", _stale_quote)

    with caplog.at_level("WARNING"):
        _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "stop"
    assert getattr(request, "stop_price", None) == pytest.approx(150.0)
    assert _tif_text(request) == "gtc"
    assert client.positions
    assert not any(
        "heal_quote_unusable" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_protective_stop_through_market_closed_session_retries(
    monkeypatch, caplog
) -> None:
    """Through-market but the venue is closed: alert and wait for the next
    pass - a market close cannot be sent into a closed session."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
        market_state="closed",
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "heal_market_closed" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_protective_stop_exit_in_flight_blocks_heal(monkeypatch, caplog) -> None:
    """SF3: a working reducing-side non-stop order (an exit already in
    flight) means the heal must not race it."""
    parent, _leg = _expired_entry_parent()
    exit_order = _FakeOrder(
        "exit-1", "NVDA", "sell", order_type="market", qty=135.0, status="new"
    )
    client = _naked_position_client(parents=[parent], orders=[exit_order])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "exit_in_flight" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_protective_stop_pending_marker_blocks_heal(monkeypatch, caplog) -> None:
    """SF3: a pending ``exit_reprotection`` marker means the exit flow owns
    this symbol's protection right now."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        pending_markers=[{"symbol": "NVDA", "signal_id": str(uuid4())}],
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "exit_reprotection_pending" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_protective_stop_expired_leg_under_pending_entry_only_skipped_alert(
    monkeypatch, caplog
) -> None:
    """N1: an expired stop leg under a NOT-yet-filled parent is surfaced as a
    skipped finding, never silently dropped and never healed."""
    entry_id = str(uuid4())
    leg = _FakeOrder(
        f"sl-{uuid4().hex[:8]}",
        "",
        "sell",
        order_type="stop",
        order_class="oto",
        qty=135.0,
        stop_price=144.89,
        status="expired",
    )
    parent = _FakeOrder(
        f"parent-{uuid4().hex[:8]}",
        "NVDA",
        "buy",
        order_type="market",
        order_class="oto",
        qty=135.0,
        status="new",
        legs=[leg],
        client_order_id=entry_id,
    )
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert any(
        "expired_leg_skipped" in str(record.__dict__.get("data", {}))
        and "parent_unfilled" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_connect_recovery_runs_protective_maintenance(monkeypatch) -> None:
    """SF7: the connect-time trigger drives ``maintain_protective_stops``
    with ``force=True`` after the recovery locks are released."""
    adapter = _adapter(_FakeTradingClient())
    adapter.account_id = "heal-test-account"
    calls: list[bool] = []

    async def _fake_maintain(*, force: bool = False) -> None:
        calls.append(force)

    async def _noop_recover() -> None:
        return None

    monkeypatch.setattr(adapter, "maintain_protective_stops", _fake_maintain)
    monkeypatch.setattr(adapter, "_recover_exit_reprotections", _noop_recover)

    asyncio.run(adapter._run_exit_reprotection_recovery())

    assert calls == [True]


def test_protective_stop_leg_on_entry_side_is_not_protection(monkeypatch) -> None:
    """Pin: a stop order on the ENTRY side of a long position is an entry
    intent, not protection - the heal must never touch it."""
    entry_id = str(uuid4())
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="expired"
    )
    leg.side = "buy"  # wrong side for the long NVDA position
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert client.submitted == []


def test_protective_stop_stop_limit_keeps_recorded_limit_price(
    monkeypatch,
) -> None:
    """Pin: a ``stop_limit`` leg heals as a stop-limit at BOTH recorded
    prices - dropping the limit price would turn protection into a
    stop-market the strategy never had."""
    entry_id = str(uuid4())
    parent, leg = _expired_entry_parent(entry_signal_id=entry_id)
    leg.order_type = "stop_limit"
    leg.limit_price = 144.0
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _tif_text(request) == "gtc"
    assert getattr(request, "stop_price", None) == pytest.approx(144.89)
    assert getattr(request, "limit_price", None) == pytest.approx(144.0)


def test_protective_stop_replace_cancel_intent_action_round_trips(
    monkeypatch,
) -> None:
    """The persisted replace-cancel intent's write and read sides share one
    action constant: a rename on either side alone must fail here, not
    silently strand a canceled stop as an unproven operator cancel."""
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    seen: dict = {}

    def _audit_list(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(alpaca_module, "list_live_control_audit", _audit_list)

    ids = asyncio.run(adapter._persisted_replace_cancel_ids())

    assert ids == set()
    assert seen["action"] == alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_ACTION
    assert seen["created_after"] is not None


def test_reprotect_client_order_ids_carry_the_shared_marker() -> None:
    """Every ``-reprotect`` client order id is built from
    ``_REPROTECT_CLIENT_ORDER_MARKER``, the same constant the heal's
    already-protected check parses - a template drift on either side fails
    here instead of reading a live stop as absent."""
    entry_id = str(uuid4())
    adapter = _adapter(_naked_position_client())
    leg = _working_stop("AAPL", side="sell", qty=1.0)

    built = asyncio.run(
        adapter._build_reprotect_request(
            "AAPL",
            1.0,
            "sell",
            leg,
            leg_key="leg-1",
            entry_signal_id=entry_id,
        )
    )

    assert alpaca_module._REPROTECT_CLIENT_ORDER_MARKER in str(
        getattr(built, "client_order_id", "")
    )


# ─── Bundle-93 review pins ──────────────────────────────────────────────────
#
# One killing test per surviving mutant of the #435 mutation sweep, plus the
# B2/B4 behaviour changes: the replace path's price/session gate, the
# intent-before-cancel ordering, the carried client order id, and the
# informational treatment of attributed or position-covering working stops.


def _alert_reasons(audits: list[dict]) -> list[str]:
    return [
        str(row.get("detail", {}).get("reason") or "")
        for row in audits
        if row.get("action") == alpaca_module._EXPIRED_STOP_HEAL_AUDIT_ACTION
    ]


def _caplog_reasons(caplog) -> list[str]:
    return [
        str(record.__dict__.get("data", {}).get("reason") or "")
        for record in caplog.records
    ]


def test_expired_stop_heal_unreadable_marker_store_blocks(
    monkeypatch, caplog
) -> None:
    """M3: a marker store that cannot be read is NOT proof of no marker -
    the heal must fail closed, not treat it as ``False``. The entry is a
    verified open lot so that a bypassed marker check would reach the
    submit - the empty ``submitted`` is the proof the check held."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    def _boom(_account, **_k):
        raise RuntimeError("marker store down")

    monkeypatch.setattr(
        alpaca_module, "list_pending_exit_reprotections", _boom
    )

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "exit_markers_unreadable" in _caplog_reasons(caplog)


def test_expired_stop_heal_ledger_deployment_not_an_open_lot(
    monkeypatch, caplog
) -> None:
    """M5: the one non-zero ledger deployment must also be a deployment
    holding an open lot on the symbol - a ledger row for a deployment with
    no open lot cannot vouch for the broker position."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        open_lots=[_heal_lot(signal_id=str(uuid4()), deployment_id="dep-2")],
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "ledger_deployment_unmatched" in _caplog_reasons(caplog)


def test_expired_stop_heal_verified_entry_not_an_open_lot(
    monkeypatch, caplog
) -> None:
    """M6: a parent coid that verifies to a real signal which is NOT one of
    the open lots' entries must block the heal - verification alone does
    not prove the position is that entry's."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        open_lots=[_heal_lot(signal_id=str(uuid4()))],
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "entry_not_open_lot" in _caplog_reasons(caplog)


def test_expired_stop_heal_foreign_reprotect_coid_still_alerts(
    monkeypatch, caplog
) -> None:
    """M9: ``-reprotect`` in a client order id without a leading UUID is not
    ours - the UUID-prefix guard is what keeps a foreign order from reading
    as an earlier heal. Partial qty keeps the position-covering exemption
    out of the way so the ERROR path is what is exercised."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    foreign = _working_stop("NVDA", qty=100.0)
    foreign.client_order_id = "manual-reprotect-1"
    client = _naked_position_client(parents=[parent], orders=[foreign])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "stop_already_working" in _caplog_reasons(caplog)
    assert "stop_already_working" in _alert_reasons(audits)


def test_expired_stop_heal_partially_filled_leg_is_skipped_alert(
    monkeypatch, caplog
) -> None:
    """M13: an expired stop that partially filled is surfaced as a skipped
    finding - healing it would re-protect quantity that already fired."""
    parent, leg = _expired_entry_parent()
    leg.filled_qty = 5.0
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "expired_leg_skipped" in _caplog_reasons(caplog)
    assert any(
        "partially_filled" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )
    assert "expired_leg_skipped" in _alert_reasons(audits)


def test_expired_stop_heal_unusable_stop_price_is_skipped_alert(
    monkeypatch, caplog
) -> None:
    """M14: an expired stop whose price cannot be read is surfaced as a
    skipped finding, never silently dropped and never healed at a guessed
    level."""
    parent, leg = _expired_entry_parent()
    leg.stop_price = None
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "expired_leg_skipped" in _caplog_reasons(caplog)
    assert any(
        "unusable_stop_price" in str(record.__dict__.get("data", {}))
        for record in caplog.records
    )


def test_maintain_protective_stops_failure_does_not_stamp_throttle(
    monkeypatch, caplog
) -> None:
    """M16: a symbol whose heal raises must not consume the throttle - the
    next pass retries it instead of waiting out the interval."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("heal exploded")

    monkeypatch.setattr(adapter, "_heal_lost_stop", _boom)

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert adapter._expired_stop_heal_last_run == float("-inf")
    assert "heal_error" in _caplog_reasons(caplog)


def test_protective_stop_through_market_unknown_session_retries(
    monkeypatch, caplog
) -> None:
    """M18: an ``unknown`` session state is not ``open`` - a through-market
    stop alerts and waits rather than closing into a session nobody could
    prove is open."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
        market_state="unknown",
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert client.positions
    assert "heal_market_closed" in _caplog_reasons(caplog)


def test_protective_stop_quote_exception_still_places_stop(
    monkeypatch, caplog
) -> None:
    """M20: a ``get_quote`` that raises is an unusable quote. Only the
    through-market close is gated on it - the protective stop is still
    placed at its recorded price so the position is never left naked."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    client = _naked_position_client(parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client

    async def _boom(_symbol: str):
        raise RuntimeError("quote feed down")

    monkeypatch.setattr(adapter, "get_quote", _boom)

    with caplog.at_level("WARNING"):
        _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "stop"
    assert getattr(request, "stop_price", None) == pytest.approx(150.0)
    assert client.positions


def test_protective_stop_expires_at_overrides_created_ttl(monkeypatch) -> None:
    """M25: ``expires_at`` is the broker's own aged-cancel schedule and wins
    over ``created_at`` + 90d. A stop the broker moved out is NOT inside the
    replace lead window even when its creation date says it is."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    expiring = _working_stop("NVDA", qty=135.0)
    expiring.id = "expiring-stop-1"
    expiring.stop_price = 141.0
    expiring.created_at = created
    expiring.submitted_at = created
    expiring.expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="filled"
    )
    client = _naked_position_client(orders=[expiring], parents=[parent])
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert "expiring-stop-1" not in client.cancelled
    assert client.submitted == []


def _unproven_canceled_client(
    *, entry_signal_id: str, leg_id: str
) -> tuple[_FakeTradingClient, _FakeOrder]:
    """A canceled stop leg with readable timestamps that prove NOTHING about
    the aged policy (cancelled 10 days after creation, expiry ~80 days out)."""
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_signal_id, leg_status="canceled"
    )
    leg.id = leg_id
    created = datetime.now(timezone.utc) - timedelta(days=10)
    leg.created_at = created
    leg.canceled_at = datetime.now(timezone.utc)
    client = _naked_position_client(parents=[parent])
    return client, leg


def test_protective_stop_operator_cancel_with_timestamps_alerts_only(
    monkeypatch, caplog
) -> None:
    """M26: an operator cancel with readable timestamps far from the expiry
    is unproven - alert only, never heal. (The existing unproven test has no
    timestamps at all; this one has them and they exonerate nothing.)"""
    entry_id = str(uuid4())
    client, _leg = _unproven_canceled_client(
        entry_signal_id=entry_id, leg_id="operator-cancel-1"
    )
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "canceled_stop_unproven" in _caplog_reasons(caplog)


def _persisted_replace_cancel_row(
    target_id: str, **overrides
) -> dict:
    row = {
        "action": alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_ACTION,
        "target_id": target_id,
        "succeeded": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "detail": {"account_id": "heal-test-account"},
    }
    row.update(overrides)
    return row


def test_replace_cancel_intent_foreign_account_does_not_heal(
    monkeypatch, caplog
) -> None:
    """M28: a persisted cancel intent for ANOTHER account must not mark this
    account's canceled order as ours - account scoping is the proof."""
    entry_id = str(uuid4())
    client, _leg = _unproven_canceled_client(
        entry_signal_id=entry_id, leg_id="foreign-intent-stop"
    )
    persisted = [
        _persisted_replace_cancel_row(
            "foreign-intent-stop",
            detail={"account_id": "some-other-account"},
        )
    ]
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        persisted_cancels=persisted,
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "canceled_stop_unproven" in _caplog_reasons(caplog)


def test_replace_cancel_intent_older_than_ttl_does_not_heal(
    monkeypatch, caplog
) -> None:
    """M29: an intent older than the TTL window is expired proof - the
    canceled order falls back to unproven and alerts, never heals."""
    entry_id = str(uuid4())
    client, _leg = _unproven_canceled_client(
        entry_signal_id=entry_id, leg_id="stale-intent-stop"
    )
    persisted = [
        _persisted_replace_cancel_row(
            "stale-intent-stop",
            created_at=(
                datetime.now(timezone.utc)
                - alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_INTENT_TTL
                - timedelta(days=1)
            ).isoformat(),
        )
    ]
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        persisted_cancels=persisted,
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "canceled_stop_unproven" in _caplog_reasons(caplog)


def test_replace_cancel_intent_failed_row_does_not_heal(
    monkeypatch, caplog
) -> None:
    """M30: only ``succeeded`` intent rows count - a failed audit row is not
    proof this process canceled the order for replacement."""
    entry_id = str(uuid4())
    client, _leg = _unproven_canceled_client(
        entry_signal_id=entry_id, leg_id="failed-intent-stop"
    )
    persisted = [
        _persisted_replace_cancel_row("failed-intent-stop", succeeded=False)
    ]
    _audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        persisted_cancels=persisted,
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "canceled_stop_unproven" in _caplog_reasons(caplog)


def _expiring_replace_setup(
    monkeypatch, *, cancel_settles: bool = True
):
    """A working stop inside the aged-cancel lead window on a naked NVDA
    position - the decision-3 replace scenario, ready for a direct
    ``_replace_expiring_stop`` call or a full heal pass."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    expiring = _working_stop("NVDA", qty=135.0)
    expiring.id = "expiring-stop-1"
    expiring.stop_price = 141.0
    expiring.created_at = created
    expiring.submitted_at = created
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="filled"
    )
    client = _FakeTradingClient(
        positions=[_FakePosition("NVDA", 135.0)],
        parents=[parent],
        orders=[expiring],
        cancel_settles=cancel_settles,
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    return client, adapter, audits, parent, expiring


def test_expiring_stop_replace_waits_for_departure(monkeypatch, caplog) -> None:
    """M31: the replacement may only be placed after the canceled order
    provably left the book - a ``pending_cancel`` order still reserves the
    quantity, so placing now would orphan one of the two stops."""
    client, adapter, audits, _parent, _expiring = _expiring_replace_setup(
        monkeypatch, cancel_settles=False
    )

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "replace_cancel_pending" in _alert_reasons(audits)


def test_expiring_stop_replace_skips_unreadable_position(
    monkeypatch,
) -> None:
    """M32: the position is re-read AFTER the cancel settles - a position
    that went flat meanwhile gets no replacement order."""
    client, adapter, _audits, parent, expiring = _expiring_replace_setup(
        monkeypatch
    )

    async def _flat(_symbol: str):
        return None

    monkeypatch.setattr(adapter, "_symbol_position_qty", _flat)

    asyncio.run(
        adapter._replace_expiring_stop(
            client, "NVDA", (135.0, "sell"), [(parent, expiring)]
        )
    )

    assert "expiring-stop-1" in client.cancelled
    assert client.submitted == []


def test_expiring_stop_replace_skips_zero_position_reread(monkeypatch) -> None:
    """The replace path re-reads the position after the cancel settles - a
    zero (but present) quantity is flat, so the old stop is canceled but no
    replacement is sized from it."""
    client, adapter, _audits, parent, expiring = _expiring_replace_setup(
        monkeypatch
    )

    async def _zero(_symbol: str):
        return 0.0

    monkeypatch.setattr(adapter, "_symbol_position_qty", _zero)

    asyncio.run(
        adapter._replace_expiring_stop(
            client, "NVDA", (135.0, "sell"), [(parent, expiring)]
        )
    )

    assert "expiring-stop-1" in client.cancelled
    assert client.submitted == []


def test_maintain_protective_stops_skips_flat_position_reread(
    monkeypatch,
) -> None:
    """M44: the pass re-reads the position after taking the lock - a zero
    (but present) quantity is flat and must not reach the heal act."""
    _client, adapter, _audits, _parent, _expiring = _expiring_replace_setup(
        monkeypatch
    )

    async def _zero(_symbol: str):
        return 0.0

    monkeypatch.setattr(adapter, "_symbol_position_qty", _zero)
    acted: list[tuple] = []

    async def _spy(*args, **kwargs):
        acted.append(args)

    monkeypatch.setattr(adapter, "_act_on_maintenance_symbol", _spy)

    _run_heal(adapter)

    assert acted == []


def test_expiring_stop_replace_restores_on_failed_place(monkeypatch) -> None:
    """M33: the old order is already canceled when the replacement submit
    fails, so *some* stop goes back at the recorded level rather than
    leaving the position naked."""
    client, adapter, _audits, parent, expiring = _expiring_replace_setup(
        monkeypatch
    )
    real_submit = client.submit_order
    calls = {"n": 0}

    def _flaky_submit(order_data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("lost response")
        return real_submit(order_data)

    client.submit_order = _flaky_submit

    asyncio.run(
        adapter._replace_expiring_stop(
            client, "NVDA", (135.0, "sell"), [(parent, expiring)]
        )
    )

    restored = [
        order
        for order in client.submitted
        if getattr(order, "stop_price", None) == pytest.approx(141.0)
    ]
    assert restored, "expected a restored stop at the recorded level"


def test_expiring_stop_replace_requires_still_working(
    monkeypatch, caplog
) -> None:
    """M34: the candidate must still rest in the fresh working book - an
    order that already left is not ours to cancel. The working book is
    emptied so no *other* stop can read the position as protected and mask
    the check."""
    client, adapter, audits, parent, _expiring = _expiring_replace_setup(
        monkeypatch
    )
    client.orders = []
    ghost = _FakeOrder(
        "ghost-stop-1",
        "NVDA",
        "sell",
        order_type="stop",
        qty=135.0,
        stop_price=141.0,
        status="new",
    )

    asyncio.run(
        adapter._replace_expiring_stop(
            client, "NVDA", (135.0, "sell"), [(parent, ghost)]
        )
    )

    assert client.cancelled == []
    assert not any(
        row.get("detail", {}).get("reason") == "replace_cancel_failed"
        for row in audits
    )


def test_expiring_stop_cancel_records_replaced_id(monkeypatch) -> None:
    """M36: the canceled id is remembered in-memory so the same process's
    next scan reads it as our replacement cancel, not an operator cancel."""
    client, adapter, _audits, parent, expiring = _expiring_replace_setup(
        monkeypatch
    )

    asyncio.run(
        adapter._replace_expiring_stop(
            client, "NVDA", (135.0, "sell"), [(parent, expiring)]
        )
    )

    assert "expiring-stop-1" in adapter._heal_replaced_order_ids


def test_expiring_stop_replace_defers_when_through_market(
    monkeypatch,
) -> None:
    """B2: an expiring stop already through the market is NOT canceled for
    replacement - the new order at the same level would fill at once where
    the resting one would simply have triggered. Defer; the lost-stop path
    owns it if it expires first."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    expiring = _working_stop("NVDA", qty=135.0)
    expiring.id = "expiring-stop-1"
    expiring.stop_price = 150.0  # at/above the 149.0 bid: through market
    expiring.created_at = created
    expiring.submitted_at = created
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="filled"
    )
    client = _FakeTradingClient(
        positions=[_FakePosition("NVDA", 135.0)],
        parents=[parent],
        orders=[expiring],
    )
    _audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert "expiring-stop-1" not in client.cancelled
    assert client.submitted == []


def test_expiring_stop_replace_defers_when_session_closed(monkeypatch) -> None:
    """B2: replacement also requires an open session - a stop replaced
    pre-market after a gap through its level is the failure this gate
    exists to prevent."""
    client, adapter, _audits, _parent, _expiring = _expiring_replace_setup(
        monkeypatch
    )
    monkeypatch.setattr(adapter, "_heal_market_state", lambda _s: "closed")

    _run_heal(adapter)

    assert "expiring-stop-1" not in client.cancelled
    assert client.submitted == []


def test_expiring_stop_replace_writes_intent_before_cancel(monkeypatch) -> None:
    """Item 5: the durable replace-cancel intent must be written BEFORE the
    cancel call - a crash mid-cancel would otherwise lose the only proof
    that the canceled order was ours."""
    client, adapter, audits, parent, expiring = _expiring_replace_setup(
        monkeypatch
    )
    audit_count_at_cancel: list[int] = []
    real_cancel = client.cancel_order_by_id

    def _cancel(oid):
        audit_count_at_cancel.append(len(audits))
        return real_cancel(oid)

    client.cancel_order_by_id = _cancel

    asyncio.run(
        adapter._replace_expiring_stop(
            client, "NVDA", (135.0, "sell"), [(parent, expiring)]
        )
    )

    assert audit_count_at_cancel == [1]
    assert any(
        row.get("action") == alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_ACTION
        for row in audits
    )


def _expiring_bracket_group_setup(
    monkeypatch, *, extra_tp_price: float | None = None
):
    """B1: a filled bracket whose stop leg nears its aged cancel while the
    take-profit leg still rests. Canceling the stop leg cancels the TP at
    the broker (OCO), so the heal must re-place BOTH as one ``oco`` order -
    a lone stop would silently drop the exit target."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    stop_leg = _FakeOrder(
        "bracket-stop-1",
        "",
        "sell",
        order_type="stop",
        order_class="bracket",
        qty=135.0,
        stop_price=141.0,
        status="held",
    )
    stop_leg.created_at = created
    stop_leg.submitted_at = created
    tp_leg = _FakeOrder(
        "bracket-tp-1",
        "NVDA",
        "sell",
        order_type="limit",
        order_class="bracket",
        qty=135.0,
        limit_price=160.0,
        status="new",
    )
    legs = [tp_leg, stop_leg]
    orders = [tp_leg]
    if extra_tp_price is not None:
        extra_tp = _FakeOrder(
            "bracket-tp-2",
            "NVDA",
            "sell",
            order_type="limit",
            order_class="bracket",
            qty=135.0,
            limit_price=extra_tp_price,
            status="held",
        )
        legs.append(extra_tp)
    parent = _FakeOrder(
        "bracket-parent-1",
        "NVDA",
        "buy",
        order_type="market",
        order_class="bracket",
        qty=135.0,
        status="filled",
        legs=legs,
        client_order_id=entry_id,
    )
    client = _FakeTradingClient(
        positions=[_FakePosition("NVDA", 135.0)],
        parents=[parent],
        orders=orders,
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    return client, adapter, audits, parent, stop_leg, tp_leg


def test_expiring_bracket_stop_replaces_group_as_oco(monkeypatch) -> None:
    """B1: canceling the expiring stop leg takes the take-profit with it, so
    the replacement is ONE ``oco`` order carrying both recorded levels -
    never a lone stop that drops the exit target."""
    (
        client,
        adapter,
        audits,
        _parent,
        stop_leg,
        tp_leg,
    ) = _expiring_bracket_group_setup(monkeypatch)

    _run_heal(adapter)

    assert client.cancelled == ["bracket-stop-1"]
    assert stop_leg.status == "canceled"
    assert tp_leg.status == "canceled"
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert _tif_text(request) == "gtc"
    take_profit = getattr(request, "take_profit", None)
    stop_loss = getattr(request, "stop_loss", None)
    assert take_profit is not None
    assert float(take_profit.limit_price) == pytest.approx(160.0)
    assert stop_loss is not None
    assert float(stop_loss.stop_price) == pytest.approx(141.0)
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{_parent.client_order_id}-reprotect-"
    )
    assert any(
        row.get("detail", {}).get("outcome")
        == "oco_replaced_before_aged_cancel"
        for row in audits
    )


def test_expiring_bracket_stop_ambiguous_take_profit_alerts(
    monkeypatch, caplog
) -> None:
    """B1: two different resting take-profit prices in the group is
    ambiguous - alert and touch nothing rather than guess which exit
    target to restore."""
    client, adapter, _audits, _parent, stop_leg, _tp_leg = (
        _expiring_bracket_group_setup(monkeypatch, extra_tp_price=170.0)
    )

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.cancelled == []
    assert stop_leg.status == "held"
    assert client.submitted == []
    assert "ambiguous_protection_group" in _caplog_reasons(caplog)


def _through_market_close_setup(monkeypatch):
    """Decision-2 close scenario: expired stop leg recorded through the
    market (bid 149 < stop 150), open session, ledger proven."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client
    return client, adapter, audits, entry_id


def test_protective_stop_close_submit_recovered_by_client_order_id(
    monkeypatch,
) -> None:
    """B6: a close submit whose response was lost resolves by
    ``client_order_id`` - the order IS working at the broker, so the heal
    adopts it: attribution and the ``closed_at_market`` audit still land,
    flagged ``submit_recovered``."""
    client, adapter, audits, entry_id = _through_market_close_setup(
        monkeypatch
    )
    recovered = _FakeOrder(
        "close-ord-1",
        "NVDA",
        "sell",
        order_type="market",
        qty=135.0,
        status="new",
    )

    def _lost_submit(order_data):
        raise RuntimeError("response lost after accept")

    client.submit_order = _lost_submit
    client.get_order_by_client_id = lambda _coid: recovered

    _run_heal(adapter)

    rows = [
        row
        for row in audits
        if row.get("detail", {}).get("outcome") == "closed_at_market"
    ]
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert detail.get("submit_recovered") is True
    assert detail.get("broker_order_id") == "close-ord-1"
    # The recovered order's fills attribute to the entry like the submit
    # response's would have (M22).
    assert entry_id in adapter._bracket_leg_order_id_to_signal_id.values()
    assert not any(
        reason in _alert_reasons(audits)
        for reason in ("heal_close_place_failed", "heal_close_outcome_unknown")
    )


def test_protective_stop_close_submit_lookup_retries_before_alerting(
    monkeypatch,
) -> None:
    """A just-accepted close order can read absent for a moment while the
    broker's client-order-id index catches up: the lookup retries before
    ``heal_close_place_failed``/``heal_close_outcome_unknown`` may fire, so
    a live market close is adopted instead of falsely alerted."""
    client, adapter, audits, entry_id = _through_market_close_setup(
        monkeypatch
    )
    recovered = _FakeOrder(
        "close-ord-2",
        "NVDA",
        "sell",
        order_type="market",
        qty=135.0,
        status="new",
    )

    def _lost_submit(order_data):
        raise RuntimeError("response lost after accept")

    lookups = iter([None, recovered])
    client.submit_order = _lost_submit
    client.get_order_by_client_id = lambda _coid: next(lookups)

    _run_heal(adapter)

    rows = [
        row
        for row in audits
        if row.get("detail", {}).get("outcome") == "closed_at_market"
    ]
    assert len(rows) == 1
    assert rows[0]["detail"].get("submit_recovered") is True
    assert rows[0]["detail"].get("broker_order_id") == "close-ord-2"
    assert entry_id in adapter._bracket_leg_order_id_to_signal_id.values()
    assert not any(
        reason in _alert_reasons(audits)
        for reason in ("heal_close_place_failed", "heal_close_outcome_unknown")
    )


def test_protective_stop_close_submit_unknown_outcome_no_restore(
    monkeypatch, caplog
) -> None:
    """B6: a close submit that raised AND cannot be resolved by
    ``client_order_id`` alerts ``heal_close_outcome_unknown`` and returns -
    it must NOT re-place a stop at the through-market price, which the
    broker would reject or trigger at once."""
    client, adapter, audits, _entry_id = _through_market_close_setup(
        monkeypatch
    )

    def _lost_submit(order_data):
        raise RuntimeError("response lost after accept")

    def _lookup_miss(_coid):
        raise RuntimeError("lookup itself failed")

    client.submit_order = _lost_submit
    client.get_order_by_client_id = _lookup_miss

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert client.positions
    assert "heal_close_outcome_unknown" in _alert_reasons(audits)
    assert "heal_close_outcome_unknown" in _caplog_reasons(caplog)


def test_protective_stop_close_cancel_failure_no_restore(
    monkeypatch, caplog
) -> None:
    """B5/B6: a working order that refuses to cancel aborts the close BEFORE
    any submit - and nothing re-places a stop at the through-market level.
    The next pass re-decides."""
    client, adapter, audits, _entry_id = _through_market_close_setup(
        monkeypatch
    )
    # A working BUY-side limit is not protection and not an exit in flight,
    # so the heal reaches the close path - where its cancel is refused.
    bid_order = _FakeOrder(
        "bid-1",
        "NVDA",
        "buy",
        order_type="limit",
        qty=135.0,
        limit_price=140.0,
        status="new",
    )
    client.orders.append(bid_order)

    def _refusing_cancel(order_id):
        raise RuntimeError("cancel refused")

    client.cancel_order_by_id = _refusing_cancel

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert client.positions
    assert "heal_close_cancel_failed" in _alert_reasons(audits)
    assert "heal_close_cancel_failed" in _caplog_reasons(caplog)


def test_maintain_protective_stops_forced_call_queues_rerun(monkeypatch) -> None:
    """M37: a forced call landing mid-pass queues exactly one follow-up pass
    - the connect-time guarantee is not dropped by an overlapping loop tick."""
    adapter = _adapter(_FakeTradingClient())
    adapter.account_id = "heal-test-account"
    scans: list[int] = []

    async def _scan(_client):
        scans.append(1)
        if len(scans) == 1:
            await asyncio.sleep(0.2)
        return {}

    monkeypatch.setattr(adapter, "_scan_protective_maintenance", _scan)

    async def _drive() -> None:
        first = asyncio.create_task(
            adapter.maintain_protective_stops(force=True)
        )
        await asyncio.sleep(0.05)
        await adapter.maintain_protective_stops(force=True)
        await first

    asyncio.run(_drive())

    assert len(scans) == 2


def test_maintain_protective_stops_reentrancy_returns_quietly(
    monkeypatch,
) -> None:
    """M38: a second call while a pass is in flight returns immediately -
    the dedupe/replaced sets are not safe to mutate from two interleaved
    passes."""
    adapter = _adapter(_FakeTradingClient())
    adapter.account_id = "heal-test-account"
    scans: list[int] = []

    async def _scan(_client):
        scans.append(1)
        if len(scans) == 1:
            await asyncio.sleep(0.2)
        return {}

    monkeypatch.setattr(adapter, "_scan_protective_maintenance", _scan)

    async def _drive() -> None:
        first = asyncio.create_task(
            adapter.maintain_protective_stops(force=True)
        )
        await asyncio.sleep(0.05)
        await adapter.maintain_protective_stops()
        await first

    asyncio.run(_drive())

    assert len(scans) == 1


def test_protective_stop_qty_unreadable_position_alerts(
    monkeypatch, caplog
) -> None:
    """M39: a position whose quantity cannot be read is alerted, never
    silently dropped from the maintenance book."""
    parent, _leg = _expired_entry_parent()
    client = _FakeTradingClient(
        positions=[_FakePosition("NVDA", float("nan"))],
        parents=[parent],
    )
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "position_qty_unreadable" in _caplog_reasons(caplog)


def test_expired_stop_heal_dedupe_key_carries_leg_ids(
    monkeypatch,
) -> None:
    """M40: two skipped legs on the same symbol are two findings - the
    dedupe key carries the leg ids, so a NEW leg alerts again."""
    parent_a, leg_a = _expired_entry_parent()
    leg_a.id = "skipped-leg-a"
    leg_a.filled_qty = 1.0
    parent_b, leg_b = _expired_entry_parent()
    leg_b.id = "skipped-leg-b"
    leg_b.filled_qty = 2.0
    client = _naked_position_client(parents=[parent_a, parent_b])
    audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    _run_heal(adapter)

    skipped = [
        row
        for row in audits
        if row.get("detail", {}).get("reason") == "expired_leg_skipped"
    ]
    assert len(skipped) == 2


def test_expired_stop_heal_dedupe_suppresses_repeat(
    monkeypatch,
) -> None:
    """M41: the same finding on the next pass alerts once per process - the
    expired leg stays in history forever, so without dedupe every tick
    would re-alert it."""
    parent, _leg = _expired_entry_parent()
    client = _naked_position_client(
        parents=[parent], orders=[_working_stop("NVDA", qty=100.0)]
    )
    audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    _run_heal(adapter)
    _run_heal(adapter)

    working = [
        row
        for row in audits
        if row.get("detail", {}).get("reason") == "stop_already_working"
    ]
    assert len(working) == 1


def test_expired_stop_heal_unproven_suppressed_by_working_stop(
    monkeypatch, caplog
) -> None:
    """M45: a canceled stop that cannot be proven aged-out still stays
    silent when a working stop already protects the position - the alert
    exists for a bare position, not a covered one."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="canceled"
    )
    client = _naked_position_client(
        parents=[parent], orders=[_working_stop("NVDA", qty=100.0)]
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "canceled_stop_unproven" not in _caplog_reasons(caplog)
    assert "canceled_stop_unproven" not in _alert_reasons(audits)


def test_expired_stop_heal_unproven_suppressed_by_pending_marker(
    monkeypatch, caplog
) -> None:
    """M45 (marker arm): a pending exit re-protection marker means the exit
    flow owns the symbol - the unproven-cancel alert stays silent."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="canceled"
    )
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        pending_markers=[{"symbol": "NVDA", "signal_id": str(uuid4())}],
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert "canceled_stop_unproven" not in _caplog_reasons(caplog)
    assert "canceled_stop_unproven" not in _alert_reasons(audits)


def test_protective_stop_sell_boundary_is_through_market(
    monkeypatch,
) -> None:
    """M46: a sell stop AT the bid is already through the market (>=, not
    >) - it closes at market rather than placing a stop that fills at once."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=149.0
    )
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "market"
    assert _side_text(request) == "sell"
    assert any(
        row.get("detail", {}).get("outcome") == "closed_at_market"
        for row in audits
    )


def test_protective_stop_short_position_through_market_closes(
    monkeypatch,
) -> None:
    """M47: the through-market rule is symmetric - a buy stop at or below
    the ask on a SHORT position closes at market too."""
    entry_id = str(uuid4())
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_id, leg_status="expired", stop_price=139.0
    )
    leg.side = "buy"
    client = _FakeTradingClient(
        positions=[_FakePosition("NVDA", -135.0)],
        parents=[parent],
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=-135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "market"
    assert _side_text(request) == "buy"
    assert any(
        row.get("detail", {}).get("outcome") == "closed_at_market"
        for row in audits
    )


def test_expired_stop_heal_entry_attributed_stop_is_informational(
    monkeypatch, caplog
) -> None:
    """B4: a working stop attributed to the entry through the leg-order-id
    map (e.g. one the trailing loop amended off a healed order, losing its
    ``-reprotect`` client order id) is informational - no ERROR, no audit,
    no second stop."""
    entry_id = str(uuid4())
    parent, _leg = _expired_entry_parent(entry_signal_id=entry_id)
    amended = _working_stop("NVDA", qty=100.0)
    client = _naked_position_client(parents=[parent], orders=[amended])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    adapter._bracket_leg_order_id_to_signal_id[
        alpaca_module._bracket_leg_key(amended.id)
    ] = entry_id

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert audits == []
    assert not any(
        record.message.startswith("ALERT:") for record in caplog.records
    )


def test_expired_stop_heal_position_covering_stop_is_informational(
    monkeypatch, caplog
) -> None:
    """B4: a working reducing-side stop covering the whole position is
    protection whatever placed it - informational, not an ERROR."""
    parent, _leg = _expired_entry_parent()
    covering = _working_stop("NVDA", qty=135.0)
    client = _naked_position_client(parents=[parent], orders=[covering])
    audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert audits == []
    assert not any(
        record.message.startswith("ALERT:") for record in caplog.records
    )


def test_amend_protective_stop_carries_client_order_id() -> None:
    """B4: the trailing loop's replace must pass the original client order
    id through, or the amended stop loses its ``-reprotect`` attribution."""
    client = _FakeTradingClient()
    adapter = _adapter(client)
    captured: dict = {}

    def _replace(order_id, order_data=None):
        captured["order_id"] = order_id
        captured["order_data"] = order_data
        return SimpleNamespace(
            id="new-stop-id",
            stop_price=order_data.stop_price,
            client_order_id=order_data.client_order_id,
        )

    client.replace_order_by_id = _replace
    stop = ProtectiveStop(
        order_id="old-stop-id",
        symbol="AAPL",
        side="sell",
        stop_price=95.0,
        client_order_id="entry-signal-reprotect-leg-1",
    )

    amended = asyncio.run(adapter.amend_protective_stop(stop, 96.0))

    assert captured["order_id"] == "old-stop-id"
    assert captured["order_data"].client_order_id == (
        "entry-signal-reprotect-leg-1"
    )
    assert amended.client_order_id == "entry-signal-reprotect-leg-1"


def test_bracket_leg_close_reason_labels_reprotect_market_close() -> None:
    """The heal's market close is not a bracket leg: its ``-reprotect``
    client order id books it under its own close reason."""
    order = _FakeOrder(
        "close-1",
        "NVDA",
        "sell",
        order_type="market",
        client_order_id=f"{uuid4()}-reprotect-close-tag",
    )

    assert (
        alpaca_module._bracket_leg_close_reason(order)
        == alpaca_module.BROKER_CLOSE_REASON_ALPACA_REPROTECT_CLOSE
    )


def test_bracket_leg_close_reason_labels_reprotect_stop_limit() -> None:
    """A re-placed stop-limit ``-reprotect`` leg is still a stop leg, not the
    heal's market close."""
    order = _FakeOrder(
        "stop-limit-1",
        "NVDA",
        "sell",
        order_type="stop_limit",
        client_order_id=f"{uuid4()}-reprotect-close-tag",
        stop_price=95.0,
        limit_price=94.0,
    )

    assert (
        alpaca_module._bracket_leg_close_reason(order)
        == alpaca_module.BROKER_CLOSE_REASON_ALPACA_STOP_LEG
    )



# ─── Bundle-96 review pins ──────────────────────────────────────────────────
#
# B-new-1..B-new-4 plus the should-fix/nits from the Opus bundle-96 review of
# #435: unique close client order ids with a verified lookup answer,
# superseded heal-candidate collapse, per-incident alert identity, the
# whole-group departure wait, the OCO group membership, and the
# quote/session gate on replacing a WORKING stop.


def _through_market_close_with_working_order(
    monkeypatch, *, cancel_settles: bool = True
):
    """Decision-2 close scenario plus one working buy-side limit order."""
    client, adapter, audits, entry_id = _through_market_close_setup(monkeypatch)
    bid_order = _FakeOrder(
        "bid-1",
        "NVDA",
        "buy",
        order_type="limit",
        qty=135.0,
        limit_price=140.0,
        status="new",
    )
    client.orders.append(bid_order)
    client.cancel_settles = cancel_settles
    return client, adapter, audits, entry_id, bid_order


def test_heal_close_rejects_dead_looked_up_order(monkeypatch) -> None:
    """B-new-1: a ``client_order_id`` lookup that answers with a DEAD order -
    the earlier attempt the broker already canceled - must not be adopted as
    the close. Only a live order matching the submit (market, reducing side,
    qty) counts; anything else is ``heal_close_outcome_unknown``."""
    client, adapter, audits, _entry_id = _through_market_close_setup(
        monkeypatch
    )
    dead_close = _FakeOrder(
        "dead-close-1",
        "NVDA",
        "sell",
        order_type="market",
        qty=135.0,
        status="canceled",
    )

    def _lost_submit(order_data):
        raise RuntimeError("client_order_id must be unique")

    client.submit_order = _lost_submit
    client.get_order_by_client_id = lambda _coid: dead_close

    _run_heal(adapter)

    assert not any(
        row.get("detail", {}).get("outcome") == "closed_at_market"
        for row in audits
    )
    assert "heal_close_outcome_unknown" in _alert_reasons(audits)
    assert client.positions


def test_heal_close_rejects_non_market_looked_up_order(monkeypatch) -> None:
    """B-new-1 duplicate-coid case: the lookup answers with a LIVE re-placed
    stop order (``new``, not dead) - a stop is not the market close that was
    submitted, so the order TYPE check alone must reject it."""
    client, adapter, audits, entry_id = _through_market_close_setup(
        monkeypatch
    )
    old_stop = _FakeOrder(
        "old-stop-1",
        "NVDA",
        "sell",
        order_type="stop",
        qty=135.0,
        stop_price=144.89,
        status="new",
    )
    old_stop.client_order_id = f"{entry_id}-reprotect-close-lost-leg-1"
    seen_coids: list[str] = []

    def _lost_submit(order_data):
        seen_coids.append(str(getattr(order_data, "client_order_id", "")))
        raise RuntimeError("client_order_id must be unique")

    client.submit_order = _lost_submit
    client.get_order_by_client_id = lambda _coid: old_stop

    _run_heal(adapter)

    assert seen_coids, "the close submit must still have been attempted"
    # The close coid is unique per attempt and still parses as ours.
    assert all("-reprotect-close-" in coid for coid in seen_coids)
    assert alpaca_module._reprotect_entry_candidate(seen_coids[0]) == entry_id
    assert not any(
        row.get("detail", {}).get("outcome") == "closed_at_market"
        for row in audits
    )
    assert "heal_close_outcome_unknown" in _alert_reasons(audits)
    # The dead stop's id must not be registered as the close's attribution.
    assert "old-stop-1" not in adapter._bracket_leg_order_id_to_signal_id


def test_heal_close_lookup_404_is_place_failed(monkeypatch) -> None:
    """C7: a 404 from the client-order-id lookup is a PROVEN absence - the
    submit really did not land - so the reason is ``heal_close_place_failed``,
    not ``heal_close_outcome_unknown``."""
    client, adapter, audits, _entry_id = _through_market_close_setup(
        monkeypatch
    )

    def _lost_submit(order_data):
        raise RuntimeError("response lost")

    def _not_found(_coid):
        raise APIError(
            '{"code": 404, "message": "not found"}',
            http_error=SimpleNamespace(
                response=SimpleNamespace(status_code=404)
            ),
        )

    client.submit_order = _lost_submit
    client.get_order_by_client_id = _not_found

    _run_heal(adapter)

    assert "heal_close_place_failed" in _alert_reasons(audits)
    assert "heal_close_outcome_unknown" not in _alert_reasons(audits)


def test_heal_close_audit_lists_cancelled_orders(monkeypatch) -> None:
    """The cancel-all on close stays, but the success audit and alert name
    every order it canceled (id and side) - a silently dropped working order
    of another deployment must be visible."""
    client, adapter, audits, _entry_id, bid_order = (
        _through_market_close_with_working_order(monkeypatch)
    )
    bid_order.client_order_id = "other-deployment-entry-1"

    _run_heal(adapter)

    assert "bid-1" in client.cancelled
    rows = [
        row
        for row in audits
        if row.get("detail", {}).get("outcome") == "closed_at_market"
    ]
    assert len(rows) == 1
    cancelled = rows[0]["detail"].get("cancelled_orders") or []
    assert {"order_id": "bid-1", "side": "buy"} in [
        {"order_id": str(item.get("order_id")), "side": str(item.get("side"))}
        for item in cancelled
    ]
    # N-2: the client order id rides along so the operator can map the
    # canceled order to its deployment without a broker lookup.
    bid_entry = next(
        item for item in cancelled if item.get("order_id") == "bid-1"
    )
    assert bid_entry.get("client_order_id") == "other-deployment-entry-1"


def test_heal_close_failure_alerts_again_for_a_new_leg(
    monkeypatch, caplog
) -> None:
    """B-new-3: close-failure alerts dedupe per INCIDENT (the lost leg), not
    per symbol for the process lifetime - a second, unrelated lost leg on
    the same symbol alerts again."""
    entry_id = str(uuid4())
    parent_a, leg_a = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    leg_a.id = "lost-leg-a"
    client_a = _naked_position_client(parents=[parent_a])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
    )

    def _lost_submit(order_data):
        raise RuntimeError("response lost")

    def _lookup_miss(_coid):
        raise RuntimeError("lookup failed")

    client_a.submit_order = _lost_submit
    client_a.get_order_by_client_id = _lookup_miss
    adapter._trading_client = client_a

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    parent_b, leg_b = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    leg_b.id = "lost-leg-b"
    client_b = _naked_position_client(parents=[parent_b])
    client_b.submit_order = _lost_submit
    client_b.get_order_by_client_id = _lookup_miss
    adapter._trading_client = client_b

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    unknown = [
        row
        for row in audits
        if row.get("detail", {}).get("reason") == "heal_close_outcome_unknown"
    ]
    assert len(unknown) == 2
    leg_keys = {
        tuple(row["detail"].get("leg_order_ids") or ()) for row in unknown
    }
    assert ("lost-leg-a",) in leg_keys
    assert ("lost-leg-b",) in leg_keys


def test_heal_market_closed_alert_carries_the_lost_leg(
    monkeypatch,
) -> None:
    """B-new-3: ``heal_market_closed`` also keys on the lost leg so a new
    incident on the same symbol alerts again."""
    entry_id = str(uuid4())
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=150.0
    )
    leg.id = "lost-leg-closed"
    client = _naked_position_client(parents=[parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        entry_signal_id=entry_id,
        quote_bid=149.0,
        quote_ask=149.5,
        market_state="closed",
    )
    adapter._trading_client = client

    _run_heal(adapter)

    rows = [
        row
        for row in audits
        if row.get("detail", {}).get("reason") == "heal_market_closed"
    ]
    assert len(rows) == 1
    assert rows[0]["detail"].get("leg_order_ids") == ["lost-leg-closed"]


def _healed_chain_client(
    *,
    entry_id: str,
    leg_id: str,
    r1_id: str,
    r1_status: str,
    r2: _FakeOrder | None,
    r1_aged_cancel: bool = False,
) -> _FakeTradingClient:
    """Lost leg ``leg_id`` plus its canceled heal ``r1_id`` (coid
    ``{entry}-reprotect-{leg_id}``) and optionally the working ``r2``."""
    parent, leg = _expired_entry_parent(entry_signal_id=entry_id)
    leg.id = leg_id
    r1 = _FakeOrder(
        r1_id,
        "NVDA",
        "sell",
        order_type="stop",
        qty=135.0,
        stop_price=144.89,
        status=r1_status,
        client_order_id=f"{entry_id}-reprotect-{leg_id}",
    )
    if r1_aged_cancel:
        created = datetime.now(timezone.utc) - timedelta(days=91)
        expiry = created + timedelta(days=90)
        r1.created_at = created
        r1.submitted_at = created
        r1.canceled_at = expiry + timedelta(hours=1)
    orders = [r1]
    if r2 is not None:
        orders.append(r2)
    return _naked_position_client(parents=[parent], orders=orders)


def test_healed_then_replaced_stop_is_informational(monkeypatch, caplog) -> None:
    """B-new-2: leg L healed to R1, R1 replaced by working R2. Both L (still
    in ``status=all`` history) and R1 (canceled by our replace) read ``lost``;
    L is superseded by R1's coid, and R2 already protects the position - so
    the pass is informational: no ERROR, no audit row, no submit."""
    entry_id = str(uuid4())
    r2 = _working_stop("NVDA", qty=135.0)
    r2.id = "r2-order-id"
    r2.client_order_id = f"{entry_id}-reprotect-r1-order-id"
    client = _healed_chain_client(
        entry_id=entry_id,
        leg_id="lost-leg-1",
        r1_id="r1-order-id",
        r1_status="canceled",
        r2=r2,
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    adapter._heal_replaced_order_ids.add("r1-order-id")

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.submitted == []
    assert audits == []
    assert not any(
        record.message.startswith("ALERT:") for record in caplog.records
    )


def test_healed_lost_stop_aged_cancel_heals_again(monkeypatch) -> None:
    """B-new-2 naked case: L healed to R1, then R1 died to the aged-order
    cancel and the replacement FAILED - the position is naked. The superseded
    L must not make the heal refuse as ambiguous: R1 is the live link and a
    new GTC stop goes in under ``{entry}-reprotect-{r1}``."""
    entry_id = str(uuid4())
    client = _healed_chain_client(
        entry_id=entry_id,
        leg_id="lost-leg-1",
        r1_id="r1-order-id",
        r1_status="canceled",
        r2=None,
        r1_aged_cancel=True,
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "stop"
    assert _tif_text(request) == "gtc"
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-r1-order-id"
    )
    assert any(
        row.get("detail", {}).get("outcome") == "stop_replaced"
        for row in audits
    )


def test_expiring_bracket_stop_waits_for_pending_cancel_tp(monkeypatch) -> None:
    """R1: the departure wait covers EVERY group member. The take-profit leg
    stuck in ``pending_cancel`` still reserves the quantity, so no OCO
    replacement may be submitted while it remains."""
    (
        client,
        adapter,
        audits,
        _parent,
        _stop_leg,
        tp_leg,
    ) = _expiring_bracket_group_setup(monkeypatch)
    real_cancel = client.cancel_order_by_id

    def _cancel_then_stick_tp(order_id):
        real_cancel(order_id)
        if order_id == "bracket-stop-1":
            # The TP's cancel was accepted but has not settled: it still
            # rests and still reserves the position's quantity.
            tp_leg.status = "pending_cancel"

    client.cancel_order_by_id = _cancel_then_stick_tp

    _run_heal(adapter)

    assert client.submitted == []
    assert "replace_cancel_pending" in _alert_reasons(audits)


def _expiring_oco_group_setup(monkeypatch, *, parent_status: str = "new"):
    """An ``oco`` parent (the re-placed protection pair) whose stop leg is
    inside the aged-cancel lead window."""
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    stop_leg = _FakeOrder(
        "oco-stop-1",
        "",
        "sell",
        order_type="stop",
        order_class="oco",
        qty=135.0,
        stop_price=141.0,
        status="held",
    )
    stop_leg.created_at = created
    stop_leg.submitted_at = created
    oco_parent = _FakeOrder(
        "oco-parent-1",
        "NVDA",
        "sell",
        order_type="limit",
        order_class="oco",
        qty=135.0,
        limit_price=160.0,
        status=parent_status,
        legs=[stop_leg],
        client_order_id=entry_id,
    )
    client = _FakeTradingClient(
        positions=[_FakePosition("NVDA", 135.0)],
        orders=[oco_parent],
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    return client, adapter, audits, entry_id, oco_parent, stop_leg


@pytest.mark.parametrize("faithful_leg_nesting", [False, True])
def test_expiring_oco_stop_leg_replaces_group_as_oco(
    monkeypatch, faithful_leg_nesting
) -> None:
    """R3: the ``oco`` parent IS the take-profit order, so it is a group
    member - a second-cycle replace of its stop leg re-places stop+TP as one
    ``oco`` order, not a lone stop that drops the exit target."""
    (
        client,
        adapter,
        _audits,
        entry_id,
        _oco_parent,
        _stop_leg,
    ) = _expiring_oco_group_setup(monkeypatch)

    # True is the real broker: the held leg shows only under its parent.
    client.faithful_leg_nesting = faithful_leg_nesting
    _run_heal(adapter)

    assert client.cancelled == ["oco-stop-1"]
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    take_profit = getattr(request, "take_profit", None)
    stop_loss = getattr(request, "stop_loss", None)
    assert take_profit is not None
    assert float(take_profit.limit_price) == pytest.approx(160.0)
    assert stop_loss is not None
    assert float(stop_loss.stop_price) == pytest.approx(141.0)
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-oco-stop-1"
    )


def test_oco_stop_leg_aged_cancel_heals(monkeypatch) -> None:
    """S1: an ``oco`` parent counts as filled for its stop leg, so a leg the
    aged-order policy canceled is ``lost`` and heals like any other."""
    created = datetime.now(timezone.utc) - timedelta(days=91)
    expiry = created + timedelta(days=90)
    client, adapter, audits, _entry_id, _parent, stop_leg = (
        _expiring_oco_group_setup(monkeypatch, parent_status="canceled")
    )
    stop_leg.status = "canceled"
    stop_leg.created_at = created
    stop_leg.submitted_at = created
    stop_leg.canceled_at = expiry + timedelta(hours=1)

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "stop"
    assert _tif_text(request) == "gtc"
    assert any(
        row.get("detail", {}).get("outcome") == "stop_replaced"
        for row in audits
    )


def test_heal_close_waits_for_pending_cancels(monkeypatch) -> None:
    """C3/M21: the close is submitted only after EVERY working order has
    provably left the book - a ``pending_cancel`` order still reserves the
    quantity the close needs."""
    client, adapter, audits, _entry_id, _bid_order = (
        _through_market_close_with_working_order(
            monkeypatch, cancel_settles=False
        )
    )

    _run_heal(adapter)

    assert client.submitted == []
    assert client.positions
    assert "heal_close_cancel_pending" in _alert_reasons(audits)


def test_oco_replace_learns_leg_ids_via_nested_lookup(monkeypatch) -> None:
    """R10: the OCO submit response carries no legs, so the adapter must
    re-read the order nested and learn the stop leg's broker id for fill
    attribution."""
    (
        client,
        adapter,
        _audits,
        parent,
        _stop_leg,
        _tp_leg,
    ) = _expiring_bracket_group_setup(monkeypatch)
    entry_id = str(parent.client_order_id)
    real_get_order_by_id = client.get_order_by_id

    def _get_order_by_id(order_id, request=None):
        return real_get_order_by_id(order_id)

    client.get_order_by_id = _get_order_by_id

    _run_heal(adapter)

    oco_parent = next(
        order
        for order in client.orders
        if _class_text(order) == "oco"
    )
    leg = _order_legs(oco_parent)[0]
    leg_key = alpaca_module._bracket_leg_key(getattr(leg, "id", None))
    assert leg_key is not None
    assert (
        adapter._bracket_leg_order_id_to_signal_id.get(leg_key) == entry_id
    )


def test_expiring_bracket_stop_ignores_wrong_side_take_profit(
    monkeypatch,
) -> None:
    """R5: a non-stop group member on the ENTRY side is not a take-profit -
    the replacement is a lone stop, not an OCO carrying a buy 'exit'."""
    (
        client,
        adapter,
        _audits,
        _parent,
        _stop_leg,
        tp_leg,
    ) = _expiring_bracket_group_setup(monkeypatch)
    tp_leg.side = "buy"

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) != "oco"
    assert _type_text(request) == "stop"


def test_expiring_bracket_stop_ignores_dead_take_profit_sibling(
    monkeypatch,
) -> None:
    """R6: a take-profit sibling that already left the book is not restored -
    only a still-working TP price makes the replacement an OCO."""
    (
        client,
        adapter,
        _audits,
        _parent,
        _stop_leg,
        tp_leg,
    ) = _expiring_bracket_group_setup(monkeypatch)
    tp_leg.status = "canceled"
    client.orders = [order for order in client.orders if order is not tp_leg]

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) != "oco"
    assert _type_text(request) == "stop"


def test_expiring_stop_replace_defers_on_unusable_quote(
    monkeypatch, caplog
) -> None:
    """Should-fix: replacing a WORKING stop has five days of lead, so an
    unusable quote defers silently - it must NOT cancel working protection
    on a guess (the place-anyway rule is for naked positions only)."""
    client, adapter, audits, _parent, _expiring = _expiring_replace_setup(
        monkeypatch
    )

    async def _stale_quote(_symbol: str):
        return alpaca_module.LiveQuote(
            bid=149.0,
            ask=149.5,
            timestamp=datetime.now(timezone.utc) - timedelta(seconds=120),
        )

    monkeypatch.setattr(adapter, "get_quote", _stale_quote)

    with caplog.at_level("INFO"):
        _run_heal(adapter)

    assert "expiring-stop-1" not in client.cancelled
    assert client.submitted == []
    assert not any(
        record.message.startswith("ALERT:") for record in caplog.records
    )
    assert audits == []


def test_expiring_stop_replace_unreadable_position_alerts(
    monkeypatch, caplog
) -> None:
    """Nit: the post-cancel position re-read happens AFTER the old stop is
    gone - an unreadable quantity is a naked position and must alert, not
    return silently."""
    client, adapter, audits, parent, expiring = _expiring_replace_setup(
        monkeypatch
    )

    async def _unreadable(_symbol: str):
        raise ValueError("broker position qty is unparseable")

    # ``_verify_heal_context`` never calls this; the only read inside
    # ``_replace_expiring_stop`` is the post-cancel re-read.
    monkeypatch.setattr(adapter, "_symbol_position_qty", _unreadable)

    with caplog.at_level("ERROR"):
        asyncio.run(
            adapter._replace_expiring_stop(
                client, "NVDA", (135.0, "sell"), [(parent, expiring)]
            )
        )

    assert "expiring-stop-1" in client.cancelled
    assert client.submitted == []
    assert "replace_position_unreadable" in _alert_reasons(audits)


def test_expiring_stop_failed_oco_alerts_take_profit_dropped(
    monkeypatch,
) -> None:
    """Nit: when the OCO replacement fails, ``_restore_stop`` puts only the
    stop back - the take-profit is gone for good and gets its own reason."""
    (
        client,
        adapter,
        audits,
        _parent,
        _stop_leg,
        _tp_leg,
    ) = _expiring_bracket_group_setup(monkeypatch)
    real_submit = client.submit_order
    calls = {"n": 0}

    def _flaky_submit(order_data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("lost response")
        return real_submit(order_data)

    client.submit_order = _flaky_submit

    _run_heal(adapter)

    assert "take_profit_dropped" in _alert_reasons(audits)


# ─── Bundle-97 review pins ──────────────────────────────────────────────────
#
# One killing test per surviving mutant of the #435 round-3 sweep: per-attempt
# close client order ids, every ``_heal_close_order_matches`` clause on a LIVE
# looked-up order, the realistic bracket->OCO->aged-cancel supersede chain,
# the working-stop covers pre-check, the foreign-coid proof, the cycle
# fallback, and the crypto structural-quote WARNING.


def test_heal_close_attempts_use_distinct_client_order_ids(monkeypatch) -> None:
    """S-1a / N1b: every close attempt submits under a FRESH client order id.
    A constant nonce would make a second attempt's lost-submit lookup answer
    with the first attempt's already-dead order."""
    client, adapter, _audits, entry_id = _through_market_close_setup(
        monkeypatch
    )
    seen_coids: list[str] = []

    def _lost_submit(order_data):
        seen_coids.append(str(getattr(order_data, "client_order_id", "")))
        raise RuntimeError("response lost")

    def _lookup_miss(_coid):
        raise RuntimeError("lookup failed")

    client.submit_order = _lost_submit
    client.get_order_by_client_id = _lookup_miss

    _run_heal(adapter)
    _run_heal(adapter)

    assert len(seen_coids) == 2
    assert seen_coids[0] != seen_coids[1]
    for coid in seen_coids:
        assert "-reprotect-close-" in coid
        assert alpaca_module._reprotect_entry_candidate(coid) == entry_id


@pytest.mark.parametrize(
    "overrides",
    [
        {"side": "buy"},
        {"qty": 100.0},
        {"symbol": "AAPL"},
    ],
    ids=["wrong_side", "wrong_qty", "wrong_symbol"],
)
def test_heal_close_rejects_mismatched_live_market_order(
    monkeypatch, overrides
) -> None:
    """S-1c / N5+N6+N7: a LIVE market order answering the client-order-id
    lookup that mismatches the close on side, quantity or symbol is NOT this
    close - ``heal_close_outcome_unknown``, nothing adopted, nothing
    attributed."""
    client, adapter, audits, _entry_id = _through_market_close_setup(
        monkeypatch
    )
    fields = {"symbol": "NVDA", "side": "sell", "qty": 135.0, **overrides}
    looked_up = _FakeOrder(
        "close-foreign-1",
        fields["symbol"],
        fields["side"],
        order_type="market",
        qty=fields["qty"],
        status="new",
    )

    def _lost_submit(order_data):
        raise RuntimeError("response lost")

    client.submit_order = _lost_submit
    client.get_order_by_client_id = lambda _coid: looked_up

    _run_heal(adapter)

    assert "heal_close_outcome_unknown" in _alert_reasons(audits)
    assert not any(
        row.get("detail", {}).get("outcome") == "closed_at_market"
        for row in audits
    )
    assert client.positions
    assert (
        alpaca_module._bracket_leg_key("close-foreign-1")
        not in adapter._bracket_leg_order_id_to_signal_id
    )


def test_bracket_to_oco_aged_cancel_chain_collapses_and_heals(
    monkeypatch,
) -> None:
    """S-2a / B2c: the realistic second-cycle chain - bracket leg L was
    canceled by our day-85 replace, the OCO re-place R2 carries
    ``{entry}-reprotect-L`` on its PARENT, and R2's stop leg then died to the
    aged cancel. L and R2's leg are both ``lost``; the chain must collapse to
    R2's leg (the carrier is the parent for legs) and place one GTC stop."""
    entry_id = str(uuid4())
    parent, leg = _expired_entry_parent(
        entry_signal_id=entry_id, order_class="bracket", leg_status="canceled"
    )
    leg.id = "lost-leg-L"
    created = datetime.now(timezone.utc) - timedelta(days=91)
    expiry = created + timedelta(days=90)
    stop_leg = _FakeOrder(
        "oco-stop-9",
        "",
        "sell",
        order_type="stop",
        order_class="oco",
        qty=135.0,
        stop_price=141.0,
        status="canceled",
    )
    stop_leg.created_at = created
    stop_leg.submitted_at = created
    stop_leg.canceled_at = expiry + timedelta(hours=1)
    oco_parent = _FakeOrder(
        "oco-parent-9",
        "NVDA",
        "sell",
        order_type="limit",
        order_class="oco",
        qty=135.0,
        limit_price=160.0,
        status="canceled",
        legs=[stop_leg],
        client_order_id=f"{entry_id}-reprotect-lost-leg-L",
    )
    client = _naked_position_client(parents=[parent], orders=[oco_parent])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    adapter._heal_replaced_order_ids.add("lost-leg-L")

    _run_heal(adapter)

    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _type_text(request) == "stop"
    assert _tif_text(request) == "gtc"
    assert str(getattr(request, "client_order_id", "")).startswith(
        f"{entry_id}-reprotect-oco-stop-9"
    )
    assert any(
        row.get("detail", {}).get("outcome") == "stop_replaced"
        for row in audits
    )
    assert "ambiguous_lost_stop_orders" not in _alert_reasons(audits)


def test_ambiguous_lost_candidates_with_covering_stop_is_informational(
    monkeypatch, caplog
) -> None:
    """S-2b / B2b: two NON-chained lost candidates would refuse as ambiguous,
    but a working stop already covers the whole position - the pre-check
    answers informational: INFO only, no alert, no audit row, no submit."""
    entry_id = str(uuid4())
    parent_a, _leg_a = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=140.0
    )
    parent_b, _leg_b = _expired_entry_parent(
        entry_signal_id=entry_id, stop_price=144.89
    )
    covering = _working_stop("NVDA", qty=135.0)
    client = _naked_position_client(
        parents=[parent_a, parent_b], orders=[covering]
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    with caplog.at_level("INFO"):
        _run_heal(adapter)

    assert client.submitted == []
    assert audits == []
    assert not any(
        record.message.startswith("ALERT:") for record in caplog.records
    )
    assert any(
        "already" in record.message and "protected" in record.message
        for record in caplog.records
        if record.levelno == logging.INFO
    )


def test_foreign_reprotect_coid_does_not_supersede_lost_candidate(
    monkeypatch,
) -> None:
    """S-2c / B2e: ``notauuid-reprotect-{leg}`` lacks the leading entry UUID
    ``_reprotect_entry_candidate`` demands, so it must NOT supersede the leg
    it names - both candidates stay and the heal refuses as ambiguous."""
    entry_id = str(uuid4())
    parent_a, leg_a = _expired_entry_parent(entry_signal_id=entry_id)
    leg_a.id = "victim-leg"
    parent_b, _leg_b = _expired_entry_parent(entry_signal_id=entry_id)
    parent_b.client_order_id = "notauuid-reprotect-victim-leg"
    client = _naked_position_client(parents=[parent_a, parent_b])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client

    _run_heal(adapter)

    assert client.submitted == []
    assert "ambiguous_lost_stop_orders" in _alert_reasons(audits)


def test_collapse_superseded_candidates_cycle_keeps_all(monkeypatch) -> None:
    """N-3 / B2d: a supersede cycle cannot arise from real client order ids,
    but if one ever did the collapse must refuse (``kept or found``) rather
    than collapse to nothing."""
    entry_id = str(uuid4())
    order_a = _FakeOrder(
        "a-id",
        "NVDA",
        "sell",
        order_type="stop",
        client_order_id=f"{entry_id}-reprotect-b-id",
    )
    order_b = _FakeOrder(
        "b-id",
        "NVDA",
        "sell",
        order_type="stop",
        client_order_id=f"{entry_id}-reprotect-a-id",
    )
    found = [(None, order_a), (None, order_b)]
    _audits, adapter = _patch_heal_ledger(monkeypatch, ledger_qty=135.0)

    result = adapter._collapse_superseded_heal_candidates(found)

    assert result == found


def test_expiring_stop_replace_warns_once_on_structural_quote_gap(
    monkeypatch, caplog
) -> None:
    """S-3: ``get_quote`` is stock-only, so a crypto stop's proactive replace
    can NEVER get a usable quote - the deferral is structural, not transient.
    It logs WARNING once per order (not every pass) and still touches
    nothing."""
    symbol = "BTC/USD"
    entry_id = str(uuid4())
    created = datetime.now(timezone.utc) - timedelta(days=86)
    expiring = _working_stop(symbol, qty=0.5)
    expiring.id = "crypto-expiring-stop-1"
    expiring.stop_price = 90_000.0
    expiring.created_at = created
    expiring.submitted_at = created
    parent, _leg = _expired_entry_parent(
        symbol=symbol, entry_signal_id=entry_id, leg_status="filled"
    )
    client = _FakeTradingClient(
        positions=[_FakePosition(symbol, 0.5)],
        parents=[parent],
        orders=[expiring],
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=0.5,
        entry_signal_id=entry_id,
        symbol=symbol,
    )
    adapter._trading_client = client

    async def _no_stock_quote(_symbol: str):
        raise RuntimeError("get_quote is stock-only (IEX)")

    monkeypatch.setattr(adapter, "get_quote", _no_stock_quote)

    with caplog.at_level("INFO"):
        _run_heal(adapter)
        _run_heal(adapter)

    assert "crypto-expiring-stop-1" not in client.cancelled
    assert client.submitted == []
    assert audits == []
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "deferring replacement" in record.message
    ]
    assert len(warnings) == 1


def test_expiring_stop_replace_equity_quote_gap_stays_info(
    monkeypatch, caplog
) -> None:
    """The WARNING is for the STRUCTURAL crypto gap only: an equity quote
    outage is transient, so the same deferral logs INFO and never WARNING -
    a later pass can fix it."""
    client, adapter, audits, _parent, _expiring = _expiring_replace_setup(
        monkeypatch
    )

    async def _quote_outage(_symbol: str):
        raise RuntimeError("quote feed unavailable")

    monkeypatch.setattr(adapter, "get_quote", _quote_outage)

    with caplog.at_level("INFO"):
        _run_heal(adapter)
        _run_heal(adapter)

    assert "expiring-stop-1" not in client.cancelled
    assert client.submitted == []
    assert audits == []
    assert not any(
        record.levelno == logging.WARNING
        and "deferring replacement" in record.message
        for record in caplog.records
    )
    assert any(
        record.levelno == logging.INFO
        and "deferring replacement" in record.message
        for record in caplog.records
    )


def test_heal_close_client_order_id_never_truncates_the_nonce() -> None:
    """Pre-mortem severe: the 128-char cap must cut only the trailing tag,
    never the entry prefix, marker or per-attempt nonce - otherwise two
    attempts could share a client order id."""
    entry_id = str(uuid4())
    coid = alpaca_module._heal_close_client_order_id(entry_id, "x" * 500)

    assert len(coid) <= 128
    assert coid.startswith(f"{entry_id}-reprotect-close-")
    assert alpaca_module._reprotect_entry_candidate(coid) == entry_id
    # The nonce (12 hex chars between ``-close-`` and the tag) survived.
    nonce = coid.split("-close-", 1)[1][:12]
    assert len(nonce) == 12
    assert all(c in "0123456789abcdef" for c in nonce)
    # A second attempt gets a different id.
    assert alpaca_module._heal_close_client_order_id(entry_id, "x" * 500) != coid


def test_heal_close_client_order_id_refuses_an_overlong_prefix() -> None:
    """An entry id so long the prefix alone cannot fit is refused rather
    than silently re-keyed."""
    with pytest.raises(ValueError, match="client order id prefix"):
        alpaca_module._heal_close_client_order_id("e" * 200, "tag")


def test_heal_close_overlong_entry_id_cancels_and_submits_nothing(
    monkeypatch, caplog
) -> None:
    """The coid refusal must fire BEFORE the cancel-all: an entry id too
    long for the 128-char cap leaves every working order untouched, submits
    nothing, and alerts a specific heal-close reason with the leg ids -
    not the generic ``heal_error`` the per-symbol handler would raise."""
    overlong_entry = "e" * 200
    parent, _leg = _expired_entry_parent(
        entry_signal_id="not-a-signal-id", stop_price=150.0
    )
    # A working BUY-side limit is not protection and not an exit in flight,
    # so the heal reaches the close path - where its cancel-all would run
    # if the coid were still built after it.
    bid_order = _FakeOrder(
        "bid-1",
        "NVDA",
        "buy",
        order_type="limit",
        qty=135.0,
        limit_price=140.0,
        status="new",
    )
    client = _naked_position_client(parents=[parent], orders=[bid_order])
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=135.0,
        open_lots=[_heal_lot(signal_id=overlong_entry)],
        quote_bid=149.0,
        quote_ask=149.5,
    )
    adapter._trading_client = client

    with caplog.at_level("ERROR"):
        _run_heal(adapter)

    assert client.cancelled == []
    assert client.submitted == []
    assert client.positions
    reasons = _alert_reasons(audits)
    assert "heal_close_place_failed" in reasons
    assert "heal_error" not in reasons
    row = next(
        row
        for row in audits
        if row.get("detail", {}).get("reason") == "heal_close_place_failed"
    )
    assert row["detail"].get("leg_order_ids")
    assert row["detail"].get("entry_signal_id") == overlong_entry


# ─── #362: position reads are reconciled against the working book ──────────


def _flat_marker_row(**overrides) -> dict:
    return _reprotect_row(
        {"side": "sell", "stop_price": 190.0, "take_profit_price": 210.0},
        broker_order_id="exit-1",
        **overrides,
    )


def test_flat_marker_is_cleared_despite_an_unrelated_working_entry(
    monkeypatch,
) -> None:
    """An unrelated order on the symbol does not keep a flat marker alive.

    The position reads flat and the marker's own exit order is done, but a
    *different* signal's entry still works. The old "any order on the
    symbol" rule kept the stale marker pending; when that entry later
    filled, recovery could re-place the OLD marker's stop/TP on the NEW
    position. Only orders belonging to the marker itself keep it now
    (#367 review).
    """
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="entry-new",
                symbol="AAPL",
                side="buy",
                order_type="limit",
                qty=5.0,
                limit_price=195.0,
                status="new",
                client_order_id=str(uuid4()),
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(monkeypatch, [_flat_marker_row()])
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert client.submitted == []
    assert cleared == ["sig-1"]


def test_flat_marker_is_cleared_once_the_book_is_quiet(monkeypatch) -> None:
    """Flat position AND no working order on the symbol: the marker is spent."""
    client = _FakeTradingClient(orders=[], positions=[])
    adapter = _adapter(client)
    _patch_pending_reprotections(monkeypatch, [_flat_marker_row()])
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == ["sig-1"]


def test_full_fill_marker_is_kept_while_an_entry_can_still_fill(
    monkeypatch,
) -> None:
    """The exit filled terminal+full, but a working entry can still grow
    the position: the marker is the only record of the remainder's
    protection, so it stays pending (#362)."""
    client = _FakeTradingClient(
        orders=[
            *_filled_bracket(),
            _FakeOrder(
                id="entry-1",
                symbol="AAPL",
                side="buy",
                order_type="limit",
                qty=5.0,
                limit_price=195.0,
                status="new",
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    # The exit and the re-place went through; only the marker spend is held.
    assert client.positions[0].qty == pytest.approx(6.0)
    assert cleared == []


def test_full_fill_marker_is_kept_when_the_position_outgrew_the_plan(
    monkeypatch,
) -> None:
    """A fill already landed: the position no longer matches the planned
    remainder, so terminal+full on the exit order is not enough to spend
    the marker (#362)."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])
    cleared = _patch_marker_clears(monkeypatch)
    calls = {"n": 0}

    async def _qty(symbol: str) -> float | None:
        calls["n"] += 1
        # Plan and the in-lock release check see 10; the marker-clear
        # re-read sees the position an entry fill already grew to 16.
        return 10.0 if calls["n"] <= 2 else 16.0

    monkeypatch.setattr(adapter, "_symbol_position_qty", _qty)

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    assert cleared == []


def test_full_fill_marker_is_cleared_when_position_and_book_settle(
    monkeypatch,
) -> None:
    """Terminal+full exit, remainder matches the plan, book quiet: spent."""
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    assert len(cleared) == 1


# ─── bundle-40 review: tighten the #362 marker-clear checks ────────────────


def test_clear_check_reads_the_book_before_the_position(monkeypatch) -> None:
    """A fill landing during the book listing must be seen by the position read.

    The old order - position first, listings after - let an entry fill and
    vanish from the book between the two reads: the stale position still
    matched the plan and the marker was spent over a grown position. The
    listings now run first and the position is re-read last, so the fill is
    reflected in ``current`` and the marker stays (#367 review).
    """
    entry = _FakeOrder(
        id="entry-1",
        symbol="AAPL",
        side="buy",
        order_type="limit",
        qty=5.0,
        limit_price=195.0,
        status="new",
    )
    position = _FakePosition("AAPL", 6.0)
    client = _FakeTradingClient(orders=[entry], positions=[position])
    calls: list[str] = []
    original_get_orders = client.get_orders

    def _get_orders(filter=None):  # noqa: A002 - mirrors alpaca-py
        calls.append("orders")
        # The working entry fills and leaves the book during the listing.
        client.orders = [order for order in client.orders if order is not entry]
        position.qty = 11.0
        return original_get_orders(filter)

    def _get_positions():
        calls.append("positions")
        return list(client.positions)

    client.get_orders = _get_orders  # type: ignore[method-assign]
    client.get_all_positions = _get_positions  # type: ignore[method-assign]
    adapter = _adapter(client)
    plan = {"symbol": "AAPL", "side": "sell", "reprotect_qty": 6.0}

    safe = asyncio.run(adapter._exit_marker_clear_is_safe(client, plan))

    assert safe is False
    assert calls.index("orders") < calls.index("positions")


def test_flat_marker_is_kept_while_its_own_exit_order_works(monkeypatch) -> None:
    """The marker's own exit order still working keeps the marker pending."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-1",
                symbol="AAPL",
                side="sell",
                order_type="limit",
                qty=10.0,
                limit_price=200.0,
                status="new",
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(monkeypatch, [_flat_marker_row()])
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == []


def test_flat_marker_is_kept_while_its_recorded_protection_works(
    monkeypatch,
) -> None:
    """Protection the marker itself recorded still working keeps it pending.

    A reduce-side order firing on a flat book opens the opposite position,
    so marker-owned protection is exactly the case the flat check exists for.
    """
    marker = {
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "entry_signal_id": "entry-1",
        "protection": [
            {"order_id": "prot-1", "cancel_ids": ["prot-1"], "qty": 6.0}
        ],
    }
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="prot-1",
                symbol="AAPL",
                side="sell",
                order_type="stop",
                qty=6.0,
                stop_price=190.0,
                status="new",
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch, [_reprotect_row(marker, broker_order_id="exit-1")]
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == []


def test_flat_branch_reads_the_book_before_the_position(monkeypatch) -> None:
    """The flat branch lists the book BEFORE reading the position (#367 review).

    A marker-owned order that fills during the listing reopens the position:
    read position-first, the stale flat answer spends the marker over a live
    position; listed first, the position read sees the reopen and the marker
    stays for the re-protection path.
    """
    exit_order = _FakeOrder(
        id="exit-1",
        symbol="AAPL",
        side="sell",
        order_type="limit",
        qty=10.0,
        limit_price=200.0,
        status="new",
    )
    client = _FakeTradingClient(orders=[exit_order], positions=[])
    calls: list[str] = []
    original_get_orders = client.get_orders
    fired = {"done": False}

    def _get_orders(filter=None):  # noqa: A002 - mirrors alpaca-py
        calls.append("orders")
        if not fired["done"]:
            fired["done"] = True
            # The marker-owned exit fills mid-listing and reopens the position.
            client.orders = [
                order for order in client.orders if order is not exit_order
            ]
            client.positions.append(_FakePosition("AAPL", 6.0))
        return original_get_orders(filter)

    def _get_positions():
        calls.append("positions")
        return list(client.positions)

    client.get_orders = _get_orders  # type: ignore[method-assign]
    client.get_all_positions = _get_positions  # type: ignore[method-assign]
    adapter = _adapter(client)
    _patch_pending_reprotections(monkeypatch, [_flat_marker_row()])
    clears: list[tuple[str, str, str]] = []

    async def _record_clear(signal_id: str, symbol: str, reason: str) -> None:
        clears.append((signal_id, symbol, reason))

    monkeypatch.setattr(
        alpaca_module, "_clear_exit_reprotection_marker", _record_clear
    )

    asyncio.run(adapter._recover_exit_reprotections())

    # The marker is spent only AFTER protection is re-placed on the reopened
    # position - never as "position flat" over a live position.
    assert clears == [("sig-1", "AAPL", "recovery re-placed protection")]
    assert client.submitted, "the reopened remainder must be re-protected"
    assert calls.index("orders") < calls.index("positions")


def _entry_marker(entry_id: str) -> dict:
    return {
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "entry_signal_id": entry_id,
    }


def test_flat_marker_is_kept_while_an_entry_signal_order_works(
    monkeypatch,
) -> None:
    """``client_order_id == entry_signal_id`` is marker-owned (#367 review)."""
    entry_id = str(uuid4())
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="entry-order-1",
                symbol="AAPL",
                side="buy",
                order_type="limit",
                qty=5.0,
                limit_price=195.0,
                status="new",
                client_order_id=entry_id,
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch,
        [_reprotect_row(_entry_marker(entry_id), broker_order_id="exit-1")],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == []


def test_flat_marker_is_kept_while_a_verified_reprotect_order_works(
    monkeypatch,
) -> None:
    """A ``{entry}-reprotect-{exit}`` client order id verified to the marker's
    entry keeps the flat marker pending (#367 review)."""
    entry_id = str(uuid4())
    exit_id = str(uuid4())
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="reprotect-1",
                symbol="AAPL",
                side="sell",
                order_type="stop",
                qty=6.0,
                stop_price=190.0,
                status="new",
                client_order_id=f"{entry_id}-reprotect-{exit_id}",
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    monkeypatch.setattr(alpaca_module, "get_live_signal_metadata", lambda _sid: {})
    _patch_pending_reprotections(
        monkeypatch,
        [_reprotect_row(_entry_marker(entry_id), broker_order_id="exit-1")],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == []


def test_flat_marker_is_cleared_when_reprotect_verifies_to_another_entry(
    monkeypatch,
) -> None:
    """A ``-reprotect`` id that verifies to a DIFFERENT entry is not this
    marker's order: on a flat book with nothing else working the marker is
    spent (#367 review)."""
    entry_id = str(uuid4())
    other_id = str(uuid4())
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="reprotect-1",
                symbol="AAPL",
                side="sell",
                order_type="stop",
                qty=6.0,
                stop_price=190.0,
                status="new",
                client_order_id=f"{other_id}-reprotect-{uuid4()}",
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    monkeypatch.setattr(alpaca_module, "get_live_signal_metadata", lambda _sid: {})
    _patch_pending_reprotections(
        monkeypatch,
        [_reprotect_row(_entry_marker(entry_id), broker_order_id="exit-1")],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == ["sig-1"]


def test_flat_marker_is_kept_while_a_bracket_leg_map_order_works(
    monkeypatch,
) -> None:
    """An order id the learned bracket-leg map attributes to the marker's
    entry keeps the flat marker pending (#367 review)."""
    entry_id = str(uuid4())
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="leg-mapped-1",
                symbol="AAPL",
                side="sell",
                order_type="stop",
                qty=6.0,
                stop_price=190.0,
                status="new",
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    adapter._bracket_leg_order_id_to_signal_id["leg-mapped-1"] = entry_id
    _patch_pending_reprotections(
        monkeypatch,
        [_reprotect_row(_entry_marker(entry_id), broker_order_id="exit-1")],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert cleared == []


def test_full_fill_marker_requires_the_replacement_protection_to_exist(
    monkeypatch,
) -> None:
    """An accepted-then-dropped OCO must not spend the marker.

    ``_place_exit_protection`` returns True on submit without re-reading the
    book; if the broker takes the request and the OCO never works, the
    remainder is naked. The clear check now requires protection candidates
    covering the remainder before spending the marker (#367 review).
    """
    client = _FakeTradingClient(
        orders=_filled_bracket(),
        positions=[_FakePosition("AAPL", 10.0)],
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])
    cleared = _patch_marker_clears(monkeypatch)
    original_submit = client.submit_order

    def _submit_then_drop_oco(order_data):
        result = original_submit(order_data)
        if _class_text(order_data) == "oco":
            # The broker accepted the OCO but it never reaches the book.
            client.orders = [
                order for order in client.orders if _class_text(order) != "oco"
            ]
        return result

    client.submit_order = _submit_then_drop_oco  # type: ignore[method-assign]

    asyncio.run(adapter.submit_order(_partial_signal(4.0), qty=4.0))

    assert cleared == []


def test_full_fill_marker_is_kept_when_coverage_is_below_the_remainder(
    monkeypatch,
) -> None:
    """Protection covering less than the planned remainder keeps the marker."""
    client = _FakeTradingClient(
        orders=[_working_oco(qty=3.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    plan = {"symbol": "AAPL", "side": "sell", "reprotect_qty": 6.0}

    safe = asyncio.run(adapter._exit_marker_clear_is_safe(client, plan))

    assert safe is False


def test_full_fill_marker_is_cleared_when_coverage_matches_the_remainder(
    monkeypatch,
) -> None:
    """Protection covering the planned remainder lets the marker be spent."""
    client = _FakeTradingClient(
        orders=[_working_oco(qty=6.0)],
        positions=[_FakePosition("AAPL", 6.0)],
    )
    adapter = _adapter(client)
    plan = {"symbol": "AAPL", "side": "sell", "reprotect_qty": 6.0}

    safe = asyncio.run(adapter._exit_marker_clear_is_safe(client, plan))

    assert safe is True


def test_clear_check_full_exit_branch_requires_a_flat_position() -> None:
    """A "full" exit plan (reprotect_qty 0) clears only on a flat book."""
    plan = {"symbol": "AAPL", "side": "sell", "reprotect_qty": 0.0}

    open_client = _FakeTradingClient(
        orders=[], positions=[_FakePosition("AAPL", 5.0)]
    )
    flat_client = _FakeTradingClient(orders=[], positions=[])

    assert asyncio.run(
        _adapter(open_client)._exit_marker_clear_is_safe(open_client, plan)
    ) is False
    assert asyncio.run(
        _adapter(flat_client)._exit_marker_clear_is_safe(flat_client, plan)
    ) is True


def test_clear_check_rejects_a_side_flip_and_an_unknown_side() -> None:
    """The position must sit on the plan's side; an unknown side fails closed."""
    flipped = _FakeTradingClient(
        orders=[], positions=[_FakePosition("AAPL", -6.0)]
    )
    adapter = _adapter(flipped)
    sell_plan = {"symbol": "AAPL", "side": "sell", "reprotect_qty": 6.0}
    hold_plan = {"symbol": "AAPL", "side": "hold", "reprotect_qty": 6.0}

    assert asyncio.run(
        adapter._exit_marker_clear_is_safe(flipped, sell_plan)
    ) is False
    assert asyncio.run(
        adapter._exit_marker_clear_is_safe(flipped, hold_plan)
    ) is False


# #562 re-check k: the cancel loses the race to a FULL fill; the parent settles
# ``filled`` and its bracket legs stay live, so nothing more may be placed.
class _FullyFillsDuringCancelClient(_FakeTradingClient):
    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        for order in self.orders:
            if order.id == order_id:
                # The cancel was accepted, then the remainder filled first.
                order.filled_qty = float(order.qty)
                order.status = "filled"
                for leg in order.legs:
                    leg.status = "new" if leg.order_type == "limit" else "held"
                for position in self.positions:
                    if position.symbol == order.symbol:
                        position.qty = float(order.qty)
                return
        raise RuntimeError(f"order {order_id} not found")


def test_cancel_that_loses_to_a_full_fill_places_no_second_protection(
    caplog: Any,
) -> None:
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _FullyFillsDuringCancelClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    with caplog.at_level("WARNING"):
        asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    # The bracket legs (135 shares) are live and cover the whole position.
    assert client.submitted == [], (
        f"placed a second reducing OCO for {client.submitted[0].qty} shares "
        "on top of the live bracket legs"
    )
    # The legs protect the position, so a CRITICAL "may be unprotected" page
    # would push the operator into flattening a protected trade.
    assert not [r for r in caplog.records if r.levelname == "CRITICAL"]


class _ReplacedDuringCancelClient(_FakeTradingClient):
    """After our cancel the parent settles neither canceled, expired nor
    filled (here ``replaced``), with a partial fill."""

    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        for order in self.orders:
            if order.id == order_id:
                order.status = "replaced"
                return
        raise RuntimeError(f"order {order_id} not found")


def test_settled_parent_with_an_unexpected_status_alerts_and_places_nothing(
    caplog: Any,
) -> None:
    """#562 re-check k: any terminal status other than canceled, expired or
    filled leaves the legs' state unknown: no guessed re-protection, and a
    CRITICAL alert."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _ReplacedDuringCancelClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    with caplog.at_level("WARNING"):
        asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert client.submitted == []
    assert any(
        record.levelname == "CRITICAL" and "settled replaced" in record.getMessage()
        for record in caplog.records
    )


class _ExpiresDuringCancelClient(_FakeTradingClient):
    """After our cancel the parent settles ``expired``, which cascades the
    bracket legs like ``canceled``."""

    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        for order in self.orders:
            if order.id == order_id:
                order.status = "expired"
                for leg in order.legs:
                    leg.status = "canceled"
                return
        raise RuntimeError(f"order {order_id} not found")


def test_cancel_that_settles_expired_still_reprotects_the_fill() -> None:
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _ExpiresDuringCancelClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )

    asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))

    assert [float(o.qty) for o in client.submitted] == [40.0]



class _SigtermDuringCancelClient(_FakeTradingClient):
    """SIGTERM lands while the parent cancel is at the broker."""

    coordinator: ShutdownCoordinator

    def cancel_order_by_id(self, order_id: str) -> None:
        self.coordinator.request("SIGTERM")
        super().cancel_order_by_id(order_id)


def test_shutdown_requested_mid_cancel_still_reprotects_the_fill(
    caplog: Any,
) -> None:
    """#562 re-check m: the kill-switch, STOPPED and supersede sweeps call
    ``cancel_orders`` inside an admitted ``_broker_mutation`` the drain waits
    for. Once the cancel has cascaded the bracket legs away, a shutdown
    requested meanwhile must not leave the filled shares without the OCO
    that replaces them (a protective submit is never refused)."""
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    current_runtime().active_shutdown = coordinator
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _SigtermDuringCancelClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    client.coordinator = coordinator
    adapter = _adapter(client)

    async def _sweep() -> None:
        coordinator.bind(asyncio.get_running_loop())
        async with daemon._broker_mutation() as admitted:
            assert admitted
            await adapter.cancel_orders({entry_id}, symbol="NVDA")

    with caplog.at_level("WARNING"):
        asyncio.run(_sweep())

    assert client.cancelled, "the parent cancel went out"
    assert [float(o.qty) for o in client.submitted] == [40.0]
    assert not [r for r in caplog.records if r.levelname == "CRITICAL"]


def test_shutdown_mid_cancel_reprotects_through_the_daemon_built_adapter(
    monkeypatch, caplog: Any
) -> None:
    """#605 item 5: the same promise for the adapter the DAEMON builds and
    binds - a shutdown gate attached in ``_ensure_adapter_for_active_account``
    must not refuse the OCO once the parent cancel removed the legs."""
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    current_runtime().active_shutdown = coordinator
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _SigtermDuringCancelClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    client.coordinator = coordinator

    async def _connect(self: AlpacaLiveAdapter) -> None:
        self._connected = True
        self._trading_client = client

    monkeypatch.setattr(AlpacaLiveAdapter, "connect", _connect)
    account = LiveAccountConfig(id="alpaca-gate", broker="alpaca", name="gate")
    active: dict[str, Any] = {}

    async def _sweep() -> None:
        coordinator.bind(asyncio.get_running_loop())
        await daemon._ensure_adapter_for_active_account(
            account.id,
            {account.id: account},
            active,
            accounts_env_values={
                "ALPACA_API_KEY": "key",
                "ALPACA_SECRET_KEY": "secret",
                "ALPACA_PAPER": "true",
            },
        )
        async with daemon._broker_mutation() as admitted:
            assert admitted
            await active[account.id].cancel_orders({entry_id}, symbol="NVDA")

    with caplog.at_level("WARNING"):
        asyncio.run(_sweep())

    assert isinstance(active[account.id], AlpacaLiveAdapter)
    assert coordinator.requested
    assert client.cancelled, "the parent cancel went out"
    assert [float(o.qty) for o in client.submitted] == [40.0]
    assert not [r for r in caplog.records if r.levelname == "CRITICAL"]


@pytest.mark.parametrize(
    ("side", "exit_side", "stop_price", "take_profit_price"),
    [("buy", "sell", 144.89, 160.0), ("sell", "buy", 155.0, 140.0)],
)
def test_stopped_sweep_reprotects_a_partly_filled_market_parent(
    monkeypatch, side: str, exit_side: str, stop_price: float, take_profit_price: float
) -> None:
    """#605 item 6: the scoped STOPPED sweep names every order the deployment
    ever sent, so it also cancels a partly filled MARKET bracket parent. Its
    fill gets the OCO too, and that OCO only ever reduces: opposite side,
    never more than the filled quantity."""
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(
        filled=40.0,
        client_order_id=entry_id,
        side=side,
        stop_price=stop_price,
        take_profit_price=take_profit_price,
    )
    parent.order_type = "market"
    parent.limit_price = None
    parent.status = "partially_filled"
    client = _FakeTradingClient(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0 if side == "buy" else -40.0)],
        faithful_leg_nesting=True,
    )

    monkeypatch.setattr(
        daemon,
        "list_live_deployment_order_refs_by_symbol",
        lambda _deployment_id: ({"NVDA": {entry_id}}, set()),
    )

    outcome = asyncio.run(
        daemon._cancel_stopped_deployment_orders(
            SimpleNamespace(id="dep-stopped", account_id="acct-stopped"),  # type: ignore[arg-type]
            _adapter(client),
        )
    )

    assert client.cancelled == [parent.id]
    assert outcome.completed == 1
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert _side_text(request) == exit_side
    assert request.qty == pytest.approx(40.0)
    assert request.stop_loss.stop_price == pytest.approx(stop_price)
    assert request.take_profit.limit_price == pytest.approx(take_profit_price)


def test_pending_bracket_legs_round_toward_the_resting_trigger() -> None:
    """#562 pre-mortem (moderate): a sub-tick pending trigger.

    The gate rounds a pending entry's trigger onto the instrument's tick and
    keeps the strategy's *unrounded* level in ``theoretical_price`` as the
    sizing reference. ``_normalize_bracket_entry`` must therefore round the
    protective legs toward the ROUNDED trigger: a buy limit resting at
    100.00 whose stop at 99.997 is rounded against 100.004 lands on 100.00,
    i.e. exactly on the resting trigger - the fill stops out at once and the
    gate's SL/TP guard cannot see it, because it compares the pre-rounding
    stop against the already-rounded level. Rounding against the resting
    trigger refuses that leg instead.
    """
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    # tick 0.01: a stop at 99.997 rounds UP to 100.00 either way.
    assert adapter.round_pending_entry_level(
        symbol="AAPL", order_type="limit", action="buy", level=100.004
    ) == pytest.approx(100.00)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.004,  # the strategy level, unrounded
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 2.0,
            "stop_loss": 99.997,
            "take_profit": 110.0,
            "pending_entry_order_type": "limit",
            "pending_entry_level": 100.00,  # the rounded resting trigger
        },
    )

    with pytest.raises(ValueError, match="within one tick of the entry"):
        adapter._normalize_bracket_entry(signal, 2.0)


class _SessionFlipCancelClient(_FakeTradingClient):
    """The stop leg flips to ``done_for_day`` as its cancel arrives (cancel refused).

    Every other cancel settles both copies of the order: the top-level twin
    and the nested leg under its filled parent.
    """

    def cancel_order_by_id(self, order_id):
        if order_id == "sl-1":
            for parent in self.parents + self.orders:
                for leg in parent.legs:
                    if leg.id == "sl-1":
                        leg.status = "done_for_day"
            self.cancelled.append(order_id)
            raise RuntimeError("422: order sl-1 is not cancelable")
        super().cancel_order_by_id(order_id)
        for parent in self.parents + self.orders:
            for item in (parent, *parent.legs):
                if item.id == order_id:
                    item.status = "canceled"


def test_an_exit_is_not_released_over_a_planned_leg_reading_done_for_day(
    monkeypatch,
) -> None:
    """A planned protection leg that reads ``done_for_day`` after its cancel holds the exit.

    The cancel of the stop leg is refused and the leg reads ``done_for_day``:
    it is only out for the session and resumes with the next one. The exit's
    post-cancel re-read must keep it "still working" (the sweeps' boundary,
    ``_SWEEP_GONE_LEG_STATUSES``), or the exit sells part of the position and
    leaves a full-size stop to resume over the remainder - an oversell into a
    short (#606 review, Opus bundle 127 B1).
    """
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.001)
    client = _SessionFlipCancelClient(
        orders=_filled_bracket(), positions=[_FakePosition("AAPL", 10.0)]
    )
    adapter = _adapter(client)
    _patched_signal_store(monkeypatch, [])
    signal = _exit_signal_full().model_copy(
        update={
            "metadata": {
                **_exit_signal_full().metadata,
                "qty": 4.0,
                "explicit_qty": 4.0,
            }
        }
    )

    with pytest.raises(
        alpaca_module._ExitProtectionCancelPendingError, match="sl-1"
    ):
        asyncio.run(adapter.submit_order(signal, qty=4.0))

    assert not any(
        type(order).__name__ == "MarketOrderRequest" for order in client.submitted
    ), client.submitted


def test_a_partial_fill_during_the_cancel_is_reprotected(monkeypatch, caplog) -> None:
    """Opus bundle 132 E2: listed fill-less, then partially fills while the
    accepted cancel is in flight and settles ``canceled`` with 40 filled.
    Alpaca cascades the parent cancel onto the bracket legs, so the 40 shares
    are re-protected with an OCO sized from the final fill."""
    import logging
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)

    class _PartialDuringCancel(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            self.cancelled.append(order_id)
            for order in list(self.orders):
                if order.id == order_id:
                    order.status = "canceled"
                    order.filled_qty = 40.0
                    # Alpaca cascades the parent cancel onto its legs.
                    for leg in getattr(order, "legs", None) or []:
                        leg.status = "canceled"
                    self.orders = [o for o in self.orders if o is not order]
                    self.history[order.id] = order

    client = _PartialDuringCancel(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    with caplog.at_level(logging.CRITICAL):
        outcome = asyncio.run(_adapter(client).cancel_orders({entry_id}, symbol="NVDA"))
    assert entry_id in outcome.executed, outcome
    critical = [r for r in caplog.records if r.levelno >= logging.CRITICAL]
    assert critical == [], [r.getMessage() for r in critical]
    assert len(client.submitted) == 1, client.submitted
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert request.qty == pytest.approx(40.0)
    assert _side_text(request) == "sell"


@pytest.mark.parametrize(
    ("by_id_status", "bucket"),
    [
        ("new", "failed"),
        ("accepted", "failed"),
        ("pending_cancel", "pending_cancel"),
        ("replaced", "failed"),
        ("done_for_day", "failed"),
    ],
)
def test_a_cleared_order_read_by_id_as_still_live_is_outstanding(
    monkeypatch, by_id_status, bucket
) -> None:
    """Opus bundle 132 E3: an order that left the open listing but reads by
    id as non-cancelled with nothing filled may still be live (the endpoints
    disagree) or was replaced: it is outstanding, never a tolerated
    ``executed``."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    class _ListingDisagrees(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            self.cancelled.append(order_id)
            for order in list(self.orders):
                if order.id == order_id:
                    order.status = by_id_status
                    self.orders = [o for o in self.orders if o is not order]
                    self.history[order.id] = order

    client = _ListingDisagrees(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
    )

    assert outcome.executed == ()
    assert outcome.outstanding
    assert any("entry-1" in item for item in getattr(outcome, bucket)), outcome


def test_a_cleared_order_read_by_id_as_filled_without_a_quantity_is_executed(
    monkeypatch,
) -> None:
    """Opus bundle 132 N5: the ``filled`` status alone - with no readable
    ``filled_qty`` - is executed, so the status half of the by-id rule is
    pinned on its own."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)

    class _FilledNoQty(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            self.cancelled.append(order_id)
            for order in list(self.orders):
                if order.id == order_id:
                    order.status = "filled"
                    order.filled_qty = None
                    self.orders = [o for o in self.orders if o is not order]
                    self.history[order.id] = order

    client = _FilledNoQty(orders=[_FakeOrder("entry-1", "AAPL", "buy")])

    outcome = asyncio.run(
        _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
    )

    assert outcome.executed == ("entry-1",), outcome


def _fill_during_cancel_client(parent, filled_qty: float, positions):
    class _PartialDuringCancel(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str) -> None:
            self.cancelled.append(order_id)
            for order in list(self.orders):
                if order.id == order_id:
                    order.status = "canceled"
                    order.filled_qty = filled_qty
                    for leg in getattr(order, "legs", None) or []:
                        leg.status = "canceled"
                    self.orders = [o for o in self.orders if o is not order]
                    self.history[order.id] = order

    return _PartialDuringCancel(
        orders=[parent], positions=positions, faithful_leg_nesting=True
    )


def test_a_fill_during_the_cancel_that_cannot_be_reprotected_alerts(
    monkeypatch, caplog
) -> None:
    """Opus bundle 133 F1: the bracket parent filled less than one whole
    share while its cancel was in flight, so no OCO can be sized
    (``_partial_entry_filled_qty`` is ``None``). Nothing is placed, and the
    operator gets the CRITICAL that names the race."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _fill_during_cancel_client(
        parent, 0.5, [_FakePosition("NVDA", 0.5)]
    )

    with caplog.at_level(logging.CRITICAL):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({entry_id}, symbol="NVDA")
        )

    assert entry_id in outcome.executed, outcome
    assert client.submitted == []
    assert any(
        record.levelno >= logging.CRITICAL
        and "filled partly while its cancel was in flight" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_a_simple_order_filling_during_the_cancel_raises_no_reprotect_alert(
    monkeypatch, caplog
) -> None:
    """Opus bundle 133 N9: only an entry-class (bracket/OTO) parent loses
    protection in the cancel cascade; a plain order that filled during its
    cancel is ``executed`` but raises no re-protection CRITICAL."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    order = _FakeOrder("entry-1", "AAPL", "buy")
    client = _fill_during_cancel_client(order, 0.5, [])

    with caplog.at_level(logging.CRITICAL):
        outcome = asyncio.run(
            _adapter(client).cancel_orders({"entry-1"}, symbol="AAPL")
        )

    assert outcome.executed == ("entry-1",)
    assert client.submitted == []
    assert not any(
        "filled partly while its cancel was in flight" in record.getMessage()
        for record in caplog.records
    )



# ── #649: follow up an entry cancel that did not settle inside the bound ─────


class _UnsettledThenFilledCancel(_FakeTradingClient):
    """The accepted cancel of a bracket parent stays listed (``pending_cancel``)
    past the settle bound; ``settle(filled)`` then lets it settle ``canceled``
    with ``filled`` shares and cascade the cancel onto its legs."""

    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        for order in self.orders:
            if order.id == order_id:
                order.status = "pending_cancel"

    def settle(self, filled: float, status: str = "canceled") -> None:
        for order in list(self.orders):
            order.status = status
            order.filled_qty = filled
            if status == "canceled":
                for leg in getattr(order, "legs", None) or []:
                    leg.status = "canceled"
            self.orders = [o for o in self.orders if o is not order]
            self.history[order.id] = order


def _unsettled_cancel_client(entry_id: str, positions):
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    return _UnsettledThenFilledCancel(
        orders=[parent], positions=positions, faithful_leg_nesting=True
    )


def test_an_unsettled_entry_cancel_that_later_fills_is_reprotected(
    monkeypatch, caplog
) -> None:
    """#649 (a): the cancel is still listed after the bound, so the first call
    reports it ``pending_cancel`` and names the order at ERROR. The parent then
    fills 40 and settles ``canceled``, which cascades onto its legs. The
    sweep's retry follows the remembered cancel up by id: the 40 shares get an
    OCO and the ref is ``executed``, never an unmatched "already gone"."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    client = _unsettled_cancel_client(entry_id, [])
    adapter = _adapter(client)

    with caplog.at_level(logging.ERROR):
        first = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert first.outstanding, first
    assert client.submitted == []
    assert any(
        record.levelno == logging.ERROR
        and "did not settle" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]

    client.settle(40.0)
    client.positions = [_FakePosition("NVDA", 40.0)]
    second = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    assert entry_id in second.executed, second
    assert entry_id not in second.unmatched, second
    assert len(client.submitted) == 1, client.submitted
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert request.qty == pytest.approx(40.0)
    # Followed up once: a third pass places nothing more.
    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert len(client.submitted) == 1, client.submitted


@pytest.mark.parametrize("status", ["canceled", "filled"])
def test_an_unsettled_entry_cancel_settling_without_a_naked_fill_places_nothing(
    monkeypatch, status
) -> None:
    """#649: a remembered cancel that settles ``canceled`` with nothing filled
    is a plain retirement, and one that ``filled`` outright kept its live
    bracket legs - neither is re-protected, and neither is followed up again."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    client = _unsettled_cancel_client(entry_id, [])
    adapter = _adapter(client)
    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    client.settle(0.0 if status == "canceled" else 100.0, status=status)
    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    assert client.submitted == []
    assert adapter._unsettled_entry_cancels == {}


def test_a_remembered_cancel_the_next_pass_settles_itself_is_not_followed_up_again(
    monkeypatch,
) -> None:
    """#699 verify F1: the cancel stays unsettled on the first pass, so it is
    remembered. On the retry it is still working when the follow-up reads it,
    so this pass cancels it again; that cancel settles ``canceled`` after a
    40-share fill, and the pass re-protects the shares itself. The memory
    must drop the order then. Otherwise a third pass follows it up again and
    puts a second full-size OCO over the same 40 shares."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())

    class _SettlesOnSecondCancel(_UnsettledThenFilledCancel):
        settle_on_cancel = False

        def cancel_order_by_id(self, order_id: str) -> None:
            super().cancel_order_by_id(order_id)
            if self.settle_on_cancel:
                self.settle(40.0)

    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _SettlesOnSecondCancel(
        orders=[parent], positions=[], faithful_leg_nesting=True
    )
    adapter = _adapter(client)
    first = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert first.outstanding, first

    client.settle_on_cancel = True
    client.positions = [_FakePosition("NVDA", 40.0)]
    second = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert entry_id in second.executed, second
    assert len(client.submitted) == 1, client.submitted
    assert adapter._unsettled_entry_cancels == {}

    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert len(client.submitted) == 1, client.submitted


def test_a_cancel_unsettled_on_every_pass_logs_error_once_then_warning(
    monkeypatch, caplog
) -> None:
    """#699 verify N2: the daemon retries a stuck cancel every sync tick. The
    first pass names it at ERROR; repeats log at WARNING so they do not bury
    the alert channel."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    client = _unsettled_cancel_client(entry_id, [])
    adapter = _adapter(client)

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    levels = [
        record.levelno
        for record in caplog.records
        if "did not settle" in record.getMessage()
    ]
    assert levels == [logging.ERROR, logging.WARNING, logging.WARNING], levels
    assert list(adapter._unsettled_entry_cancels) == [str(client.orders[0].id)]


def test_unsettled_entry_cancels_past_the_cap_are_not_remembered(
    monkeypatch, caplog
) -> None:
    """#699 verify N4: the memory is bounded. Past the cap, a stuck cancel is
    still reported outstanding and is logged at ERROR as not followed up.
    The dict does not grow without limit."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(alpaca_module, "_UNSETTLED_ENTRY_CANCEL_LIMIT", 0)
    entry_id = str(uuid4())
    adapter = _adapter(_unsettled_cancel_client(entry_id, []))

    with caplog.at_level(logging.ERROR):
        outcome = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    assert outcome.outstanding, outcome
    assert adapter._unsettled_entry_cancels == {}
    assert any(
        "this one is not" in record.getMessage() for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_a_remembered_cancel_settling_done_for_day_after_a_fill_is_an_error(
    monkeypatch, caplog
) -> None:
    """#699 verify N3: the follow-up cannot act on a ``done_for_day`` status,
    even one with a 40-share fill. It logs the order at ERROR and never
    reports it as ``executed``."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    client = _unsettled_cancel_client(entry_id, [])
    adapter = _adapter(client)
    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    client.settle(40.0, status="done_for_day")
    with caplog.at_level(logging.ERROR):
        outcome = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    assert entry_id not in outcome.executed, outcome
    assert client.submitted == []
    assert any(
        "cannot be followed up" in record.getMessage() for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_a_followed_up_cancel_the_open_listing_still_shows_is_reprotected_once(
    monkeypatch, caplog
) -> None:
    """#699 re-check: the parent of a remembered cancel has settled
    ``canceled`` after a 40-share fill, but the open-order listing still
    shows it (the listing lags the by-id read, #569). The follow-up
    re-protects the 40 shares. The same pass must not plan and place a
    second OCO for the stale listing, and neither may any later pass while
    the listing still lags."""
    import copy

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())

    class _LaggingListing(_UnsettledThenFilledCancel):
        settled_copy = None

        def get_order_by_id(self, order_id: str, request: object = None):
            if self.settled_copy is not None and order_id == self.settled_copy.id:
                return self.settled_copy
            return super().get_order_by_id(order_id, request)

    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _LaggingListing(
        orders=[parent], positions=[], faithful_leg_nesting=True
    )
    adapter = _adapter(client)
    first = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert first.outstanding, first

    settled = copy.deepcopy(parent)
    settled.status = "canceled"
    settled.filled_qty = 40.0
    for leg in getattr(settled, "legs", None) or []:
        leg.status = "canceled"
    client.settled_copy = settled
    parent.filled_qty = 40.0
    client.positions = [_FakePosition("NVDA", 40.0)]

    second = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert entry_id in second.executed, second
    assert second.unmatched == (), second
    assert not second.outstanding, second
    assert adapter._unsettled_entry_cancels == {}
    assert len(client.submitted) == 1, client.submitted

    import logging

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert len(client.submitted) == 1, client.submitted
    assert any(
        "already re-protected" in record.getMessage() for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def _lagging_settled_parent(entry_id: str):
    """A remembered entry cancel whose parent then settles ``canceled`` after a
    40-share fill, read by id, while the open listing still shows it."""
    import copy

    class _LaggingListing(_UnsettledThenFilledCancel):
        settled_copy = None

        def get_order_by_id(self, order_id: str, request: object = None):
            if self.settled_copy is not None and order_id == self.settled_copy.id:
                return self.settled_copy
            return super().get_order_by_id(order_id, request)

    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _LaggingListing(
        orders=[parent], positions=[], faithful_leg_nesting=True
    )
    adapter = _adapter(client)
    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    settled = copy.deepcopy(parent)
    settled.status = "canceled"
    settled.filled_qty = 40.0
    for leg in getattr(settled, "legs", None) or []:
        leg.status = "canceled"
    client.settled_copy = settled
    parent.filled_qty = 40.0
    client.positions = [_FakePosition("NVDA", 40.0)]
    return client, adapter


def _failing_position_reads(monkeypatch, adapter, failures: int) -> dict:
    real_position_qty = adapter._symbol_position_qty
    left = {"n": failures}

    async def flaky_position_qty(symbol: str):
        if left["n"]:
            left["n"] -= 1
            raise RuntimeError("503 on the position read")
        return await real_position_qty(symbol)

    monkeypatch.setattr(adapter, "_symbol_position_qty", flaky_position_qty)
    return left


def test_a_follow_up_reprotection_that_placed_nothing_is_retried_next_pass(
    monkeypatch,
) -> None:
    """#699 re-check round 2: the follow-up's re-protection placed nothing
    because of a one-off position-read error. It must not count as done.
    The pass reports a ``reprotect:`` failure, so the caller's outcome stays
    outstanding and it retries, and the next pass places the OCO."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    client, adapter = _lagging_settled_parent(entry_id)
    left = _failing_position_reads(monkeypatch, adapter, 1)

    second = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert left["n"] == 0
    assert client.submitted == []
    assert second.outstanding, second
    assert any(item.startswith("reprotect:") for item in second.failed), second

    third = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert len(client.submitted) == 1, client.submitted
    assert not third.outstanding, third
    assert adapter._unsettled_entry_cancels == {}


def test_an_in_flight_fill_whose_reprotection_placed_nothing_is_retried(
    monkeypatch,
) -> None:
    """#699 re-check round 3: the parent filled 40 while its cancel was in
    flight (the in-flight route, not the follow-up), and the re-protection
    placed nothing because of a one-off position-read error. The pass
    reports a ``reprotect:`` failure instead of reading complete, so the
    caller retries, and the next pass places the OCO."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _fill_during_cancel_client(parent, 40.0, [_FakePosition("NVDA", 40.0)])
    adapter = _adapter(client)
    left = _failing_position_reads(monkeypatch, adapter, 1)

    first = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert left["n"] == 0
    assert client.submitted == []
    assert first.outstanding, first
    assert any(item.startswith("reprotect:") for item in first.failed), first

    second = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert len(client.submitted) == 1, client.submitted
    assert not second.outstanding, second
    assert adapter._unsettled_entry_cancels == {}


def test_a_pre_cancel_plan_whose_reprotection_placed_nothing_is_retried(
    monkeypatch,
) -> None:
    """#699 re-check round 3: the listing already showed 40 filled, so the
    pass planned the re-protection before cancelling. The placement then
    placed nothing because of a one-off position-read error. That plan
    route gets the same ``reprotect:`` report and next-pass retry."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=40.0, client_order_id=entry_id)
    client = _fill_during_cancel_client(parent, 40.0, [_FakePosition("NVDA", 40.0)])
    adapter = _adapter(client)
    left = _failing_position_reads(monkeypatch, adapter, 1)

    first = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert left["n"] == 0
    assert client.submitted == []
    assert first.outstanding, first
    assert any(item.startswith("reprotect:") for item in first.failed), first

    asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert len(client.submitted) == 1, client.submitted
    assert adapter._unsettled_entry_cancels == {}


def test_a_route_reprotection_that_keeps_failing_gives_up_loudly(
    monkeypatch, caplog
) -> None:
    """#699 re-check round 4: the retry for the in-flight route is bounded
    too. A fill whose re-protection never places anything gets
    ``_REPROTECT_FOLLOW_UP_ATTEMPTS`` tries in total, across this route and
    the follow-up, and is then dropped with a CRITICAL."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)
    client = _fill_during_cancel_client(parent, 40.0, [_FakePosition("NVDA", 40.0)])
    adapter = _adapter(client)
    _failing_position_reads(monkeypatch, adapter, 10**6)

    with caplog.at_level(logging.WARNING):
        outcomes = [
            asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
            for _ in range(alpaca_module._REPROTECT_FOLLOW_UP_ATTEMPTS)
        ]

    assert client.submitted == []
    assert adapter._unsettled_entry_cancels == {}
    assert [o.outstanding for o in outcomes] == [True, True, False], outcomes
    assert any(
        record.levelno == logging.CRITICAL and "giving up" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_a_follow_up_reprotection_that_keeps_failing_gives_up_loudly(
    monkeypatch, caplog
) -> None:
    """#699 re-check round 2: the retry is bounded. After
    ``_REPROTECT_FOLLOW_UP_ATTEMPTS`` failures the follow-up drops the parent
    with a CRITICAL instead of retrying every tick forever."""
    import logging

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    client, adapter = _lagging_settled_parent(entry_id)
    _failing_position_reads(monkeypatch, adapter, 10**6)

    with caplog.at_level(logging.CRITICAL):
        for _ in range(alpaca_module._REPROTECT_FOLLOW_UP_ATTEMPTS):
            asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    assert client.submitted == []
    assert adapter._unsettled_entry_cancels == {}
    assert any(
        "giving up" in record.getMessage() for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_an_entry_cancel_whose_verify_read_failed_is_followed_up(
    monkeypatch,
) -> None:
    """#649 (b): the by-id read of a cleared cancel raised, so whether the
    parent filled in the race is unknown (``verify:`` failure). The retry
    reads it again and re-protects the shares that did fill."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.0)
    entry_id = str(uuid4())
    parent = _pending_bracket_parent(filled=0.0, client_order_id=entry_id)

    class _UnreadableOnce(_FakeTradingClient):
        reads_fail = True

        def cancel_order_by_id(self, order_id: str) -> None:
            self.cancelled.append(order_id)
            for order in list(self.orders):
                if order.id == order_id:
                    order.status = "canceled"
                    order.filled_qty = 40.0
                    for leg in getattr(order, "legs", None) or []:
                        leg.status = "canceled"
                    self.orders = [o for o in self.orders if o is not order]
                    self.history[order.id] = order

        def get_order_by_id(self, order_id: str, request: object = None):
            if self.reads_fail:
                raise RuntimeError("503")
            return super().get_order_by_id(order_id, request)

    client = _UnreadableOnce(
        orders=[parent],
        positions=[_FakePosition("NVDA", 40.0)],
        faithful_leg_nesting=True,
    )
    adapter = _adapter(client)
    first = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))
    assert any(item.startswith("verify:") for item in first.failed), first
    assert client.submitted == []

    client.reads_fail = False
    second = asyncio.run(adapter.cancel_orders({entry_id}, symbol="NVDA"))

    assert entry_id in second.executed, second
    assert len(client.submitted) == 1, client.submitted
    assert client.submitted[0].qty == pytest.approx(40.0)


def test_a_restore_stored_while_the_position_was_unreadable_keeps_the_stops_side(
    monkeypatch,
) -> None:
    """#692 item 3: the flatten cancelled the long's sell stop at 190, then
    could not restore it. The position read failed as well, so the old code
    stored the level without a side, and no later attempt could ever place it
    again. The cancelled stop's own side says which position it protected, so
    the entry is stored sided, and the next refused flatten puts the stop back
    at 190 once the position reads long again."""
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _settling_stop_client()
    adapter = _adapter(client)
    real_live_position = adapter._live_position

    async def unreadable(symbol: str):
        return alpaca_module._LivePosition(flat=False)

    monkeypatch.setattr(adapter, "_live_position", unreadable)
    first = asyncio.run(adapter.close_all_positions())
    assert any(item.endswith(";NO-STOP-RESTORED") for item in first.failed)
    stored = adapter._pending_stop_restores[alpaca_module._flatten_marker_key("AAPL")]
    assert stored.stop_price == 190.0
    assert stored.stop_side == "sell"

    monkeypatch.setattr(adapter, "_live_position", real_live_position)
    _settle_cancels(client)
    asyncio.run(adapter.close_all_positions())
    restored = [order for order in client.submitted if order.stop_price == 190.0]
    assert len(restored) == 1, client.submitted
    assert str(getattr(restored[0].side, "value", restored[0].side)).lower() == "sell"


# ─── An unparseable order quantity is never read as "nothing filled" (#721) ──────────────────
#
# ``_to_float(..., default=0.0)`` on ``qty`` / ``filled_qty`` turned a value the broker sent and
# the adapter could not parse into 0.0 - an unfilled order, an uncounted protection leg.


def _reprotect_reconcile_adapter(monkeypatch, orders: list[_FakeOrder]):
    monkeypatch.setattr(alpaca_module, "get_live_adapter_state", lambda _a, _k: None)
    monkeypatch.setattr(alpaca_module, "set_live_adapter_state", lambda _a, _k, _v: None)
    # No signal row: the ``-reprotect`` id verifies no entry, so a fill is unattributed.
    monkeypatch.setattr(alpaca_module, "get_live_signal_metadata", lambda _sid: None)
    adapter = _adapter(_FakeTradingClient(orders=orders))
    flagged: list[str] = []
    monkeypatch.setattr(
        adapter,
        "_flag_reprotect_fill_unattributed",
        lambda item, _coid, _key, **_kw: flagged.append(str(item.id)),
    )
    return adapter, flagged


def _unattributed_reprotect_order(*, status: str, filled_qty: object) -> _FakeOrder:
    return _FakeOrder(
        id=str(uuid4()),
        symbol="AAPL",
        side="sell",
        order_type="stop",
        qty=6.0,
        stop_price=190.0,
        status=status,
        filled_qty=filled_qty,
        client_order_id=f"{uuid4()}-reprotect-{uuid4()}",
    )


@pytest.mark.parametrize(
    ("status", "filled_qty", "flagged"),
    [
        # Controls: readable values keep their meaning.
        ("filled", "6", True),
        ("partially_filled", 2.0, True),
        ("filled", "0", False),
        ("new", "junk", False),
        # #721: a filled-status order whose quantity cannot be read IS a fill we cannot size.
        ("filled", "junk", True),
        ("partially_filled", "junk", True),
        ("filled", float("nan"), True),
    ],
)
def test_reprotect_reconcile_flags_a_filled_order_with_an_unreadable_filled_qty(
    monkeypatch, status: str, filled_qty: object, flagged: bool
) -> None:
    order = _unattributed_reprotect_order(status=status, filled_qty=filled_qty)
    adapter, flagged_ids = _reprotect_reconcile_adapter(monkeypatch, [order])

    asyncio.run(adapter._reconcile_reprotect_orders())

    assert (flagged_ids == [str(order.id)]) is flagged


def test_exit_protection_candidate_with_an_unparseable_qty_is_unreadable_not_zero() -> None:
    """The candidate keeps ``qty=None`` ("unreadable": the re-protect path alerts and keeps its
    marker pending) rather than a number; a positive readable qty is untouched."""
    junk = _FakeOrder("junk-stop", "AAPL", "sell", order_type="stop", status="new", qty="junk")  # type: ignore[arg-type]
    good = _FakeOrder("good-stop", "AAPL", "sell", order_type="stop", status="new", qty=3.0)
    adapter = _adapter(_FakeTradingClient())

    candidates = adapter._exit_protection_candidates_from_orders(
        [junk, good], symbol="AAPL", side="sell"
    )

    assert {c["order_id"]: c["qty"] for c in candidates} == {
        "junk-stop": None,
        "good-stop": 3.0,
    }


def test_marker_stays_and_says_why_when_the_re_read_filled_qty_is_unparseable(
    monkeypatch, caplog
) -> None:
    """``filled_qty="junk"`` used to read as 0.0 and fall into the quiet "short fill" return.
    The marker still stays, but the unreadable value is now logged instead of looking like an
    under-fill."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-junk",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=4.0,
                status="filled",
                filled_qty="junk",
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    plan = {"symbol": "AAPL", "side": "sell", "exit_qty": 4.0, "reprotect_qty": 0.0}

    with caplog.at_level("WARNING"):
        asyncio.run(
            adapter._maybe_clear_exit_marker_on_full_fill(
                client, client.orders[0], plan, signal_id="sig-1"
            )
        )

    assert cleared == []
    assert any("filled_qty is unreadable" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("filled_qty", "expect_cleared"),
    [
        # Control: a readable 0.0 against a planned exit_qty of 0.0 is a proven full fill, so
        # this setup does reach the clear - the unreadable case below is therefore held back
        # by the early return and by nothing else.
        (0.0, True),
        ("junk", False),
    ],
)
def test_an_unreadable_filled_qty_never_reaches_the_marker_clear(
    monkeypatch, filled_qty: object, expect_cleared: bool
) -> None:
    """The early return on an unreadable ``filled_qty`` is what keeps the marker: reading it
    as 0.0 instead would clear it whenever ``exit_qty`` is within tolerance of zero, spending
    the re-protection marker without a proven full fill (#721)."""
    client = _FakeTradingClient(
        orders=[
            _FakeOrder(
                id="exit-zero",
                symbol="AAPL",
                side="sell",
                order_type="market",
                qty=0.0,
                status="filled",
                filled_qty=filled_qty,
            )
        ],
        positions=[],
    )
    adapter = _adapter(client)
    cleared = _patch_marker_clears(monkeypatch)
    plan = {"symbol": "AAPL", "side": "sell", "exit_qty": 0.0, "reprotect_qty": 0.0}

    asyncio.run(
        adapter._maybe_clear_exit_marker_on_full_fill(
            client, client.orders[0], plan, signal_id="sig-1"
        )
    )

    assert bool(cleared) is expect_cleared


def test_stream_watchdog_alert_reports_an_unreadable_filled_qty_as_unknown(
    monkeypatch, caplog
) -> None:
    client = _FakeTradingClient(orders=[], positions=[])
    adapter = _adapter(client)
    signal_id = str(uuid4())
    monkeypatch.setattr(
        alpaca_module,
        "get_live_signal_metadata",
        lambda sid: {
            "risk_sizing_mode": "exit_only",
            "signal_intent": "exit",
            "exit_reprotection": {"exit_qty": 4.0},
        },
    )
    _patch_own_account(monkeypatch, adapter)
    data = SimpleNamespace(
        order=SimpleNamespace(
            id="exit-1",
            client_order_id=signal_id,
            status="filled",
            symbol="AAPL",
            filled_qty="junk",
        )
    )

    with caplog.at_level("ERROR"):
        asyncio.run(adapter._maybe_watchdog_exit_reprotection(data))

    alerts = [
        record
        for record in caplog.records
        if record.__dict__.get("data", {}).get("alert") == "exit_reprotection_pending"
    ]
    # A "filled" status with an unreadable quantity is NOT proof of a full fill: it alerts,
    # and the alert says the quantity is unknown rather than reporting a fabricated 0.0.
    assert len(alerts) == 1
    assert alerts[0].__dict__["data"]["filled_qty"] is None


# ── Reused client order ids (#814, #832) ────────────────────────────────────
#
# Alpaca answers 422 / 40010001 "client_order_id must be unique" for an id any
# earlier order carries, also when that order is canceled (paper probe
# 2026-12-24, see #814).


def _enforce_unique_client_order_ids(client: _FakeTradingClient) -> dict[str, _FakeOrder]:
    """Make ``client`` refuse a used id like the broker; returns the id book."""
    book: dict[str, _FakeOrder] = {}
    accept = client.submit_order

    def submit_order(order_data=None):
        coid = order_data.client_order_id
        if coid in book:
            raise _duplicate_id_error()
        order = accept(order_data=order_data)
        book[coid] = order
        return order

    def get_order_by_client_id(client_id):
        if client_id not in book:
            raise APIError(json.dumps({"code": 40410000, "message": "order not found"}))
        return book[client_id]

    client.submit_order = submit_order
    client.get_order_by_client_id = get_order_by_client_id
    return book


def _duplicate_id_error() -> APIError:
    return APIError(json.dumps({"code": 40010001, "message": "client_order_id must be unique"}))


def _lost_stop_with_used_heal_id(monkeypatch, status: str):
    """A lost stop whose first heal carried ``{entry}-reprotect-{leg}`` and is ``status``."""
    entry_id = str(uuid4())
    parent, leg = _expired_entry_parent(entry_signal_id=entry_id)
    leg.id = str(uuid4())
    client = _naked_position_client(parents=[parent], orders=[])
    book = _enforce_unique_client_order_ids(client)
    plain_id = f"{entry_id}-reprotect-{leg.id}"
    book[plain_id] = _FakeOrder(
        "first-heal", "NVDA", "sell", order_type="stop", qty=135.0, status=status
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=135.0, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    return client, adapter, audits, plain_id, leg.id


@pytest.mark.parametrize("status", ["canceled", "expired", "rejected", "replaced"])
def test_a_second_heal_of_a_lost_stop_gets_its_own_order_id(monkeypatch, status) -> None:
    """#814: the id of the dead first heal is refused; the position must not stay bare."""
    client, adapter, audits, plain_id, leg_id = _lost_stop_with_used_heal_id(monkeypatch, status)

    _run_heal(adapter)

    assert len(client.submitted) == 1
    coid = client.submitted[0].client_order_id
    assert coid.startswith(f"{plain_id}-try-") and len(coid) <= 128
    assert adapter._heal_reprotect_leg_tag(coid) == leg_id
    outcomes = [row.get("detail", {}).get("outcome") for row in audits]
    assert "stop_replaced" in outcomes and "place_failed" not in outcomes


@pytest.mark.parametrize("status", ["new", "held", "done_for_day", "partially_filled", "filled"])
def test_a_heal_id_a_live_order_carries_is_never_sent_again(monkeypatch, status) -> None:
    """A lost response to the first try: its stop works or sold, a second would double it."""
    client, adapter, _audits, _plain_id, _leg_id = _lost_stop_with_used_heal_id(
        monkeypatch, status
    )

    _run_heal(adapter)

    assert client.submitted == []


def test_an_unreadable_first_heal_is_not_doubled(monkeypatch) -> None:
    client, adapter, _audits, _plain_id, _leg_id = _lost_stop_with_used_heal_id(
        monkeypatch, "canceled"
    )

    def unreadable(_client_id):
        raise TimeoutError("read timed out")

    client.get_order_by_client_id = unreadable

    _run_heal(adapter)

    assert client.submitted == []


def test_the_top_up_of_an_underfilled_exit_gets_its_own_order_id(monkeypatch) -> None:
    """#832: the first stop of the same exit already carries the plain id."""
    entry_id = str(uuid4())
    client = _FakeTradingClient(
        orders=[
            _working_oco(qty=6.0),
            _FakeOrder(
                id="exit-1", symbol="AAPL", side="sell", order_type="market", qty=4.0,
                status="expired",
            ),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
    )
    book = _enforce_unique_client_order_ids(client)
    plain_id = f"{entry_id}-reprotect-sig-1"
    book[plain_id] = client.orders[0]
    adapter = _adapter(client)
    _patch_pending_reprotections(
        monkeypatch,
        [
            _reprotect_row(
                {"side": "sell", "stop_price": 190.0, "entry_signal_id": entry_id},
                broker_order_id="exit-1",
            )
        ],
    )
    cleared = _patch_marker_clears(monkeypatch)

    asyncio.run(adapter._recover_exit_reprotections())

    assert [float(order.qty) for order in client.submitted] == [4.0]
    assert client.submitted[0].client_order_id.startswith(f"{plain_id}-try-")
    assert cleared == ["sig-1"]


@pytest.mark.parametrize(
    ("status", "placed"), [("canceled", True), ("new", False), ("filled", False)]
)
def test_an_exits_first_stop_reuses_an_id_only_after_its_order_died(
    monkeypatch, status, placed
) -> None:
    """A replayed marker (restart recovery) sends the id the exit already used."""
    entry_id = str(uuid4())
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 10.0)])
    book = _enforce_unique_client_order_ids(client)
    plain_id = f"{entry_id}-reprotect-sig-1"
    book[plain_id] = _FakeOrder(
        "earlier", "AAPL", "sell", order_type="stop", qty=10.0, status=status
    )
    adapter = _adapter(client)
    plan = {
        "symbol": "AAPL",
        "side": "sell",
        "stop_price": 190.0,
        "entry_signal_id": entry_id,
    }

    result = asyncio.run(
        adapter._place_exit_protection(
            client, plan, qty=10.0, signal_id="sig-1", reason="restart recovery"
        )
    )

    assert result is placed
    assert [order.client_order_id.startswith(f"{plain_id}-try-") for order in client.submitted] == (
        [True] if placed else []
    )
