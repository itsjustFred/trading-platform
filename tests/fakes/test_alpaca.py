"""Contract tests: the Alpaca fake behaves like the broker.

These pin the *fake's* broker behaviour, not any adapter. A test module that
migrates onto :class:`FakeAlpacaTradingClient` relies on every one of these,
so a fake that silently stopped modelling Alpaca breaks here first.
"""

from __future__ import annotations

import asyncio
import inspect
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, OrderType, TimeInForce
from alpaca.trading.requests import (
    GetOrderByIdRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    ReplaceOrderRequest,
    StopLimitOrderRequest,
    StopLossRequest,
    StopOrderRequest,
    TakeProfitRequest,
)

from tests.fakes.alpaca import (
    _FAKE_NON_RESERVING_RESTING_STATUSES,
    _RESERVING_ORDER_STATUSES,
    _TERMINAL_ORDER_STATUSES,
    ALPACA_DEFAULT_PAGE_SIZE,
    FakeAlpacaOrder,
    FakeAlpacaPositionRow,
    FakeAlpacaTradingClient,
    FakeTradingStream,
    _float,
    fake_alpaca_transport,
    wire_alpaca_adapter,
)

AAPL = "AAPL"


def _buy(symbol: str = AAPL, qty: float = 10.0, **kwargs) -> MarketOrderRequest:
    """A resting buy: a limit order when a limit is given, otherwise a market order."""
    client_order_id = kwargs.pop("client_order_id", f"signal-{symbol}")
    limit_price = kwargs.pop("limit_price", None)
    base = dict(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY,
        time_in_force=kwargs.pop("time_in_force", TimeInForce.GTC),
        client_order_id=client_order_id,
    )
    if limit_price is None:
        return MarketOrderRequest(**base, **kwargs)
    return LimitOrderRequest(limit_price=limit_price, **base, **kwargs)


def _status_all_page(client, *, limit=ALPACA_DEFAULT_PAGE_SIZE, until=None, after=None):
    """Walk the ``status=all`` listing exactly as ``_list_orders_status_all`` does."""
    return client.get_orders(
        filter=SimpleNamespace(
            status="all", symbols=None, nested=True, limit=limit, until=until, after=after
        )
    )


# ── acknowledgement before the fill ──────────────────────────────────────────


def test_a_submission_is_acknowledged_and_is_not_a_fill() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    order = client.submit_order(_buy())

    assert order.filled_qty == 0.0, "the submit response is an acknowledgement, not a fill"
    assert client.trade_updates == [], "no fill arrives with the acknowledgement"
    assert client.position(AAPL) == 0.0, "nothing is on the book until the fill lands"
    assert client.working_orders(), "the order is on the book while it is unfilled"


def test_a_missing_mark_price_is_an_error_not_a_fabricated_price() -> None:
    client = FakeAlpacaTradingClient()
    client.submit_order(_buy())

    with pytest.raises(KeyError, match="no mark price"):
        client.advance(30.0)


def test_a_non_finite_mark_price_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="must be finite"):
        FakeAlpacaTradingClient(mark_prices={AAPL: float("nan")})


def test_a_non_finite_mark_price_is_rejected_by_set_mark_price() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    with pytest.raises(ValueError, match="must be finite"):
        client.set_mark_price(AAPL, float("inf"))


def test_float_passes_non_finite_values_through() -> None:
    # _float must not coerce NaN/inf to 0.0: non-finite wire values have to
    # reach the adapter's refusal path (see _float's contract in alpaca.py).
    # Only an unparseable value falls back to 0.0.
    assert math.isnan(_float("nan"))
    assert math.isinf(_float("inf"))
    assert math.isinf(_float("-inf"))
    assert _float("1.5") == 1.5
    assert _float("junk") == 0.0
    assert _float(None) == 0.0


def test_a_nan_qty_is_refused_at_submit_not_zeroed() -> None:
    # A poison quantity must reach a refusal, not be zeroed into a resting
    # order the adapter's checks never see.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    request = _buy()
    request.qty = float("nan")

    with pytest.raises(APIError, match="invalid qty"):
        client.submit_order(request)

    assert client.orders == []


def test_a_zero_qty_order_is_refused_at_submit_not_parked() -> None:
    # The real API rejects a quantity order with no positive qty; the fake
    # must not rest a 0-share order the adapter's checks never see.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    request = _buy(qty=0.0)

    with pytest.raises(APIError, match="invalid qty"):
        client.submit_order(request)

    assert client.orders == []


def test_a_nan_notional_is_refused_instead_of_skipping_qty_checks() -> None:
    # A non-finite notional must not read as "a notional order" and bypass
    # every submit-time check; the real API refuses it.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    request = MarketOrderRequest(
        symbol=AAPL,
        notional=100.0,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTC,
    )
    request.notional = float("nan")

    with pytest.raises(APIError, match="invalid notional"):
        client.submit_order(request)

    assert client.orders == []


def test_a_non_finite_limit_price_is_refused_not_dropped() -> None:
    # A provided NaN price must reach a broker refusal, not silently become
    # "no limit" and rest in the book — the same rule replace_order applies.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    request = LimitOrderRequest(
        symbol=AAPL,
        qty=10.0,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTC,
        limit_price=95.0,
        client_order_id="signal-limit-nan",
    )
    request.limit_price = float("nan")

    with pytest.raises(APIError, match="invalid limit_price"):
        client.submit_order(request)

    assert client.orders == []


def test_a_non_finite_bracket_leg_price_is_refused() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    request = MarketOrderRequest(
        symbol=AAPL,
        qty=10.0,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTC,
        order_class=OrderClass.BRACKET,
        stop_loss=StopLossRequest(stop_price=95.0),
        take_profit=TakeProfitRequest(limit_price=110.0),
        client_order_id="signal-bracket-nan",
    )
    assert request.stop_loss is not None
    request.stop_loss.stop_price = float("nan")

    with pytest.raises(APIError, match="invalid stop_price"):
        client.submit_order(request)

    assert client.orders == []


def test_a_non_finite_close_qty_is_refused() -> None:
    # A NaN close quantity must not read as "no qty given" and close the
    # whole position.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    client.submit_order(_buy())
    client.advance(30.0)

    with pytest.raises(APIError, match="invalid qty"):
        client.close_position(AAPL, SimpleNamespace(qty=float("nan")))

    assert client.position(AAPL) == 10.0


def test_a_raising_rejection_rule_surfaces_instead_of_accepting() -> None:
    def _boom(request):
        raise RuntimeError("rule bug")

    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0}, reject_submissions=_boom
    )
    request = _buy()

    with pytest.raises(RuntimeError, match="rule bug"):
        client.submit_order(request)


def test_the_fill_lands_later_and_is_the_only_one() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, fill_seconds=1.0)
    order = client.submit_order(_buy())

    assert client.advance(0.5) == []

    updates = client.advance(1.0)

    assert [update.event for update in updates] == ["fill"]
    assert str(order.status.value) == "filled"
    assert order.filled_qty == 10.0
    assert client.position(AAPL) == 10.0
    assert updates[0].order.filled_qty == 10.0, (
        "the stream event carries the CUMULATIVE filled quantity"
    )
    assert updates[0].order is not order, "the event carries a broker snapshot, not the row"


def test_a_limit_order_rests_until_the_mark_reaches_it() -> None:
    """A buy limit executes once the market is at or below it: at a mark above the
    limit it rests, and a double that filled anything on submit would hide it.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(_buy(limit_price=95.0))

    client.advance(60.0)
    assert order.filled_qty == 0.0, "a limit below the mark does not fill"

    client.set_mark_price(AAPL, 95.0)
    client.advance(1.0)
    assert order.filled_qty == 10.0
    assert [update.event for update in client.trade_updates] == ["fill"]


def test_a_marketable_limit_order_fills_at_the_mark_not_the_limit() -> None:
    """A buy limit above the mark is marketable on arrival: it fills at the
    mark (price improvement), not parked until the market rises to the limit -
    that is stop-order semantics, not limit semantics."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(_buy(limit_price=105.0))

    client.advance(30.0)

    assert order.filled_qty == 10.0
    assert order.filled_avg_price == pytest.approx(100.0)


def _sell(symbol: str = AAPL, qty: float = 10.0, **kwargs) -> Any:
    """The sell-side mirror of ``_buy``: market by default, limit on request."""
    client_order_id = kwargs.pop("client_order_id", f"signal-{symbol}")
    limit_price = kwargs.pop("limit_price", None)
    base = dict(
        symbol=symbol,
        qty=qty,
        side=OrderSide.SELL,
        time_in_force=kwargs.pop("time_in_force", TimeInForce.GTC),
        client_order_id=client_order_id,
    )
    if limit_price is None:
        return MarketOrderRequest(**base, **kwargs)
    return LimitOrderRequest(limit_price=limit_price, **base, **kwargs)


def test_a_sell_limit_order_rests_until_the_mark_reaches_it() -> None:
    """A sell limit executes once the market is at or above it."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, allow_shorting=True)
    order = client.submit_order(_sell(limit_price=105.0))

    client.advance(60.0)
    assert order.filled_qty == 0.0, "a limit above the mark does not fill a sell"

    client.set_mark_price(AAPL, 105.0)
    client.advance(1.0)
    assert order.filled_qty == 10.0
    assert order.filled_avg_price == pytest.approx(105.0)


def test_a_buy_stop_order_fills_once_the_mark_reaches_the_stop() -> None:
    """A plain buy stop rests below the mark and fills when the mark rises to it."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(
        StopOrderRequest(
            symbol=AAPL,
            qty=10.0,
            side=OrderSide.BUY,
            stop_price=105.0,
            time_in_force=TimeInForce.GTC,
            client_order_id="signal-stop-buy",
        )
    )

    client.advance(60.0)
    assert order.filled_qty == 0.0

    client.set_mark_price(AAPL, 105.0)
    client.advance(1.0)
    assert order.filled_qty == 10.0


def test_a_sell_stop_order_fills_once_the_mark_reaches_the_stop() -> None:
    """A plain sell stop rests above the mark and fills when the mark falls to it."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, allow_shorting=True)
    order = client.submit_order(
        StopOrderRequest(
            symbol=AAPL,
            qty=10.0,
            side=OrderSide.SELL,
            stop_price=95.0,
            time_in_force=TimeInForce.GTC,
            client_order_id="signal-stop-sell",
        )
    )

    client.advance(60.0)
    assert order.filled_qty == 0.0

    client.set_mark_price(AAPL, 95.0)
    client.advance(1.0)
    assert order.filled_qty == 10.0


def test_a_buy_stop_limit_waits_for_the_stop_then_works_as_a_limit() -> None:
    """A buy stop-limit rests until the mark reaches the stop, then fills at
    the limit or better - and the trigger persists if the mark retreats."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(
        StopLimitOrderRequest(
            symbol=AAPL,
            qty=10.0,
            side=OrderSide.BUY,
            stop_price=105.0,
            limit_price=103.0,
            time_in_force=TimeInForce.GTC,
            client_order_id="signal-stop-limit-buy",
        )
    )

    client.advance(60.0)
    assert order.filled_qty == 0.0, "below the stop the order cannot fill"

    # The stop triggers at 106 but the limit (103) is not yet marketable.
    client.set_mark_price(AAPL, 106.0)
    client.advance(1.0)
    assert order.filled_qty == 0.0, "triggered, but the limit has not been reached"

    # The mark retreats below the stop: the trigger must persist, and the
    # limit is now marketable (101 <= 103), so the order fills at the mark.
    client.set_mark_price(AAPL, 101.0)
    client.advance(1.0)
    assert order.filled_qty == 10.0
    assert order.filled_avg_price == pytest.approx(101.0)


def test_a_sell_stop_limit_waits_for_the_stop_then_works_as_a_limit() -> None:
    """A sell stop-limit rests until the mark falls to the stop, then fills at
    the limit or better - and the trigger persists if the mark recovers."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, allow_shorting=True)
    order = client.submit_order(
        StopLimitOrderRequest(
            symbol=AAPL,
            qty=10.0,
            side=OrderSide.SELL,
            stop_price=95.0,
            limit_price=97.0,
            time_in_force=TimeInForce.GTC,
            client_order_id="signal-stop-limit-sell",
        )
    )

    client.advance(60.0)
    assert order.filled_qty == 0.0, "above the stop the order cannot fill"

    # The stop triggers at 94 but the limit (97) is not yet marketable.
    client.set_mark_price(AAPL, 94.0)
    client.advance(1.0)
    assert order.filled_qty == 0.0, "triggered, but the limit has not been reached"

    # The mark recovers above the stop: the trigger must persist, and the
    # limit is now marketable (99 >= 97), so the order fills at the mark.
    client.set_mark_price(AAPL, 99.0)
    client.advance(1.0)
    assert order.filled_qty == 10.0
    assert order.filled_avg_price == pytest.approx(99.0)


def test_a_stop_limit_bracket_leg_waits_for_its_stop() -> None:
    """A bracket stop-loss carrying a limit price is a stop-limit leg: it must
    not fill the moment the parent fills - the stop has to trigger first."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(
        MarketOrderRequest(
            symbol=AAPL,
            qty=10.0,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC,
            order_class=OrderClass.BRACKET,
            stop_loss=StopLossRequest(stop_price=95.0, limit_price=94.0),
            take_profit=TakeProfitRequest(limit_price=110.0),
            client_order_id="signal-bracket-stop-limit",
        )
    )
    client.advance(30.0)
    assert order.filled_qty == 10.0
    stop = order.legs[0]
    assert stop.stop_price == 95.0
    assert stop.limit_price == 94.0

    client.advance(60.0)
    assert str(stop.status.value) != "filled", (
        "the stop-limit leg filled without its stop ever triggering"
    )

    client.set_mark_price(AAPL, 95.0)
    client.advance(1.0)
    assert str(stop.status.value) == "filled"
    assert stop.filled_avg_price == pytest.approx(95.0)


def test_an_oco_exit_order_is_the_take_profit_with_a_working_stop_leg() -> None:
    """Alpaca's OCO parent IS the take-profit: the limit price arrives on
    ``take_profit.limit_price``, only the stop-loss nests as a child, and the
    child works from the start on the SAME side as the parent."""
    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0},
        positions=[
            FakeAlpacaPositionRow(symbol=AAPL, qty=10.0, avg_entry_price=100.0)
        ],
    )

    oco = client.submit_order(
        LimitOrderRequest(
            symbol=AAPL,
            qty=6.0,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.GTC,
            order_class=OrderClass.OCO,
            take_profit=TakeProfitRequest(limit_price=210.0),
            stop_loss=StopLossRequest(stop_price=190.0),
            client_order_id="oco-exit",
        )
    )

    assert oco.limit_price == pytest.approx(210.0), "the parent carries the TP price"
    (leg,) = oco.legs
    assert leg.side == OrderSide.SELL, "an OCO leg is the parent's side, not opposing"
    assert leg.stop_price == pytest.approx(190.0)
    assert str(leg.status.value) == "new", "the stop protects now, not after a parent fill"
    assert client.reserved_qty(AAPL) == pytest.approx(6.0), (
        "the pair reserves the shared quantity once, not twice"
    )

    client.set_mark_price(AAPL, 190.0)
    client.advance(5.0)

    assert str(leg.status.value) == "filled"
    assert str(oco.status.value) == "canceled", "the take-profit leg is removed"


# ── the listing ──────────────────────────────────────────────────────────────


def test_status_open_hides_terminal_orders_and_status_all_keeps_them() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0, "MSFT": 100.0})
    working = client.submit_order(_buy(limit_price=95.0))
    filled = client.submit_order(_buy("MSFT"))
    client.advance(30.0)
    client.cancel_order_by_id(working.id)

    open_page = client.get_orders(filter=SimpleNamespace(status="open", limit=500))
    all_page = _status_all_page(client)

    assert filled.id in {order.id for order in all_page}
    assert filled.id not in {order.id for order in open_page}
    assert working.id not in {order.id for order in open_page}


def test_the_fakes_terminal_set_is_the_adapters() -> None:
    """The fake's book and the adapter's general terminal set agree.

    ``_TERMINAL_ORDER_STATUSES`` decides which orders this fake's open listing
    hides and which it refuses to cancel. It is tied to the adapter's general
    terminal set - the one the ancestor walk, exit markers and cancel excusal
    read - NOT to the sweeps' resting boundary: ``done_for_day`` stays terminal
    here because this fake's ``status=open`` page does not list it, while the
    sweeps keep such a leg resting because it resumes next session. A copy
    edited on one side only makes the fake model a broker production no longer
    agrees with, and a real divergence would land green, so the copies are
    tied together.
    """
    import live_runner.alpaca_adapter as alpaca_module

    assert frozenset(_TERMINAL_ORDER_STATUSES) == alpaca_module._TERMINAL_ORDER_STATUSES


def test_nothing_the_fake_reserves_is_sweep_gone_for_the_adapter() -> None:
    """What holds a position's quantity cannot be gone for the sweeps.

    The adapter's sweeps call a leg gone exactly when its status is in
    ``_SWEEP_GONE_LEG_STATUSES``; this fake refuses a close while a reducing
    order in ``_RESERVING_ORDER_STATUSES`` still holds the position's size. A
    status in both would let the flatten verify clear over an order that is
    still holding the position's quantity, and the orphan sweep skip one that
    can still fill. The assertion is the second, independent tripwire on that
    boundary - it lives beside the fake rather than in the adapter test file's
    mirror, so reclassifying one of these statuses is red here too.
    """
    import live_runner.alpaca_adapter as alpaca_module

    assert (
        frozenset(_RESERVING_ORDER_STATUSES)
        & alpaca_module._SWEEP_GONE_LEG_STATUSES
        == frozenset()
    )


def test_the_fakes_reservation_gap_is_exactly_the_named_statuses() -> None:
    """The statuses this fake does not reserve are the ones it names.

    The gap between the adapter's resting boundary and this fake's
    reservation set is a judgement, so it is asserted: a status that moves
    across either boundary without this list being edited with it is red
    here, rather than the two models drifting while every test stays green.
    """
    from alpaca.trading.enums import OrderStatus

    import live_runner.alpaca_adapter as alpaca_module

    resting = {
        status.value for status in OrderStatus
    } - alpaca_module._SWEEP_GONE_LEG_STATUSES

    assert (
        resting - frozenset(_RESERVING_ORDER_STATUSES)
        == _FAKE_NON_RESERVING_RESTING_STATUSES
    )


def test_a_status_all_listing_pages_and_lands_every_order_once() -> None:
    client = FakeAlpacaTradingClient()
    submitted = [client.submit_order(_buy(f"S{index}")) for index in range(120)]

    walked: set[str] = set()
    pages: list[int] = []
    until = None
    for _ in range(10):
        page = _status_all_page(client, until=until)
        pages.append(len(page))
        walked.update(order.id for order in page)
        if len(page) < ALPACA_DEFAULT_PAGE_SIZE:
            break
        # ``until`` is inclusive, so the bound steps one microsecond past the
        # page's oldest order - exactly what ``_list_orders_status_all`` does.
        until = min(order.submitted_at for order in page) + timedelta(microseconds=1)

    assert pages == [ALPACA_DEFAULT_PAGE_SIZE, ALPACA_DEFAULT_PAGE_SIZE, 24], (
        "a listing longer than one page comes back in page-sized chunks"
    )
    assert walked == {order.id for order in submitted}, (
        "a full walk of a paginated listing must reach every order exactly once"
    )


def test_a_full_page_is_returned_when_the_bigger_book_needs_it() -> None:
    client = FakeAlpacaTradingClient()
    for index in range(120):
        client.submit_order(_buy(f"S{index}"))

    page = client.get_orders(filter=SimpleNamespace(status="open", limit=500))

    assert len(page) == 120, "a request for the maximum page is not truncated to the default"


def test_a_full_page_makes_the_next_page_short() -> None:
    """The page is a page, not a whole book: after it there is more to ask for."""
    client = FakeAlpacaTradingClient()
    for index in range(120):
        client.submit_order(_buy(f"S{index}"))

    first = _status_all_page(client)

    assert len(first) == ALPACA_DEFAULT_PAGE_SIZE
    assert len(_status_all_page(client, after=None)) == len(first)


def test_a_symbol_filter_scopes_the_listing() -> None:
    client = FakeAlpacaTradingClient()
    client.submit_order(_buy("AAPL"))
    client.submit_order(_buy("MSFT"))

    page = client.get_orders(
        filter=SimpleNamespace(status="open", limit=500, symbols=["aapl"])
    )

    assert [order.symbol for order in page] == ["AAPL"]


def test_an_unknown_order_id_is_a_broker_not_found() -> None:
    client = FakeAlpacaTradingClient()

    with pytest.raises(APIError) as failure:
        client.get_order_by_id("nope")

    assert "not found" in str(failure.value)


def test_get_order_by_id_takes_the_nested_request_and_records_the_call() -> None:
    """alpaca-py's ``get_order_by_id`` takes an optional ``GetOrderByIdRequest``;
    the fake must accept it and hand legs back only when ``nested`` asks."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    parent = _bracket(client)

    nested = client.get_order_by_id(parent.id, GetOrderByIdRequest(nested=True))
    assert [leg.id for leg in nested.legs] == [leg.id for leg in parent.legs]

    flat = client.get_order_by_id(parent.id)
    assert flat.legs == [], "a flat fetch never carries the bracket legs"
    assert client.order_by_id_calls == [
        (parent.id, client.order_by_id_calls[0][1]),
        (parent.id, None),
    ]
    assert client.order_by_id_calls[0][1].nested is True


def test_get_order_by_client_id_never_returns_bracket_legs() -> None:
    """The by-client-id endpoint has no ``nested`` option: legs stay hidden,
    exactly why the adapter prefers the stored-id fetch when it has one."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    parent = _bracket(client)

    fetched = client.get_order_by_client_id("signal-bracket")

    assert fetched.id == parent.id
    assert fetched.legs == []


def test_the_order_lookups_take_the_same_parameter_names_as_alpaca_py() -> None:
    """The adapter may call these by keyword (``filter=``), so a fake whose
    parameter names drift from ``TradingClient`` would raise ``TypeError`` on
    a path the adapter then silently retries flat."""
    from alpaca.trading.client import TradingClient

    for name in ("get_order_by_id", "get_order_by_client_id"):
        real = list(inspect.signature(getattr(TradingClient, name)).parameters)
        fake = list(inspect.signature(getattr(FakeAlpacaTradingClient, name)).parameters)
        assert fake == real, f"{name}: fake takes {fake}, alpaca-py takes {real}"


# ── the position book ────────────────────────────────────────────────────────


def test_a_position_nets_and_disappears_once_flat() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    client.submit_order(_buy(qty=10.0))
    client.advance(5.0)
    client.submit_order(
        MarketOrderRequest(
            symbol=AAPL, qty=4, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
        )
    )
    client.advance(5.0)

    assert client.position(AAPL) == 6.0
    remaining = client.get_all_positions()
    assert [row.qty for row in remaining] == [6.0]

    client.submit_order(
        MarketOrderRequest(
            symbol=AAPL, qty=6, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
        )
    )
    client.advance(5.0)
    assert client.position(AAPL) == 0.0
    assert client.get_all_positions() == [], "Alpaca drops a flat position from its listing"


def test_a_netted_book_refuses_to_open_short() -> None:
    """The refusal happens at SUBMIT, before the order is booked.

    Alpaca rejects an opening short on a long-only account inside the
    ``submit_order`` call itself - the order never reaches the book, so an
    adapter that only discovers the failure at fill time cannot exist here.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    with pytest.raises(APIError) as failure:
        client.submit_order(
            MarketOrderRequest(
                symbol=AAPL, qty=5, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
            )
        )

    assert failure.value.status_code == 403
    assert client.orders == [], "a refused submission never reaches the book"
    assert client.positions == {}


def test_a_two_way_book_may_go_short() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, allow_shorting=True)
    client.submit_order(
        MarketOrderRequest(
            symbol=AAPL, qty=5, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
        )
    )
    client.advance(5.0)

    assert client.position(AAPL) == -5.0


def test_short_entries_accumulate_and_a_flip_resets_to_the_fill() -> None:
    """``avg_entry_price`` must weight both sides and reset on a flip.

    Shorts accumulate like longs; a fill that only reduces the short keeps
    its entry; a fill that crosses flat re-seeds the residual at the fill
    price — blending the two sides would misprice the new position.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, allow_shorting=True)

    def _sell(qty: float, cid: str) -> MarketOrderRequest:
        return MarketOrderRequest(
            symbol=AAPL,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.GTC,
            client_order_id=cid,
        )

    client.submit_order(_sell(5.0, "short-1"))
    client.advance(5.0)
    client.set_mark_price(AAPL, 90.0)
    client.submit_order(_sell(5.0, "short-2"))
    client.advance(5.0)

    row = client.positions[AAPL]
    assert _float(row.qty) == -10.0
    assert _float(row.avg_entry_price) == pytest.approx(95.0)

    # A partial cover shrinks the short but keeps its entry.
    client.set_mark_price(AAPL, 80.0)
    client.submit_order(_buy(qty=4.0, client_order_id="cover-1"))
    client.advance(5.0)
    assert _float(client.positions[AAPL].avg_entry_price) == pytest.approx(95.0)

    # Crossing flat leaves a long whose entry is the flip fill, not a blend.
    client.set_mark_price(AAPL, 70.0)
    client.submit_order(_buy(qty=10.0, client_order_id="flip"))
    client.advance(5.0)
    row = client.positions[AAPL]
    assert _float(row.qty) == 4.0
    assert _float(row.avg_entry_price) == pytest.approx(70.0)


# ── bracket / OTO legs ───────────────────────────────────────────────────────


def _bracket(client: FakeAlpacaTradingClient, **kwargs) -> object:
    return client.submit_order(
        MarketOrderRequest(
            symbol=AAPL,
            qty=10.0,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC,
            order_class=OrderClass.BRACKET,
            stop_loss=StopLossRequest(stop_price=95.0),
            take_profit=TakeProfitRequest(limit_price=110.0),
            client_order_id="signal-bracket",
            **kwargs,
        )
    )


def test_a_submit_response_carries_the_bracket_legs_nested() -> None:
    """``_register_bracket_legs`` reads the submit response: it must have them."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    order = _bracket(client)

    assert [leg.order_type for leg in order.legs] == [OrderType.STOP, OrderType.LIMIT]
    assert [leg.stop_price for leg in order.legs] == [95.0, None]
    assert [leg.limit_price for leg in order.legs] == [None, 110.0]
    assert all(leg.side == OrderSide.SELL for leg in order.legs)
    assert all(leg.parent_order_id == order.id for leg in order.legs)
    assert {leg.id for leg in order.legs}.isdisjoint({order.id})


def test_submissions_and_submission_requests_stay_in_lockstep() -> None:
    """``submissions`` (book rows) and ``submission_requests`` (raw payloads)
    are appended on the same path; a divergence would let a "exactly one
    submit reached the broker" assertion pass against a disagreeing book."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    _bracket(client)
    client.submit_order(_buy(qty=1.0, client_order_id="plain-1"))

    assert len(client.submissions) == len(client.submission_requests) == 2
    assert client.submission_requests[0].take_profit.limit_price == 110.0
    assert client.submission_requests[0].stop_loss.stop_price == 95.0


def test_legs_are_held_until_the_parent_fills_and_then_go_working() -> None:
    """On the parent fill the take-profit leg goes working; the stop stays held.

    Observed on Alpaca paper (#245): the SL leg rests at the broker but is
    absent from every ``status=open`` listing and reachable only as a leg of
    the filled parent in ``status=all`` - yet it still fills when its stop is
    touched.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = _bracket(client)
    assert all(leg.status == OrderStatus.HELD for leg in order.legs)

    client.advance(30.0)

    assert order.filled_qty == 10.0
    stop, target = order.legs
    assert target.status == OrderStatus.NEW, "the TP leg goes working on the parent fill"
    assert stop.status == OrderStatus.HELD, "the SL leg stays held (#245)"
    assert client.reserved_qty(AAPL) == 10.0, (
        "an OCO pair reserves the parent's quantity once, not twice"
    )


def test_a_held_stop_leg_still_protects_the_position() -> None:
    """Invisible to ``status=open`` but live: its stop fill lands on ``advance``."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = _bracket(client)
    client.advance(30.0)
    stop, target = order.legs

    open_page = client.get_orders(
        filter=SimpleNamespace(status="open", symbols=None, nested=True, limit=500)
    )
    assert [row.id for row in open_page] == [target.id], (
        "the working TP leg is the only top-level open row; the held SL is not listed"
    )

    client.set_mark_price(AAPL, 94.0)
    client.advance(5.0)

    assert str(stop.status.value) == "filled"
    assert str(target.status.value) == "canceled", "the OCO sibling is removed"
    assert client.position(AAPL) == 0.0


def test_a_filling_leg_removes_its_oco_sibling() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = _bracket(client)
    client.advance(30.0)
    stop, target = order.legs

    client.set_mark_price(AAPL, 94.0)
    client.advance(5.0)

    assert str(stop.status.value) == "filled"
    assert str(target.status.value) == "canceled", "the OCO sibling is removed"
    assert client.position(AAPL) == 0.0
    assert client.reserved_qty(AAPL) == 0.0


def test_a_close_is_refused_while_a_bracket_reserves_the_quantity() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    _bracket(client)
    client.advance(30.0)

    with pytest.raises(APIError) as failure:
        client.close_position(AAPL)

    assert "reserv" in str(failure.value), "the flatten must cancel its protections first"


def test_a_close_is_accepted_once_nothing_reserves_the_quantity() -> None:
    """``close_position`` answers accepted; the fill lands on ``advance``.

    Alpaca's ``DELETE /v2/positions/{symbol}`` returns a pending_new/accepted
    order, not a fill - the fill arrives on the stream later, sometimes before
    the HTTP response (the race ``_FLATTEN_IN_FLIGHT_TTL_SECONDS`` exists for).
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    client.submit_order(_buy())
    client.advance(30.0)

    closed = client.close_position(AAPL)

    assert closed.qty == 10.0
    assert str(closed.status.value) in {"pending_new", "new", "accepted"}
    assert client.position(AAPL) == 10.0, "the position is still open at ack time"
    assert client.close_calls == [AAPL]

    client.advance(2.0)

    assert client.position(AAPL) == 0.0
    assert str(closed.status.value) == "filled"
    assert [update.event for update in client.trade_updates][-1] == "fill"


def test_a_close_fill_can_be_delayed_like_any_other_order() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, fill_seconds=5.0)
    client.submit_order(_buy())
    client.advance(30.0)

    closed = client.close_position(AAPL)
    client.advance(0.0)

    assert str(closed.status.value) != "filled", "the close is not instant by default"
    assert client.position(AAPL) == 10.0

    client.advance(5.0)
    assert client.position(AAPL) == 0.0


# ── partial fills ────────────────────────────────────────────────────────────


def test_a_partially_filled_order_rests_for_the_remainder() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, partial_fill_ratio=0.5)
    order = client.submit_order(_buy(qty=4.0))

    first = client.advance(30.0)

    assert [update.event for update in first] == ["partial_fill"]
    assert 0.0 < order.filled_qty < 4.0
    assert client.position(AAPL) == order.filled_qty

    client.advance(30.0)
    client.advance(30.0)
    assert order.filled_qty == 4.0
    assert client.position(AAPL) == 4.0
    assert [update.event for update in client.trade_updates] == [
        "partial_fill",
        "partial_fill",
        "fill",
    ], "every chunk of a partial fill is its own trade update"


def test_a_partial_fill_never_exceeds_the_requested_quantity() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, partial_fill_ratio=0.9)
    order = client.submit_order(_buy(qty=5.0))
    for _ in range(20):
        client.advance(30.0)

    assert order.filled_qty == 5.0


# ── refusals ─────────────────────────────────────────────────────────────────


def test_a_submission_the_broker_refuses_raises_an_api_error() -> None:
    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0},
        reject_submissions=lambda request: "insufficient buying power",
    )

    request = _buy()
    with pytest.raises(APIError) as failure:
        client.submit_order(request)

    assert "insufficient buying power" in str(failure.value)
    assert client.orders == [], "a refused submission never reaches the book"


def test_a_short_sale_is_refused_before_the_order_is_booked() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    request = MarketOrderRequest(
        symbol=AAPL, qty=5, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
    )
    with pytest.raises(APIError) as failure:
        client.submit_order(request)

    assert failure.value.status_code == 403
    assert "insufficient qty" in str(failure.value)
    assert client.orders == [], "a refused submission never reaches the book"
    assert client.positions == {}, "an unbookable fill never creates a position"


def test_an_exit_larger_than_the_unreserved_quantity_is_refused_at_submit() -> None:
    """A sell exceeding what working orders leave unreserved never reaches the book."""
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    client.submit_order(_buy(qty=10.0))
    client.advance(30.0)
    # A resting sell (limit above the mark, so it cannot fill) reserves 4 of
    # the 10 shares.
    client.submit_order(
        LimitOrderRequest(
            symbol=AAPL,
            qty=4.0,
            side=OrderSide.SELL,
            limit_price=110.0,
            time_in_force=TimeInForce.GTC,
            client_order_id="signal-exit-1",
        )
    )

    with pytest.raises(APIError) as failure:
        client.submit_order(
            MarketOrderRequest(
                symbol=AAPL, qty=7.0, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
            )
        )

    assert "insufficient qty" in str(failure.value)
    assert len(client.orders) == 2, "the refused exit was never booked"


def test_a_rejection_sequence_is_consumed_in_order() -> None:
    """``reject_submissions=["first", "second"]`` refuses twice, then accepts."""
    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0}, reject_submissions=["first refusal", "second refusal"]
    )

    first = _buy()
    second = _buy()
    third = _buy()
    with pytest.raises(APIError, match="first refusal"):
        client.submit_order(first)
    with pytest.raises(APIError, match="second refusal"):
        client.submit_order(second)

    order = client.submit_order(third)
    assert str(order.status.value) != "rejected", "the sequence is drained, not repeated"


def test_a_flat_listing_returns_working_legs_as_their_own_rows() -> None:
    """Without ``nested=True`` Alpaca lists every working order flat.

    Held legs never appear in ``status=open`` at all (#245); once the parent
    fills, the take-profit leg goes working and surfaces as its own row while
    the held stop leg stays invisible.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = _bracket(client)

    flat = client.get_orders(filter=SimpleNamespace(status="open", limit=500))
    assert [row.id for row in flat] == [order.id], (
        "before the parent fills only it is open; both legs are held"
    )

    client.advance(30.0)
    target = order.legs[1]  # legs sort stop-first; index 1 is the take-profit

    flat = client.get_orders(filter=SimpleNamespace(status="open", limit=500))
    nested = client.get_orders(
        filter=SimpleNamespace(status="open", limit=500, nested=True)
    )
    assert [row.id for row in flat] == [target.id], (
        "the working TP leg is its own row; the held SL leg is not listed"
    )
    assert all(row.legs == [] for row in flat)
    assert [row.id for row in nested] == [target.id]


def test_terminal_transitions_reach_the_stream_as_trade_updates() -> None:
    """Alpaca pushes ``rejected``/``canceled`` updates, not only fills.

    The adapter's ``_GONE_WITHOUT_EXECUTING`` set is fed by exactly these
    events; a fake that only ever emitted fills could not exercise it.
    """
    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0},
        reject_after_acknowledgement=lambda request: "post-ack refusal",
    )
    rejected = client.submit_order(_buy())
    client.advance(30.0)

    assert [update.event for update in client.trade_updates] == ["rejected"]
    assert str(rejected.status.value) == "rejected"

    working = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = working.submit_order(_buy(limit_price=95.0))
    working.cancel_order_by_id(order.id)

    assert [update.event for update in working.trade_updates] == ["canceled"]


def test_a_rejection_the_broker_makes_after_acknowledging_leaves_the_book() -> None:
    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0},
        reject_after_acknowledgement=lambda request: "rejected by the exchange",
    )
    order = client.submit_order(_buy(limit_price=95.0))
    assert str(order.status.value) == "accepted", "the acknowledgement came back accepted"

    client.advance(2.0)

    assert str(order.status.value) == "rejected"
    assert order.failed_reason == "rejected by the exchange"
    assert client.position(AAPL) == 0.0
    assert order.id not in {working.id for working in client.working_orders()}


# ── time in force ────────────────────────────────────────────────────────────


def test_a_day_order_expires_at_the_session_end() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 1.0})
    order = client.submit_order(_buy(qty=1.0, time_in_force=TimeInForce.DAY, limit_price=0.5))

    client.advance(48 * 3600)

    assert str(order.status.value) == "expired"
    assert order.filled_qty == 0.0


def test_a_gtc_order_survives_the_session_close() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 1.0})
    order = client.submit_order(_buy(qty=1.0, time_in_force=TimeInForce.GTC, limit_price=0.5))

    client.advance(72 * 3600)

    assert str(order.status.value) == "accepted", "a GTC order keeps working into the next session"
    client.set_mark_price(AAPL, 0.5)
    client.advance(1.0)
    assert order.filled_qty == 1.0


# ── cancels and replacements ────────────────────────────────────────────────


def test_a_cancel_the_broker_settles_removes_the_order() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(_buy(limit_price=95.0))

    client.cancel_order_by_id(order.id)

    assert str(order.status.value) == "canceled"
    assert client.cancels == [order.id]
    assert client.working_orders() == []
    with pytest.raises(APIError):
        client.cancel_order_by_id(order.id)


def test_an_accepted_cancel_that_has_not_settled_rests_in_pending_cancel() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, cancel_settles=False)
    order = client.submit_order(_buy(limit_price=95.0))

    client.cancel_order_by_id(order.id)

    assert str(order.status.value) == "pending_cancel"
    assert order.id in {working.id for working in client.working_orders()}


def test_cancelling_a_terminal_order_is_a_422_not_a_404() -> None:
    """Alpaca answers ``DELETE /v2/orders/{id}`` on a filled order with 422.

    The order exists - it just cannot be cancelled - so a 404 would let an
    adapter's already-gone path swallow a real broker error.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    order = client.submit_order(_buy())
    client.advance(30.0)
    assert str(order.status.value) == "filled"

    with pytest.raises(APIError) as failure:
        client.cancel_order_by_id(order.id)

    assert failure.value.status_code == 422
    assert "not cancelable" in str(failure.value)


def test_api_errors_carry_alpaca_pys_real_shape() -> None:
    """``APIError(json.dumps(body), http_error=stub)``: ``.code``/``.status_code`` work.

    A dict body breaks alpaca-py's ``code``/``message`` properties, which the
    adapter's error classifiers read.
    """
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    with pytest.raises(APIError) as failure:
        client.submit_order(
            MarketOrderRequest(
                symbol=AAPL, qty=5, side=OrderSide.SELL, time_in_force=TimeInForce.GTC
            )
        )

    error = failure.value
    assert error.status_code == 403
    assert error.code == 40310000
    assert "insufficient qty" in error.message


def test_a_replacement_gets_a_new_order_id_and_marks_the_old_one_replaced() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 1.0})
    order = client.submit_order(_buy(qty=5.0, limit_price=500.0))

    replacement = client.replace_order_by_id(
        order.id, order_data=ReplaceOrderRequest(stop_price=205.0)
    )

    assert replacement.id != order.id
    assert replacement.replaces == order.id
    assert replacement.stop_price == 205.0
    assert str(order.status.value) == "replaced"
    assert [working.id for working in client.working_orders()] == [replacement.id]
    assert client.get_order_by_id(order.id) is order, "the replaced order stays readable by id"


def test_a_replacement_with_a_non_finite_qty_is_refused_not_kept() -> None:
    # A provided-but-invalid field is a broker refusal, not "keep the
    # original": otherwise a sizing defect would pass the fake silently.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 1.0})
    order = client.submit_order(_buy(qty=5.0, limit_price=500.0))

    # ReplaceOrderRequest's pydantic model rejects NaN at construction, so
    # deliver the poison value the way a non-model caller could.
    with pytest.raises(APIError) as failure:
        client.replace_order_by_id(
            order.id, order_data=SimpleNamespace(qty=float("nan"))
        )

    assert failure.value.status_code == 403
    assert [working.id for working in client.working_orders()] == [order.id]


def test_the_transport_covers_parent_package_import_paths() -> None:
    # ``from alpaca.trading import TradingClient`` resolves on the parent
    # package, not the stubbed leaf module — the transport pins those
    # attributes too so an import-path change cannot reach the real client.
    with fake_alpaca_transport() as (client, stream, historical):
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading import TradingClient, TradingStream

        assert TradingClient(api_key="k", secret_key="s") is client
        assert TradingStream() is stream
        assert StockHistoricalDataClient(api_key="k", secret_key="s") is historical


# ── the transport seam ───────────────────────────────────────────────────────


def test_connect_builds_the_fake_at_the_rest_seam() -> None:
    """The adapter's own ``connect`` wires the fake REST client, no private field."""
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    with fake_alpaca_transport(FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})) as (
        client,
        stream,
        historical,
    ):
        adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True, account_id="acc")
        asyncio.run(adapter.connect())

        assert adapter._trading_client is client
        assert isinstance(stream, FakeTradingStream)
        assert historical is not None
        assert asyncio.run(adapter.get_positions()) == []

        asyncio.run(adapter.disconnect())


def test_wire_alpaca_adapter_attaches_one_shared_client() -> None:
    """The documented escape hatch for a test that does not drive ``connect``."""
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True, account_id="acc")
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})

    wired = wire_alpaca_adapter(adapter, client)

    assert wired is client
    assert adapter._trading_client is client
    assert adapter._connected is True


def test_a_recorded_trade_update_reaches_a_subscribed_stream() -> None:
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0})
    client.submit_order(_buy())
    client.advance(30.0)

    seen: list[object] = []
    stream = FakeTradingStream()
    stream.subscribe_trade_updates(seen.append)
    stream.deliver(client)

    assert len(seen) == 1
    assert seen[0].event == "fill"


# ── the real adapter, end to end ──────────────────────────────────────────────


def _patched_signal_store(monkeypatch) -> None:
    """Keep ``submit_order`` off the database; the broker fake is the subject."""
    import live_runner.alpaca_adapter as alpaca_module

    monkeypatch.setattr(
        alpaca_module,
        "save_live_signal",
        lambda signal: (str(signal.id or "sig-1"), True),
    )
    monkeypatch.setattr(
        alpaca_module, "set_live_signal_broker_order_id", lambda *a, **k: True
    )


def _entry_live_signal() -> object:
    from datetime import datetime, timezone

    from shared.models import LiveSignal

    return LiveSignal(
        deployment_id="11111111-1111-1111-1111-111111111111",
        symbol=AAPL,
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        # Unbounded TP: an OTO entry whose only leg is the stop - the #245
        # case where the flatten must find a ``held`` leg no ``status=open``
        # listing shows.
        metadata={
            "stop_loss": 95.0,
            "take_profit_policy": "unbounded_exit_on_opposite_signal",
        },
    )


def test_the_real_adapter_submits_a_bracket_and_flattens_through_the_fake(
    monkeypatch, isolated_db_sandbox
) -> None:
    """``AlpacaLiveAdapter.submit_order`` + ``close_all_positions`` on the fake.

    The full path - request build, submit, bracket-leg registration, the
    held-leg listing rules and the flatten's cancel-then-close - runs against
    broker semantics, not a hand-rolled double. The entry is an OTO bracket:
    its stop leg stays ``held`` after the fill (#245), invisible to
    ``status=open`` and reachable only through ``status=all``.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    # ``fill_seconds=0``: the close fill lands inside ``close_position``'s own
    # advance, ahead of the flatten's re-read - the timing the in-flight
    # attribution window exists for.
    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, fill_seconds=0.0)
    adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True, account_id="acc")
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    async def run() -> None:
        broker_order_id = await adapter.submit_order(_entry_live_signal(), qty=10.0)
        assert broker_order_id
        client.advance(30.0)
        positions = await adapter.get_positions()
        assert positions
        assert positions[0]["qty"] == 10.0

        outcome = await adapter.close_all_positions()
        assert outcome.failed == ()
        client.advance(30.0)
        assert await adapter.get_positions() == []

    asyncio.run(run())

    # The flatten cancelled the bracket legs before closing: nothing rests.
    assert client.working_orders() == []
    assert client.position(AAPL) == 0.0


def test_flatten_symbols_scopes_the_sweep_to_the_named_symbol(
    monkeypatch, isolated_db_sandbox
) -> None:
    """``flatten_symbols`` flattens only the named symbols (#422).

    The netted shared-account STOPPED sweep names this deployment's
    exclusive symbols: AAPL's position closes and its resting order is
    cancelled, while MSFT's position and working order are never touched.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0, "MSFT": 100.0}, fill_seconds=0.0
    )
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    async def run() -> None:
        client.submit_order(_buy())  # AAPL market -> fills
        client.submit_order(_buy("MSFT"))  # MSFT market -> fills
        client.submit_order(_buy(limit_price=95.0))  # AAPL resting buy
        client.submit_order(_buy("MSFT", limit_price=95.0))  # MSFT resting
        client.advance(30.0)
        assert client.position(AAPL) == 10.0
        assert client.position("MSFT") == 10.0

        outcome = await adapter.flatten_symbols([AAPL])
        assert outcome.failed == ()
        client.advance(30.0)

        assert client.position(AAPL) == 0.0
        assert client.position("MSFT") == 10.0
        assert client.working_orders(AAPL) == []
        assert len(client.working_orders("MSFT")) == 1

    asyncio.run(run())


def test_flatten_symbols_cancels_a_flat_symbols_orders_without_closing(
    monkeypatch,
) -> None:
    """``flatten_symbols`` disarms a flat symbol and leaves its close to the broker.

    The netted shared-account STOPPED sweep names the symbols a stopped
    deployment may flatten, including one whose position is already gone:
    a resting order there can still trigger, so the cancel is not optional -
    while ``close_position`` on a symbol the read already reported flat could
    only report a failure that can never resolve.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    client = FakeAlpacaTradingClient(
        mark_prices={AAPL: 100.0, "MSFT": 100.0}, fill_seconds=0.0
    )
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    async def run() -> None:
        client.submit_order(_buy("MSFT"))  # MSFT market -> fills
        client.submit_order(_buy(limit_price=95.0))  # AAPL resting buy
        client.advance(30.0)
        assert client.position("MSFT") == 10.0
        assert client.position(AAPL) == 0.0
        assert len(client.working_orders(AAPL)) == 1

        outcome = await adapter.flatten_symbols([AAPL, "MSFT"])
        assert outcome.failed == ()
        client.advance(30.0)

        assert client.close_calls == ["MSFT"], (
            "the flat symbol's orders are cancelled, but nothing is closed "
            "on it"
        )
        assert client.position("MSFT") == 0.0
        assert client.working_orders(AAPL) == []
        assert client.working_orders("MSFT") == []

    asyncio.run(run())


def test_flatten_symbols_matches_a_crypto_position_the_broker_spells_differently(
    monkeypatch,
) -> None:
    """``flatten_symbols`` reads positions on the pair key, not the raw name.

    The netted shared-account sweep names a stopped deployment's exclusive
    symbols, and a stored signal spells a crypto pair ``BTC/USD`` while the
    broker reports ``BTCUSD``. Matching the raw names would miss the position:
    its close is skipped, the closing re-read does not report it either, and
    the sweep returns an empty-bucket complete outcome - a stamp over live
    exposure whose stop the same sweep just cancelled.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )

    async def _positions():
        return [{"symbol": "BTCUSD", "qty": 0.5}]

    monkeypatch.setattr(adapter, "get_positions", _positions)

    quantities = asyncio.run(adapter._position_qty_on_symbols(["BTC/USD"]))
    assert quantities == {"BTCUSD": 0.5}, (
        "a position the broker spells differently must still be closed"
    )

    async def _still_working(client, symbol):
        return []

    async def _positions_now():
        return [{"symbol": "BTCUSD", "qty": 0.5}]

    monkeypatch.setattr(adapter, "get_positions", _positions_now)
    monkeypatch.setattr(adapter, "_working_book_on_symbol", _still_working)
    still_holding = asyncio.run(
        adapter._still_holding_symbols(object(), ["BTC/USD"], [])
    )
    assert still_holding == ["BTC/USD"], (
        "the closing re-read must report it too, not silently skip the close"
    )


def _crypto_book_client() -> FakeAlpacaTradingClient:
    """A BTCUSD position with its orders spelled the way Alpaca spells them.

    The broker reports the *position* ``BTCUSD`` but its *orders*
    ``BTC/USD`` - the two spellings ``crypto_pair_key`` exists to reconcile.
    The sell stop protects the position; the buy limit is a second resting
    order the sweep must also cancel.
    """
    submitted = datetime(2026, 1, 1, 14, 0, tzinfo=timezone.utc)
    return FakeAlpacaTradingClient(
        positions=[
            FakeAlpacaPositionRow(
                symbol="BTCUSD", qty=0.5, avg_entry_price=100000.0
            )
        ],
        orders=[
            FakeAlpacaOrder(
                id=str(uuid4()),
                client_order_id="",
                symbol="BTC/USD",
                side=OrderSide.SELL,
                qty=0.5,
                order_type=OrderType.STOP,
                stop_price=90000.0,
                status=OrderStatus.ACCEPTED,
                submitted_at=submitted,
            ),
            FakeAlpacaOrder(
                id=str(uuid4()),
                client_order_id="",
                symbol="BTC/USD",
                side=OrderSide.BUY,
                qty=0.5,
                order_type=OrderType.LIMIT,
                limit_price=150000.0,
                status=OrderStatus.ACCEPTED,
                submitted_at=submitted,
            ),
        ],
        mark_prices={"BTC/USD": 100000.0, "BTCUSD": 100000.0},
        fill_seconds=0.0,
    )


def test_flatten_symbols_cancels_crypto_orders_spelled_with_a_slash(
    monkeypatch, isolated_db_sandbox
) -> None:
    """``flatten_symbols`` matches crypto orders on the pair key, not the raw name.

    The netted shared-account STOPPED sweep names symbols in pair-key form.
    Alpaca spells crypto *orders* ``BTC/USD`` while the position is
    ``BTCUSD``, so a comparison on the raw spelling reads an empty book: the
    protective stop is never cancelled - the close is then refused for the
    quantity it still reserves - and a resting order on the symbol survives a
    sweep that reports complete, leaving a stamp over a working order.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    client = _crypto_book_client()
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    async def run() -> None:
        outcome = await adapter.flatten_symbols(["BTC/USD"])
        assert outcome.failed == ()
        client.advance(30.0)

    asyncio.run(run())

    assert client.close_calls == ["BTCUSD"]
    assert client.position("BTCUSD") == 0.0
    assert client.working_orders() == [], (
        "both BTC/USD orders must be cancelled: the protective stop and the "
        "resting order the sweep names"
    )


def test_the_orphan_sweep_leaves_a_crypto_orders_live_position_alone(
    monkeypatch, isolated_db_sandbox
) -> None:
    """``cancel_orphaned_protections`` compares order and position on the pair key.

    The sweep cancels orders whose symbol has no open position. Alpaca spells
    the crypto order ``BTC/USD`` and the position ``BTCUSD``: comparing the
    raw names reads the order as orphaned and cancels the stop protecting a
    live position - the one thing the sweep promises never to do.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    client = _crypto_book_client()
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    outcome = asyncio.run(adapter.cancel_orphaned_protections())

    assert outcome.failed == ()
    assert client.cancels == []
    assert len(client.working_orders()) == 2
    assert client.position("BTCUSD") == 0.5


def test_flatten_symbols_finds_a_crypto_held_leg_spelled_with_a_slash(
    monkeypatch, isolated_db_sandbox
) -> None:
    """The held-leg lookup asks for every spelling of the symbol.

    ``_working_book_on_symbol`` scopes ``_list_resting_legs`` through
    ``_order_lookup_symbols``: the flatten's wanted symbol is the pair key
    ``BTCUSD`` while the broker spells the bracket parent ``BTC/USD``. A
    lookup that asked ``status=all`` for only the caller's spelling filters
    that parent out, so its ``held`` stop leg - invisible to every
    ``status=open`` listing (#245) - is never found: the sweep reports
    complete over a stop that can still trigger.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    submitted = datetime(2026, 1, 1, 14, 0, tzinfo=timezone.utc)
    stop_leg = FakeAlpacaOrder(
        id=str(uuid4()),
        client_order_id="",
        symbol="BTC/USD",
        side=OrderSide.SELL,
        qty=0.5,
        order_type=OrderType.STOP,
        stop_price=90000.0,
        status=OrderStatus.HELD,
        submitted_at=submitted,
    )
    parent = FakeAlpacaOrder(
        id=str(uuid4()),
        client_order_id="",
        symbol="BTC/USD",
        side=OrderSide.BUY,
        qty=0.5,
        order_type=OrderType.MARKET,
        order_class=OrderClass.BRACKET,
        status=OrderStatus.FILLED,
        filled_qty=0.5,
        filled_avg_price=100000.0,
        filled_at=submitted,
        submitted_at=submitted,
        legs=[stop_leg],
    )
    stop_leg.parent_order_id = parent.id
    client = FakeAlpacaTradingClient(
        positions=[
            FakeAlpacaPositionRow(
                symbol="BTCUSD", qty=0.5, avg_entry_price=100000.0
            )
        ],
        orders=[parent],
        mark_prices={"BTC/USD": 100000.0, "BTCUSD": 100000.0},
        fill_seconds=0.0,
    )
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    async def run() -> None:
        outcome = await adapter.flatten_symbols(["BTC/USD"])
        assert outcome.failed == ()
        client.advance(30.0)

    asyncio.run(run())

    assert client.close_calls == ["BTCUSD"]
    assert client.position("BTCUSD") == 0.0
    assert client.working_orders() == [], (
        "the bracket's held stop leg must be found through the leg lookup "
        "and cancelled - no status=open listing ever shows it"
    )


class _LaggingCloseClient(FakeAlpacaTradingClient):
    """``close_position`` is accepted but the position stays listed (#591).

    Paper keeps a just-closed position on the listing for ~3 s after the
    market close is accepted: the first position reads still show it, then
    it is gone for good. ``listed_reads`` is how many post-close position
    reads still show it; ``None`` never clears.
    """

    def __init__(self, *args, listed_reads: int | None = 2, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._listed_reads = listed_reads
        self._reads_since_close = 0
        self._close_accepted = False

    def close_position(self, symbol: str, close_options: Any = None):
        self.close_calls.append(symbol)
        self._close_accepted = True
        self._reads_since_close = 0
        return SimpleNamespace(id=str(uuid4()), symbol=symbol)

    def get_all_positions(self):
        if not self._close_accepted:
            return super().get_all_positions()
        self._reads_since_close += 1
        if (
            self._listed_reads is None
            or self._reads_since_close <= self._listed_reads
        ):
            return [
                row for row in self.positions.values() if _float(row.qty) != 0.0
            ]
        # The fill has landed: the position is gone for good.
        self.positions = {}
        return []


def test_flatten_symbols_waits_out_the_close_fill_before_reporting_still_open(
    monkeypatch,
) -> None:
    """The position re-read waits out the close fill before reporting.

    Paper keeps a just-closed position listed for ~3 s (#591): one immediate
    read reports ``still-open`` on every netted STOPPED pass, so the stamp
    waits a whole extra tick. A position that clears inside the bounded
    window must complete.
    """
    import live_runner.alpaca_adapter as alpaca_module
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _LaggingCloseClient(
        positions=[
            FakeAlpacaPositionRow(symbol=AAPL, qty=10.0, avg_entry_price=100.0)
        ],
        mark_prices={AAPL: 100.0},
        listed_reads=2,
    )
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    outcome = asyncio.run(adapter.flatten_symbols([AAPL]))

    assert outcome.failed == ()
    assert outcome.complete is True
    assert client.close_calls == [AAPL]


def test_flatten_symbols_still_reports_a_position_that_never_clears(
    monkeypatch,
) -> None:
    """The window is bounded: a position still open after it is still reported.

    Fail-closed is unchanged - a close the broker accepted whose fill never
    lands keeps the deployment unenforced, with the symbol named.
    """
    import live_runner.alpaca_adapter as alpaca_module
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)
    client = _LaggingCloseClient(
        positions=[
            FakeAlpacaPositionRow(symbol=AAPL, qty=10.0, avg_entry_price=100.0)
        ],
        mark_prices={AAPL: 100.0},
        listed_reads=None,
    )
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    outcome = asyncio.run(adapter.flatten_symbols([AAPL]))

    assert outcome.complete is False
    assert outcome.failed == ("AAPL",)
    assert client.close_calls == [AAPL]


def test_flatten_symbols_fails_closed_when_the_cancel_verification_read_fails(
    monkeypatch,
) -> None:
    """An unreadable cancel-verification re-read abandons the flatten.

    The broker's acceptance of a cancel is not proof it applied: Alpaca paper
    keeps an accepted cancel listed for ~0.5-1.0 s (#569), so the disarm
    re-reads the symbol's working book inside a bounded window before it lets
    the close run. A broker outage during that re-read is not evidence the book
    is clear, and reading it as clear is the one way a position closes with its
    protections still resting - so the symbol is reported ``verify:`` and the
    sweep fails closed.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    client = FakeAlpacaTradingClient(mark_prices={AAPL: 100.0}, fill_seconds=0.0)
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)
    real_book = adapter._working_book_on_symbol
    reads = 0

    async def _book_then_outage(_client, _symbol):
        nonlocal reads
        reads += 1
        if reads == 1:
            return await real_book(_client, _symbol)
        raise RuntimeError("order book unreadable")

    monkeypatch.setattr(adapter, "_working_book_on_symbol", _book_then_outage)

    outcome = asyncio.run(adapter.flatten_symbols([AAPL]))

    assert outcome.complete is False
    assert outcome.failed == ("AAPL:verify:order book unreadable",)
    assert client.close_calls == [], "an unverified disarm must not close"


def test_flatten_symbols_never_closes_a_position_the_read_already_saw_flat(
    monkeypatch,
) -> None:
    """A flat position row is not a position for the close decision.

    ``_position_qty_on_symbols`` feeds the per-symbol flatten the position
    quantity it read, and ``skip_close`` for every symbol absent from that map.
    A broker can list a position whose quantity is zero - a residue a close
    left, dust - and counting it would hand the flatten a ``position_qty`` of
    ``0.0`` with ``skip_close`` off, so a ``close_position`` call that can only
    fail runs on a symbol with nothing to close. The sweep then reports a
    failure that can never resolve, and a stopped deployment never stamps.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    class _FlatRowClient(FakeAlpacaTradingClient):
        """A broker that still lists a zero-quantity position."""

        def get_all_positions(self):
            return list(self.positions.values())

    client = _FlatRowClient(mark_prices={AAPL: 100.0}, fill_seconds=0.0)
    client.positions[AAPL] = FakeAlpacaPositionRow(
        symbol=AAPL, qty=0.0, avg_entry_price=100.0
    )
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    outcome = asyncio.run(adapter.flatten_symbols([AAPL]))

    assert outcome.failed == ()
    assert outcome.complete is True
    assert client.close_calls == [], "a flat position is not closed"


def test_flatten_symbols_with_no_wanted_symbol_reads_no_book(monkeypatch) -> None:
    """An all-blank symbol list sweeps nothing and reads nothing.

    ``crypto_pair_key`` drops every blank name, so ``flatten_symbols(["", "
    "])`` names no symbol at all. The sweep must return an empty outcome
    without a broker round-trip: a wanted set that is already empty has
    nothing to dis-arm, nothing to close and nothing to verify, and a book it
    cannot fail to re-read is not a book worth re-reading.
    """
    from live_runner.alpaca_adapter import AlpacaLiveAdapter

    reads = 0

    class _CountingClient(FakeAlpacaTradingClient):
        def get_all_positions(self):
            nonlocal reads
            reads += 1
            return super().get_all_positions()

    client = _CountingClient(mark_prices={AAPL: 100.0}, fill_seconds=0.0)
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="acc"
    )
    wire_alpaca_adapter(adapter, client)
    _patched_signal_store(monkeypatch)

    outcome = asyncio.run(adapter.flatten_symbols(["", "  "]))

    assert outcome.failed == ()
    assert outcome.completed == 0
    assert reads == 0, "an empty wanted set must not read the book"
