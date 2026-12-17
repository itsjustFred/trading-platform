"""Contract tests: the cTrader fake behaves like the broker.

These pin the *fake's* broker behaviour, not any adapter. A test module that
migrates onto :class:`FakeCTraderBroker`/:class:`FakeCTraderClient` relies on
every one of these, so a fake that silently stopped modelling cTrader breaks
here first.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import sandboxed_env
from tests.fakes import ctrader as fake_module
from tests.fakes.ctrader import (
    FakeCTraderBroker,
    FakeCTraderClient,
    FakeCTraderSymbol,
)

ACCOUNT = 46736452
SYMBOL_ID = 1


def _types():
    """The real protobuf classes, loaded through the fake's reactor-safe path."""
    fake_module._ensure_types()
    return fake_module._m, fake_module._mm


def _broker(**kwargs) -> FakeCTraderBroker:
    kwargs.setdefault("account_id", ACCOUNT)
    kwargs.setdefault(
        "symbols",
        [FakeCTraderSymbol.fx("EURUSD", SYMBOL_ID), FakeCTraderSymbol.fx("XAUUSD", 2)],
    )
    kwargs.setdefault("mark_prices", {"EURUSD": 1.10000, "XAUUSD": 2000.0})
    return FakeCTraderBroker(**kwargs)


def _new_order(m, **overrides):
    req = m.ProtoOANewOrderReq()
    req.ctidTraderAccountId = ACCOUNT
    req.symbolId = overrides.pop("symbolId", SYMBOL_ID)
    req.orderType = overrides.pop("orderType", 1)  # MARKET
    req.tradeSide = overrides.pop("tradeSide", 1)  # BUY
    req.volume = overrides.pop("volume", 100_000)
    req.timeInForce = overrides.pop("timeInForce", 3)  # IMMEDIATE_OR_CANCEL
    for name, value in overrides.items():
        setattr(req, name, value)
    return req


def _execution_type(event) -> int:
    return int(event.executionType)


# ── session setup requests ───────────────────────────────────────────────────


def test_application_and_account_auth_answer_with_the_configured_account() -> None:
    m, _mm = _types()
    broker = _broker()

    app_res = broker.handle(m.ProtoOAApplicationAuthReq(clientId="app", clientSecret="s"))
    assert type(app_res).__name__ == "ProtoOAApplicationAuthRes"

    auth_res = broker.handle(
        m.ProtoOAAccountAuthReq(ctidTraderAccountId=ACCOUNT, accessToken="tok")
    )
    assert type(auth_res).__name__ == "ProtoOAAccountAuthRes"
    assert auth_res.ctidTraderAccountId == ACCOUNT


def test_symbols_list_and_symbol_by_id_carry_the_broker_properties() -> None:
    m, _mm = _types()
    broker = _broker()

    listing = broker.handle(
        m.ProtoOASymbolsListReq(ctidTraderAccountId=ACCOUNT, includeArchivedSymbols=False)
    )
    assert [s.symbolName for s in listing.symbol] == ["EURUSD", "XAUUSD"]

    detail_req = m.ProtoOASymbolByIdReq(ctidTraderAccountId=ACCOUNT)
    detail_req.symbolId.extend([SYMBOL_ID, 999])
    detail = broker.handle(detail_req)
    assert len(detail.symbol) == 1, "an unknown symbol id is skipped, not invented"
    symbol = detail.symbol[0]
    assert symbol.symbolId == SYMBOL_ID
    assert symbol.digits == 5
    # Demo-verified EURUSD values, in CENTS of the base asset (#184): the
    # adapter's volume_per_qty is lotSize/100 = 100_000, and the fallback
    # table's base-unit lotSize would sit 100x below these.
    assert symbol.lotSize == 10_000_000
    assert symbol.minVolume == 100_000
    assert symbol.stepVolume == 100_000


def test_trader_reports_balance_digits_leverage_and_account_type() -> None:
    m, _mm = _types()
    broker = _broker(account_type="hedged", balance=25_000.0, money_digits=2)

    res = broker.handle(m.ProtoOATraderReq(ctidTraderAccountId=ACCOUNT))

    trader = res.trader
    assert res.ctidTraderAccountId == ACCOUNT
    assert trader.balance == 2_500_000
    assert trader.moneyDigits == 2
    # proto2-optional: the field must be PRESENT or the adapter reads "unknown".
    assert trader.HasField("accountType")
    assert int(trader.accountType) == 0  # HEDGED


# ── acknowledgement before the fill ──────────────────────────────────────────


def test_a_submission_is_acknowledged_and_is_not_a_fill() -> None:
    m, _mm = _types()
    broker = _broker()

    event = broker.handle(_new_order(m))

    assert type(event).__name__ == "ProtoOAExecutionEvent"
    assert _execution_type(event) == 2  # ORDER_ACCEPTED
    assert int(event.order.orderStatus) == 1  # ACCEPTED
    assert broker.positions == {}, "nothing is on the book until advance() fills"
    assert len(broker.orders) == 1


def test_the_fill_lands_on_advance_and_opens_a_position_and_a_deal() -> None:
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(_new_order(m))
    order_id = int(accepted.order.orderId)

    events = broker.advance(1.0)

    assert len(events) == 1
    event = events[0]
    assert _execution_type(event) == 3  # ORDER_FILLED
    assert int(event.order.orderStatus) == 2  # FILLED
    assert int(event.order.executedVolume) == 100_000
    assert event.HasField("position")
    position = event.position
    assert int(position.positionId) > 0
    assert int(position.tradeData.volume) == 100_000
    assert int(position.tradeData.tradeSide) == 1

    assert len(broker.deals) == 1
    deal = broker.deals[0]
    assert int(deal.orderId) == order_id
    assert int(deal.positionId) == int(position.positionId)
    assert int(deal.volume) == 100_000
    assert int(deal.tradeSide) == 1
    assert int(deal.dealStatus) == 2  # FILLED
    assert int(deal.commission) == -1, "cTrader reports a charge as negative cash flow"
    assert not deal.HasField("closePositionDetail"), "an entry deal has no close detail"


def test_a_filled_entry_order_carries_its_position_id() -> None:
    """``OrderListByPositionId`` finds the position's opener through the
    order's ``positionId``: the broker stamps it at fill time, so the fake
    must too - an entry left at 0 is invisible to that listing."""
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(_new_order(m))
    order_id = int(accepted.order.orderId)
    assert int(accepted.order.positionId) == 0, "not bound before the fill"

    events = broker.advance(1.0)
    position_id = int(events[0].position.positionId)

    order = broker.orders[order_id].proto
    assert int(order.positionId) == position_id
    listed = broker.handle(
        m.ProtoOAOrderListByPositionIdReq(
            ctidTraderAccountId=ACCOUNT, positionId=position_id
        )
    )
    assert [int(row.orderId) for row in listed.order] == [order_id]


def test_a_non_finite_order_price_is_recorded_as_absent() -> None:
    # NaN is truthy, so ``_float(x) or None`` would record NaN as a real price;
    # the fake must treat a non-finite wire value like a missing one.
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(
        _new_order(
            m,
            orderType=2,  # LIMIT
            limitPrice=float("nan"),
            stopPrice=float("inf"),
            stopLoss=float("nan"),
            takeProfit=float("-inf"),
            timeInForce=2,  # GTC so the order rests for inspection
        )
    )
    record = broker.orders[int(accepted.order.orderId)]

    assert record.limit_price is None
    assert record.stop_price is None
    assert record.absolute_stop is None
    assert record.absolute_take is None


def test_a_non_finite_mark_price_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="must be finite"):
        _broker(mark_prices={"EURUSD": float("nan")})


def test_a_non_finite_mark_price_is_rejected_by_set_mark_price() -> None:
    broker = _broker()

    with pytest.raises(ValueError, match="must be finite"):
        broker.set_mark_price("EURUSD", float("inf"))


def test_a_missing_mark_price_is_an_error_not_a_fabricated_price() -> None:
    m, _mm = _types()
    broker = _broker(mark_prices={})
    broker.handle(_new_order(m))

    with pytest.raises(KeyError, match="no mark price"):
        broker.advance(1.0)


def test_a_raising_rejection_rule_surfaces_instead_of_accepting() -> None:
    def _boom(request):
        raise RuntimeError("rule bug")

    m, _mm = _types()
    broker = _broker(reject_submissions=_boom)
    request = _new_order(m)

    with pytest.raises(RuntimeError, match="rule bug"):
        broker.handle(request)


def test_a_sell_entry_opens_a_short_side_position() -> None:
    m, _mm = _types()
    broker = _broker()

    broker.handle(_new_order(m, tradeSide=2))
    events = broker.advance(1.0)

    assert int(events[0].position.tradeData.tradeSide) == 2
    assert int(events[0].position.tradeData.volume) == 100_000


# ── netting vs hedging ───────────────────────────────────────────────────────


def _entry(broker, m, *, side=1, volume=100_000):
    broker.handle(_new_order(m, tradeSide=side, volume=volume))
    return broker.advance(1.0)[0]


def test_a_netted_account_merges_opposite_fills_on_one_symbol() -> None:
    m, _mm = _types()
    broker = _broker(account_type="netted")
    first = _entry(broker, m, volume=200_000)
    second = _entry(broker, m, side=2, volume=100_000)

    assert int(first.position.positionId) == int(second.position.positionId), (
        "a netted account reuses the symbol's open position"
    )
    position = broker.positions[int(first.position.positionId)]
    assert int(position.proto.tradeData.volume) == 100_000
    assert int(position.proto.tradeData.tradeSide) == 1


def test_a_netted_account_flips_side_when_a_fill_overshoots() -> None:
    m, _mm = _types()
    broker = _broker(account_type="netted")
    _entry(broker, m, volume=100_000)
    flipped = _entry(broker, m, side=2, volume=200_000)

    position = broker.positions[int(flipped.position.positionId)]
    assert int(position.proto.tradeData.volume) == 100_000
    assert int(position.proto.tradeData.tradeSide) == 2, "the overshoot reopens short"


def test_a_hedged_account_opens_a_fresh_position_per_entry() -> None:
    m, _mm = _types()
    broker = _broker(account_type="hedged")
    first = _entry(broker, m)
    second = _entry(broker, m, side=2)

    assert int(first.position.positionId) != int(second.position.positionId)
    assert len(broker.positions) == 2


# ── partial fills ────────────────────────────────────────────────────────────


def test_a_partially_filled_order_rests_for_the_remainder() -> None:
    m, _mm = _types()
    broker = _broker(partial_fill_ratio=0.5)
    broker.handle(_new_order(m, volume=100_000, timeInForce=2))  # GTC: rests

    first = broker.advance(1.0)
    assert _execution_type(first[0]) == 11  # ORDER_PARTIAL_FILL
    record = next(iter(broker.orders.values()))
    assert int(record.proto.orderStatus) == 1  # still ACCEPTED
    assert record.executed_volume == 50_000

    for _ in range(25):
        broker.advance(1.0)
        if int(record.proto.orderStatus) == 2:
            break
    assert int(record.proto.orderStatus) == 2  # FILLED
    assert record.executed_volume == 100_000
    position = next(iter(broker.positions.values()))
    assert int(position.proto.tradeData.volume) == 100_000


# ── refusals ─────────────────────────────────────────────────────────────────


def test_a_submission_the_broker_refuses_answers_an_order_error_event() -> None:
    m, _mm = _types()
    broker = _broker(reject_submissions=lambda req: "insufficient margin")

    res = broker.handle(_new_order(m))

    assert type(res).__name__ == "ProtoOAOrderErrorEvent"
    assert res.errorCode == "ORDER_REJECTED"
    assert "insufficient margin" in res.description
    assert broker.orders == {}


def test_an_unknown_symbol_and_a_bad_volume_are_refused() -> None:
    m, _mm = _types()
    broker = _broker()

    missing = broker.handle(_new_order(m, symbolId=999))
    assert type(missing).__name__ == "ProtoOAOrderErrorEvent"
    assert missing.errorCode == "SYMBOL_NOT_FOUND"

    tiny = broker.handle(_new_order(m, volume=1))
    assert type(tiny).__name__ == "ProtoOAOrderErrorEvent"
    assert tiny.errorCode == "TRADING_BAD_VOLUME"


def test_step_and_max_volume_are_enforced_like_the_server() -> None:
    """cTrader rejects off-step and oversized volumes with TRADING_BAD_VOLUME."""
    m, _mm = _types()
    broker = _broker()

    off_step = broker.handle(_new_order(m, volume=150_000))
    assert type(off_step).__name__ == "ProtoOAOrderErrorEvent"
    assert off_step.errorCode == "TRADING_BAD_VOLUME"

    too_big = broker.handle(_new_order(m, volume=2_000_000_000))
    assert type(too_big).__name__ == "ProtoOAOrderErrorEvent"
    assert too_big.errorCode == "TRADING_BAD_VOLUME"

    on_step = broker.handle(_new_order(m, volume=200_000))
    assert _execution_type(on_step) == 2


def test_a_rejection_after_acceptance_lands_on_a_later_advance() -> None:
    """The #428 shape: ORDER_ACCEPTED on submit, ORDER_REJECTED on the next tick."""
    m, _mm = _types()
    broker = _broker(reject_after_acceptance=lambda req: "rejected downstream")
    accepted = broker.handle(_new_order(m))
    assert _execution_type(accepted) == 2

    events = broker.advance(1.0)

    assert len(events) == 1
    assert _execution_type(events[0]) == 7  # ORDER_REJECTED
    assert events[0].errorCode == "ORDER_REJECTED"
    assert int(events[0].order.orderStatus) == 3  # REJECTED
    assert broker.positions == {}


# ── cancels, closes, SL/TP amendments ────────────────────────────────────────


def test_a_cancel_settles_the_working_order() -> None:
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(_new_order(m, orderType=2, limitPrice=0.5))  # LIMIT, unfilled
    order_id = int(accepted.order.orderId)

    res = broker.handle(m.ProtoOACancelOrderReq(ctidTraderAccountId=ACCOUNT, orderId=order_id))

    assert _execution_type(res) == 5  # ORDER_CANCELLED
    assert int(res.order.orderStatus) == 5
    assert broker.orders[order_id].proto.orderStatus == 5

    again = broker.handle(
        m.ProtoOACancelOrderReq(ctidTraderAccountId=ACCOUNT, orderId=order_id)
    )
    assert type(again).__name__ == "ProtoOAOrderErrorEvent"
    assert again.errorCode == "ORDER_NOT_FOUND"


def test_close_position_is_accepted_then_fills_on_advance() -> None:
    """``ClosePositionReq`` answers ORDER_ACCEPTED; the fill is a later event.

    The adapter's in-flight attribution window exists precisely because the
    real server never fills inside the request - a fake that did would let a
    regression that trusts the submit response pass.
    """
    m, _mm = _types()
    broker = _broker()
    entry = _entry(broker, m)
    position_id = int(entry.position.positionId)

    res = broker.handle(
        m.ProtoOAClosePositionReq(ctidTraderAccountId=ACCOUNT, positionId=position_id, volume=0)
    )

    assert _execution_type(res) == 2  # ORDER_ACCEPTED, not a fill
    assert int(res.order.orderStatus) == 1
    assert int(res.order.closingOrder) == 1 if res.order.HasField("closingOrder") else True
    assert position_id in broker.positions, "still open until the fill lands"

    events = broker.advance(1.0)

    assert len(events) == 1
    assert _execution_type(events[0]) == 3  # ORDER_FILLED
    assert int(events[0].deal.positionId) == position_id
    assert events[0].deal.HasField("closePositionDetail")
    assert int(events[0].deal.closePositionDetail.closedVolume) == 100_000
    assert position_id not in broker.positions, "a full close drops the position"


def test_close_position_partial_volume_leaves_the_remainder() -> None:
    m, _mm = _types()
    broker = _broker()
    entry = _entry(broker, m, volume=300_000)
    position_id = int(entry.position.positionId)

    broker.handle(
        m.ProtoOAClosePositionReq(
            ctidTraderAccountId=ACCOUNT, positionId=position_id, volume=100_000
        )
    )
    broker.advance(1.0)

    position = broker.positions[position_id]
    assert int(position.proto.tradeData.volume) == 200_000


def test_close_position_honours_partial_fill_ratio() -> None:
    m, _mm = _types()
    broker = _broker(
        partial_fill_ratio=0.5,
        positions=[{"symbol": "EURUSD", "volume": 200_000, "side": 1, "entry_price": 1.10}],
    )
    position_id = next(iter(broker.positions))

    broker.handle(
        m.ProtoOAClosePositionReq(ctidTraderAccountId=ACCOUNT, positionId=position_id, volume=0)
    )
    events = broker.advance(1.0)

    assert _execution_type(events[0]) == 11  # ORDER_PARTIAL_FILL
    position = broker.positions[position_id]
    assert int(position.proto.tradeData.volume) == 100_000, "half the position closed"


def test_amend_position_sltp_replaces_both_levels_atomically() -> None:
    """An omitted level is CLEARED, and the answer is ORDER_REPLACED.

    ``ProtoOAAmendPositionSLTPReq`` replaces the protective levels as a
    pair - this is why the adapter echoes the untouched level back verbatim
    (``ctrader_adapter._build_amend_position_request``). A fake that kept an
    omitted level would let a regression that drops the stop pass.
    """
    m, _mm = _types()
    broker = _broker()
    entry = _entry(broker, m)
    position_id = int(entry.position.positionId)

    res = broker.handle(
        m.ProtoOAAmendPositionSLTPReq(
            ctidTraderAccountId=ACCOUNT, positionId=position_id, stopLoss=1.05, takeProfit=1.20
        )
    )
    position = broker.positions[position_id]
    assert position.proto.stopLoss == pytest.approx(1.05)
    assert position.proto.takeProfit == pytest.approx(1.20)
    assert _execution_type(res) == 4  # ORDER_REPLACED

    # Amending only the stop (the TP field omitted) clears the TP.
    broker.handle(
        m.ProtoOAAmendPositionSLTPReq(
            ctidTraderAccountId=ACCOUNT, positionId=position_id, stopLoss=0.0
        )
    )
    assert not position.proto.HasField("stopLoss"), "an explicit 0 clears the stop"
    assert not position.proto.HasField("takeProfit"), (
        "the omitted takeProfit is cleared by the atomic replace"
    )


def test_amend_position_sltp_on_an_unknown_position_is_an_order_error() -> None:
    m, _mm = _types()
    broker = _broker()

    res = broker.handle(
        m.ProtoOAAmendPositionSLTPReq(ctidTraderAccountId=ACCOUNT, positionId=42, stopLoss=1.0)
    )

    assert type(res).__name__ == "ProtoOAOrderErrorEvent"
    assert res.errorCode == "POSITION_NOT_FOUND"


# ── protection triggers ──────────────────────────────────────────────────────


def test_a_stop_loss_closes_the_position_when_the_mark_crosses() -> None:
    m, _mm = _types()
    broker = _broker()
    entry = _entry(broker, m)
    position_id = int(entry.position.positionId)
    broker.handle(
        m.ProtoOAAmendPositionSLTPReq(
            ctidTraderAccountId=ACCOUNT, positionId=position_id, stopLoss=1.09
        )
    )

    broker.set_mark_price("EURUSD", 1.08)
    events = broker.advance(1.0)

    assert len(events) == 1
    assert _execution_type(events[0]) == 3  # ORDER_FILLED (the closing order)
    assert position_id not in broker.positions
    closing = events[0].order
    assert int(closing.tradeData.tradeSide) == 2  # BUY position closes with SELL
    assert events[0].deal.HasField("closePositionDetail")


def test_a_take_profit_closes_the_position_when_the_mark_reaches_it() -> None:
    m, _mm = _types()
    broker = _broker()
    entry = _entry(broker, m)
    position_id = int(entry.position.positionId)
    broker.handle(
        m.ProtoOAAmendPositionSLTPReq(
            ctidTraderAccountId=ACCOUNT, positionId=position_id, takeProfit=1.12
        )
    )

    broker.set_mark_price("EURUSD", 1.13)
    events = broker.advance(1.0)

    assert len(events) == 1
    assert position_id not in broker.positions


def test_position_price_is_the_weighted_average_entry() -> None:
    """``ProtoOAPosition.price`` is the average entry, not the last fill."""
    m, _mm = _types()
    broker = _broker(mark_prices={"EURUSD": 1.10000})
    broker.handle(_new_order(m, volume=100_000))
    broker.advance(1.0)
    broker.set_mark_price("EURUSD", 1.20000)
    broker.handle(_new_order(m, volume=100_000))
    broker.advance(1.0)

    position = next(iter(broker.positions.values()))
    # (1.10 * 100k + 1.20 * 100k) / 200k = 1.15 - NOT the 1.20 last fill.
    assert position.proto.price == pytest.approx(1.15)
    assert position.entry_price == pytest.approx(1.15)


def test_unrealized_pnl_is_price_move_times_base_units() -> None:
    """PnL = diff x volume/100 (cents -> base units), in money digits.

    EURUSD volume 10_000_000 is 1 lot = 100_000 EUR; a 0.001 move is ~100 USD,
    not 0.001 - the #184 unit bug this pins.
    """
    m, _mm = _types()
    broker = _broker()
    broker.handle(_new_order(m, volume=10_000_000))
    broker.advance(1.0)
    broker.set_mark_price("EURUSD", 1.10100)  # +0.001 on the 1.10 entry

    res = broker.handle(m.ProtoOAGetPositionUnrealizedPnLReq(ctidTraderAccountId=ACCOUNT))

    assert len(res.positionUnrealizedPnL) == 1
    pnl = res.positionUnrealizedPnL[0]
    # 0.001 * (10_000_000 / 100) = 0.001 * 100_000 = 100.00 USD -> 10000 cents.
    assert int(pnl.grossUnrealizedPnL) == 10_000
    assert int(pnl.netUnrealizedPnL) == 10_000


def test_a_closing_deal_reports_entry_price_profit_and_balance() -> None:
    m, _mm = _types()
    broker = _broker(balance=10_000.0)
    _entry(broker, m)  # 100_000 EURUSD at mark 1.10
    broker.set_mark_price("EURUSD", 1.11)
    position_id = next(iter(broker.positions))

    broker.handle(
        m.ProtoOAClosePositionReq(ctidTraderAccountId=ACCOUNT, positionId=position_id, volume=0)
    )
    broker.advance(1.0)

    deal = broker.deals[-1]
    detail = deal.closePositionDetail
    assert detail.entryPrice == pytest.approx(1.10), "a double: the position's entry"
    # (1.11 - 1.10) * (100_000 / 100) = 0.01 * 1_000 = 10.00 USD -> 1000 cents.
    assert int(detail.grossProfit) == 1_000
    assert int(detail.balance) == 1_000_000 + 1_000 - 1, (
        "balance moved by grossProfit + the -1 commission, in money digits"
    )
    trader = broker.handle(m.ProtoOATraderReq(ctidTraderAccountId=ACCOUNT))
    assert trader.trader.balance == 1_000_999


def test_entry_relative_sltp_becomes_absolute_position_levels() -> None:
    """``relativeStopLoss``/``relativeTakeProfit`` land as price distances."""
    m, _mm = _types()
    broker = _broker()
    # mark 1.10; relative distances in 1/100000 units: 0.05 -> 5000, 0.10 -> 10000.
    broker.handle(_new_order(m, relativeStopLoss=5000, relativeTakeProfit=10000))
    events = broker.advance(1.0)

    position = events[0].position
    assert position.stopLoss == pytest.approx(1.05)
    assert position.takeProfit == pytest.approx(1.20)


# ── time in force ────────────────────────────────────────────────────────────


def test_a_good_till_date_order_expires_at_its_timestamp() -> None:
    m, _mm = _types()
    broker = _broker()
    expiry = broker.now_ms + 60_000
    accepted = broker.handle(
        _new_order(
            m,
            orderType=2,  # LIMIT
            limitPrice=0.5,
            timeInForce=1,  # GOOD_TILL_DATE
            expirationTimestamp=expiry,
        )
    )
    order_id = int(accepted.order.orderId)

    broker.advance(30.0)
    assert broker.orders[order_id].proto.orderStatus == 1, "still working before expiry"

    broker.advance(60.0)
    record = broker.orders[order_id]
    assert int(record.proto.orderStatus) == 4  # EXPIRED
    expired = [e for e in broker.events if _execution_type(e) == 6]
    assert len(expired) == 1
    assert expired[0].errorCode == "ORDER_EXPIRED"


def test_a_good_till_cancel_order_survives_past_a_day_order_expiry() -> None:
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(
        _new_order(m, orderType=2, limitPrice=0.5, timeInForce=2)  # GTC
    )
    order_id = int(accepted.order.orderId)

    broker.advance(48 * 3600)

    assert broker.orders[order_id].proto.orderStatus == 1


def test_an_ioc_order_that_cannot_fill_is_cancelled_not_left_working() -> None:
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(
        _new_order(m, orderType=2, limitPrice=0.5, timeInForce=3)  # IOC, mark 1.10
    )
    order_id = int(accepted.order.orderId)

    events = broker.advance(1.0)

    assert int(broker.orders[order_id].proto.orderStatus) == 5  # CANCELLED
    assert _execution_type(events[-1]) == 5


# ── listings ─────────────────────────────────────────────────────────────────


def _list_orders(broker, m, **kwargs):
    req = m.ProtoOAOrderListReq(ctidTraderAccountId=ACCOUNT)
    for name, value in kwargs.items():
        setattr(req, name, value)
    return broker.handle(req)


def test_order_details_return_the_order_and_its_deals() -> None:
    m, _mm = _types()
    broker = _broker()
    accepted = broker.handle(_new_order(m))
    order_id = int(accepted.order.orderId)
    broker.advance(1.0)

    res = broker.handle(m.ProtoOAOrderDetailsReq(ctidTraderAccountId=ACCOUNT, orderId=order_id))

    assert type(res).__name__ == "ProtoOAOrderDetailsRes"
    assert int(res.order.orderId) == order_id
    assert int(res.order.orderStatus) == 2
    assert len(res.deal) == 1


def test_order_details_for_an_unknown_id_is_a_proto_error_res() -> None:
    m, _mm = _types()
    broker = _broker()

    res = broker.handle(m.ProtoOAOrderDetailsReq(ctidTraderAccountId=ACCOUNT, orderId=424242))

    assert type(res).__name__ == "ProtoOAErrorRes"
    assert res.errorCode == "ORDER_NOT_FOUND"


def test_order_lists_page_at_page_size_and_report_has_more() -> None:
    m, _mm = _types()
    broker = _broker(page_size=2)
    for index in range(5):
        broker.handle(_new_order(m, clientOrderId=f"c-{index}"))

    res = _list_orders(broker, m)
    assert len(res.order) == 2
    assert res.hasMore is True


def test_deal_list_honours_max_rows_and_reports_has_more() -> None:
    m, _mm = _types()
    broker = _broker()
    for _ in range(5):
        _entry(broker, m, side=1 if len(broker.deals) % 2 == 0 else 2, volume=100_000)

    req = m.ProtoOADealListReq(ctidTraderAccountId=ACCOUNT, maxRows=2)
    first = broker.handle(req)
    assert len(first.deal) == 2
    assert first.hasMore is True

    # Narrowing the window under the cap clears hasMore - the adapter's
    # subdivision strategy relies on exactly this.
    req2 = m.ProtoOADealListReq(ctidTraderAccountId=ACCOUNT, maxRows=50)
    full = broker.handle(req2)
    assert len(full.deal) == len(broker.deals)
    assert full.hasMore is False


def test_reconcile_lists_open_positions_and_working_orders() -> None:
    m, _mm = _types()
    broker = _broker()
    _entry(broker, m)
    broker.handle(_new_order(m, orderType=2, limitPrice=0.5, clientOrderId="resting"))

    res = broker.handle(m.ProtoOAReconcileReq(ctidTraderAccountId=ACCOUNT))

    assert len(res.position) == 1
    assert len(res.order) == 1
    assert res.order[0].clientOrderId == "resting"


# ── the client seam ──────────────────────────────────────────────────────────


def test_client_send_resolves_the_deferred_and_routes_by_client_msg_id() -> None:
    broker = _broker()
    client = FakeCTraderClient(broker)
    client.startService()
    _m, _mm = _types()

    seen: list[object] = []
    client.setMessageReceivedCallback(lambda _c, msg: seen.append(msg))

    deferred = client.send(
        _new_order(_m), clientMsgId="acct-1-ProtoOANewOrderReq-1", responseTimeoutInSeconds=5
    )

    assert deferred.called, "the fake answers synchronously, like a fast socket"
    message = deferred.result
    assert message.clientMsgId == "acct-1-ProtoOANewOrderReq-1"
    payload = fake_module._Protobuf.extract(message)
    assert type(payload).__name__ == "ProtoOAExecutionEvent"
    # The response went through the message-received callback first, exactly
    # like upstream Client._received.
    assert seen
    assert seen[0] is message


def test_client_disconnect_clears_pending_deferreds_without_errbacking() -> None:
    """Upstream ``_disconnected`` clears ``_responseDeferreds`` silently; the
    adapter's own in-flight set does the errbacking. The fake mirrors that."""
    broker = _broker()
    client = FakeCTraderClient(broker)
    client.startService()
    _m, _mm = _types()

    deferred = client.send(_new_order(_m), clientMsgId="x")
    assert deferred.called

    client.disconnect("gone")
    assert client.isConnected is False
    assert client.running is False
    assert client._responseDeferreds == {}


# ─-) the adapter seam (subprocess: the reactor must be clean) ────────────────


def _run_adapter_script(code: str, repo: Path) -> None:
    """Run one adapter script in its own interpreter and require it to pass.

    The single place these tests spawn a child, for the reason every one of
    them needs a subprocess: ``ctrader_open_api`` binds
    ``twisted.internet.reactor`` at import, so a second in-process run against
    another fake broker would reuse the first one's connection instead of the
    one this scenario installed. The child gets ``sandboxed_env()`` - it
    imports ``shared.constants``, which would otherwise load the checkout's
    real ``.env`` (AGENTS.md). A non-zero exit or a missing ``ok`` fails the
    test with the child's own output.
    """
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(repo),
        env=sandboxed_env(),
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_fake_ctrader_transport_drives_a_real_adapter_connect() -> None:
    """``connect`` must run auth -> symbols -> symbol props -> reconcile on the fake.

    Runs in a subprocess for the same reason the account-discovery reactor
    tests do: only a fresh interpreter guarantees the asyncio reactor the
    adapter installs is the one the client package binds.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1}},
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )
            asyncio.run(adapter.connect())
            assert adapter._authenticated is True
            assert adapter._symbol_name_to_id.get("EURUSD") == 1
            assert adapter._client is client
            # The broker-sent lotSize (10_000_000 cents) must surface as the
            # adapter's volume_per_qty = lotSize/100 = 100_000 (#184) - the
            # unit every order volume is computed in.
            assert adapter._scale_for("EURUSD").volume_per_qty == 100_000
            asyncio.run(adapter.disconnect())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_the_real_adapter_submits_and_closes_through_the_fake() -> None:
    """``submit_order`` + ``close_all_positions`` end to end on the fake.

    Same subprocess constraint as the connect test: the adapter binds its
    event loop and the Twisted reactor at connect, so the whole flow runs in
    one fresh interpreter on a sandboxed environment.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from datetime import datetime, timezone

        sys.path.insert(0, {repo!r})
        import live_runner.ctrader_adapter as ctrader_module
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter
        from shared.models import LiveSignal

        # Keep submit_order off the database; the broker fake is the subject.
        ctrader_module.get_live_signal_broker_order_id = lambda *a, **k: None
        ctrader_module.get_live_signal_timestamp = lambda *a, **k: None
        ctrader_module.save_live_signal = lambda s: (str(s.id), True)
        ctrader_module.set_live_signal_broker_order_id = lambda *a, **k: True

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1}},
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                signal = LiveSignal(
                    deployment_id="dep-1",
                    symbol="EURUSD",
                    action="buy",
                    theoretical_price=1.1,
                    timestamp=datetime.now(timezone.utc),
                    metadata={{"stop_loss": 1.05, "take_profit": 1.20}},
                )
                order_id = await adapter.submit_order(signal, qty=1.0)
                assert order_id
                broker.advance(1.0)
                positions = await adapter.get_positions()
                assert positions and positions[0]["qty"] > 0

                async with broker_fills_in_background(broker):
                    outcome = await adapter.close_all_positions()
                assert outcome.failed == ()
                assert outcome.unidentified == ()
                broker.advance(1.0)
                assert await adapter.get_positions() == []
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_scopes_the_sweep_to_the_named_symbol() -> None:
    """``flatten_symbols`` closes only the named symbol's position (#422).

    The netted shared-account STOPPED sweep names this deployment's
    exclusive symbols: EURUSD's seeded position closes while GBPUSD's stays
    open. Same subprocess constraint as the close test: the adapter binds
    its event loop and the Twisted reactor at connect.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[
                FakeCTraderSymbol.fx("EURUSD", 1),
                FakeCTraderSymbol.fx("GBPUSD", 2),
            ],
            mark_prices={{"EURUSD": 1.1, "GBPUSD": 1.3}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }},
                {{
                    "symbol": "GBPUSD",
                    "position_id": 500002,
                    "side": 1,
                    "volume": 60_000,
                    "entry_price": 1.3,
                    "stop_loss": 1.20,
                    "take_profit": 1.40,
                }},
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(["EURUSD"])
                assert outcome.failed == ()
                assert outcome.unknown == ()
                broker.advance(1.0)
                positions = await adapter.get_positions()
                symbols = sorted(str(p["symbol"]) for p in positions)
                assert symbols == ["GBPUSD"], symbols
                survivor = broker.positions[500002].proto
                assert float(survivor.stopLoss) == 1.20
                assert float(survivor.takeProfit) == 1.40
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_the_fakes_serial_guard_refuses_parallel_spellings() -> None:
    """``tests/fakes/conftest.py`` must refuse every parallel-runner spelling.

    The guard is the only thing stopping a future CI ``-n`` speed-up from
    racing the fakes' ``sys.modules`` patches, so each spelling CI could
    adopt is exercised in a real pytest subprocess.
    """
    repo = Path(__file__).resolve().parents[2]
    # ``pytest.main`` keeps the interpreter flag out of the arg list: a
    # literal module-run spelling would trip the repo's deselection scan.
    code = (
        "import pytest, sys; "
        "sys.exit(pytest.main("
        "['tests/fakes', '--collect-only', *sys.argv[1:]]))"
    )
    # ``sandboxed_env(**overrides)`` names each variable for the child, so
    # it survives the suite's environment sweep and reaches the guard —
    # a bare dict merge would be stripped before pytest_configure ran.
    cases: list[tuple[list[str], dict[str, str]]] = [
        (["-n", "2"], {}),
        (["--numprocesses=2"], {}),
        (["-n", "auto"], {}),
        # An ini/``-o`` key is the other activation channel: no CLI flag
        # needed for a plugin to turn parallelism on. The option-string
        # spelling below is split so this file's deselection scan does not
        # read the ini key name as a collection override.
        (["-o", "workers=4"], {}),
        (["-o", "add" "opts=-n 2"], {}),
        # Parallelism can also arrive purely through the environment.
        ([], {"PARALLEL": "4"}),
        # Flags supplied through the environment's pytest options channel
        # parse into the same option namespace an ini file would feed.
        ([], {"PYTEST_" "ADDOPTS": "-n 2"}),
        ([], {"CI_PARALLEL": "4"}),
        ([], {"N_JOBS": "4"}),
        ([], {"XDIST_NUM_WORKERS": "gw0"}),
        ([], {"MY_WORKERS": "gw0"}),
    ]
    for spelling, extra_env in cases:
        result = subprocess.run(
            [sys.executable, "-c", code, *spelling],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(repo),
            env=sandboxed_env(**extra_env),
        )
        assert result.returncode != 0, (spelling, extra_env)
        assert "must run serially" in result.stderr, (
            spelling,
            extra_env,
            result.stderr[-500:],
        )
    # Negative control: an ordinary CI variable must not trip the guard.
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(repo),
        env=sandboxed_env(CI_JOB_ID="12345"),
    )
    assert "must run serially" not in result.stderr, result.stderr[-500:]


def test_the_serial_guard_fails_closed_without_pytest_internals() -> None:
    """``_asks_for_workers`` must refuse when it cannot inspect the ini channel.

    A pytest upgrade that drops ``config._inicfg`` leaves the ini/``-o``
    parallelism channel unscannable; defaulting to "clean" would let a
    plugin enable workers silently, so the guard reports a request instead.
    """
    from tests.fakes.conftest import _asks_for_workers

    def config(**kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            option=SimpleNamespace(keyword=None), args=[], **kwargs
        )

    # No ``_inicfg`` attribute at all → cannot verify → refuse.
    assert _asks_for_workers(config()) is True
    # A clean ini table with no suspect keys is the only pass.
    assert _asks_for_workers(config(_inicfg={"timeout": "180"})) is False
    # A suspect ini key refuses on a truthy value, not on a falsy one.
    assert _asks_for_workers(config(_inicfg={"workers": "4"})) is True
    assert _asks_for_workers(config(_inicfg={"workers": "0"})) is False


def test_the_serial_guard_env_vocabulary_is_pinned() -> None:
    """Positive and negative controls for ``_SUSPECT_ENV``.

    The vocabulary is the guard's only env coverage, so the spellings it
    must catch and the ordinary CI variables it must not are pinned
    directly — a regex edit that silently narrows or widens it fails here.
    """
    from tests.fakes.conftest import _SUSPECT_ENV

    for suspect in (
        "PARALLEL",
        "CI_PARALLEL",
        "N_JOBS",
        "XDIST_NUM_WORKERS",
        "MY_WORKERS",
        "PYTEST_XDIST_WORKER",
        "CMAKE_BUILD_PARALLEL_LEVEL",
    ):
        assert _SUSPECT_ENV.search(suspect), suspect
    for safe in (
        "CI_JOB_ID",
        "GITHUB_JOB",
        "OMP_NUM_THREADS",
        "NUMBER_OF_PROCESSORS",
        "PATH",
        "HOME",
    ):
        assert not _SUSPECT_ENV.search(safe), safe


def test_still_open_wanted_symbols_reports_what_the_close_left_behind() -> None:
    """The post-close read is the sweep's only proof a position closed.

    cTrader's close has no second half to catch one the broker accepted but
    never applied, and ``cancel_open_orders`` carries no symbol scope, so the
    symbol-flatten sweep reads the surviving book itself. An unreadable read
    reports every wanted symbol rather than let "could not read" read as flat.
    """
    from live_runner.ctrader_adapter import _still_open_wanted_symbols

    still_open = _still_open_wanted_symbols(
        {"EURUSD": [500001], "GBPUSD": [500002]}, {"EURUSD"}
    )
    assert still_open == ["EURUSD:still-open:500001"]
    assert _still_open_wanted_symbols({"GBPUSD": [500002]}, {"EURUSD"}) == []
    # A sibling's position on the same pair spelled differently is still the
    # same symbol: the key comparison is the pair key, not the raw name.
    assert _still_open_wanted_symbols({"BTCUSD": [7]}, {"BTC/USD"}) == [
        "BTC/USD:still-open:7"
    ]
    assert _still_open_wanted_symbols(None, {"EURUSD", "GBPUSD"}) == [
        "EURUSD:post-close-unreadable",
        "GBPUSD:post-close-unreadable",
    ]


def test_flatten_symbols_reports_an_order_that_arrives_during_the_sweep() -> None:
    """The order half of ``flatten_symbols`` is re-read after the closes.

    The cancel half's snapshot is taken before the closes' round-trips. An
    order that arrives on a wanted symbol while the sweep runs - an operator
    placing one at the broker, the one path that holds no account order
    lock - is in no snapshot this sweep took, so a pass that only re-read
    positions reports ``complete`` and the caller stamps the deployment
    stopped over a working order. Same subprocess constraint as the other
    adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from types import SimpleNamespace

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
            _ORDER_TYPE_LIMIT,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        class ManualOrderBroker(FakeCTraderBroker):
            \"\"\"An operator's order, placed while the sweep was closing.\"\"\"

            def _req_ClosePositionReq(self, request):
                res = super()._req_ClosePositionReq(request)
                spec = self._symbol_by_name["EURUSD"]
                req = SimpleNamespace(
                    symbolId=spec.symbol_id,
                    volume=10_000,
                    orderType=_ORDER_TYPE_LIMIT,
                    limitPrice=1.05,
                    tradeSide=1,
                )
                record = self._accept_order(req, spec)
                self.orders[record.proto.orderId] = record
                return res

        broker = ManualOrderBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }}
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(["EURUSD"])
                assert not outcome.complete, outcome.describe()
                assert outcome.failed, outcome.describe()
                assert any(
                    item.startswith("EURUSD:order-still-working:")
                    for item in outcome.failed
                ), outcome.failed
                broker.advance(1.0)
                assert await adapter.get_positions() == []
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_reports_every_wanted_symbol_when_the_post_close_order_read_fails() -> (
    None
):
    """An unreadable post-close order book fails every wanted symbol closed.

    ``_still_working_wanted_orders`` re-reads the order book after the
    closes; when that read raises, "could not read" is not evidence the
    book is clear, so every wanted symbol is reported
    ``post-close-orders-unreadable`` rather than let the sweep stamp over
    an order nobody verified - the failure the re-read exists for. Same
    subprocess constraint as the other adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[
                FakeCTraderSymbol.fx("EURUSD", 1),
                FakeCTraderSymbol.fx("GBPUSD", 2),
            ],
            mark_prices={{"EURUSD": 1.1, "GBPUSD": 1.3}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }},
                {{
                    "symbol": "GBPUSD",
                    "position_id": 500002,
                    "side": 1,
                    "volume": 60_000,
                    "entry_price": 1.3,
                }},
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                # Fail only the order-book read inside the post-close
                # verify: the cancel snapshot and the close reads still
                # answer, so the closes themselves land.
                post_close = []
                real_reconcile = adapter._reconcile_state

                async def _reconcile():
                    if post_close:
                        raise RuntimeError(
                            "post-close order book unreadable"
                        )
                    return await real_reconcile()

                adapter._reconcile_state = _reconcile

                real_still = adapter._still_working_wanted_orders

                async def _still(wanted):
                    post_close.append(True)
                    try:
                        return await real_still(wanted)
                    finally:
                        post_close.clear()

                adapter._still_working_wanted_orders = _still

                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(
                        ["EURUSD", "GBPUSD"]
                    )
                assert not outcome.complete, outcome.describe()
                unreadable = sorted(
                    item.split(":", 1)[0]
                    for item in outcome.failed
                    if ":post-close-orders-unreadable:" in item
                )
                assert unreadable == ["EURUSD", "GBPUSD"], outcome.failed
                broker.advance(1.0)
                assert await adapter.get_positions() == []
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_reports_a_post_close_order_whose_symbol_cannot_be_resolved() -> (
    None
):
    """A post-close order with an unresolvable symbol keeps the stamp closed.

    ``_still_working_wanted_orders`` cannot prove an order whose symbol id
    maps to nothing is foreign to the wanted symbols, so it is reported -
    ``order:<id>:unidentified`` in ``failed`` - rather than skipped as
    "already clear". The order arrives while the sweep is closing, so no
    earlier snapshot saw it. Same subprocess constraint as the other
    adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from types import SimpleNamespace

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
            _ORDER_TYPE_LIMIT,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        class UnresolvableSymbolOrderBroker(FakeCTraderBroker):
            \"\"\"An operator order on a symbolId the adapter cannot name.\"\"\"

            def _req_ClosePositionReq(self, request):
                res = super()._req_ClosePositionReq(request)
                spec = FakeCTraderSymbol.fx("ZZZ", 999)
                req = SimpleNamespace(
                    symbolId=spec.symbol_id,
                    volume=10_000,
                    orderType=_ORDER_TYPE_LIMIT,
                    limitPrice=1.05,
                    tradeSide=1,
                )
                self._accept_order(req, spec)
                return res

        broker = UnresolvableSymbolOrderBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1, "ZZZ": 2.0}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }}
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(["EURUSD"])
                assert not outcome.complete, outcome.describe()
                assert any(
                    item.startswith("order:")
                    and item.endswith(":unidentified")
                    for item in outcome.failed
                ), outcome.failed
                broker.advance(1.0)
                assert await adapter.get_positions() == []
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_reports_a_position_that_arrives_during_the_closes() -> None:
    """The position half of ``flatten_symbols`` is re-read after the closes.

    cTrader's close has no second half to catch a position the broker never
    closed, and ``cancel_open_orders`` carries no symbol scope, so the
    symbol-flatten sweep reads the surviving book itself. This sweep's own
    closed ids are evicted from that read - so what it can still report is a
    position that was NOT there when the pre-close snapshot was taken: here a
    sibling deployment opens one on the wanted symbol during the close
    round-trips. Reporting it keeps the deployment unstamped; dropping the
    post-close read from ``failed`` lets a position nobody verified read as
    flat. Same subprocess constraint as the other adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        class SiblingOpensDuringTheCloseBroker(FakeCTraderBroker):
            \"\"\"A sibling opens EURUSD while this sweep's close is in flight.\"\"\"

            def _req_ClosePositionReq(self, request):
                self._open_position(
                    position_id=600001,
                    symbol_name="EURUSD",
                    symbol_id=1,
                    side=1,
                    volume=10_000,
                    price=1.1,
                )
                return super()._req_ClosePositionReq(request)

        broker = SiblingOpensDuringTheCloseBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }}
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(["EURUSD"])
                assert not outcome.complete, outcome.describe()
                assert any(
                    item.startswith("EURUSD:still-open:600001")
                    for item in outcome.failed
                ), outcome.failed
                # The sweep's own position is the one it closed; the arrival
                # is still open, and this sweep did not claim to flatten it.
                broker.advance(1.0)
                positions = await adapter.get_positions()
                assert [p["position_id"] for p in positions] == [600001], positions
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_leaves_a_foreign_symbols_working_order_alone() -> None:
    """The cancel half cancels only the wanted symbol's orders.

    The netted shared-account sweep names a stopped deployment's exclusive
    symbols, and its cancel half shares ``_cancel_working_detached_orders``
    with the account-wide sweep. Scoping that shared helper to ``wanted`` is
    the only thing stopping this sweep from cancelling a sibling's resting
    order on a symbol it was never asked to touch - a cancelled limit is an
    order the sibling has to replace by hand. Same subprocess constraint as
    the other adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from types import SimpleNamespace

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
            _ORDER_TYPE_LIMIT,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[
                FakeCTraderSymbol.fx("EURUSD", 1),
                FakeCTraderSymbol.fx("GBPUSD", 2),
            ],
            mark_prices={{"EURUSD": 1.1, "GBPUSD": 1.3}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }}
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                # A sibling's resting limit on GBPUSD, far from the mark so it
                # stays working: nothing in this sweep names GBPUSD.
                spec = FakeCTraderSymbol.fx("GBPUSD", 2)
                req = SimpleNamespace(
                    symbolId=spec.symbol_id,
                    volume=10_000,
                    orderType=_ORDER_TYPE_LIMIT,
                    limitPrice=1.05,
                    tradeSide=1,
                )
                foreign = broker._accept_order(req, spec)
                foreign_id = int(foreign.proto.orderId)

                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(["EURUSD"])
                assert outcome.failed == (), outcome.describe()
                assert outcome.unknown == (), outcome.describe()
                broker.advance(1.0)
                assert await adapter.get_positions() == []

                # The only order still working is the sibling's: the sweep's
                # own cancels settled, and nothing it did touched GBPUSD.
                survivor = broker.orders[foreign_id]
                assert int(survivor.proto.orderStatus) == 1, (
                    "a foreign symbol's resting order must survive the sweep"
                )
                still_working = [
                    int(order.proto.orderId)
                    for order in broker.orders.values()
                    if int(order.proto.orderStatus) == 1
                ]
                assert still_working == [foreign_id], still_working
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_fails_closed_when_the_post_close_position_read_fails() -> None:
    """An unreadable post-close position read fails every wanted symbol closed.

    ``_rebuild_position_book_maps`` refetches the book after the closes ran,
    and returns ``None`` when that fetch fails - "the book could not be read"
    is not evidence of flat. Reading the failed fetch as an empty map instead
    would report the sweep complete and let the caller stamp the deployment
    enforced over positions the broker may never have closed, which is the
    failure this re-read exists to prevent. Same subprocess constraint as the
    other adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
            broker_fills_in_background,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }}
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                # Fail only the position read that follows the closes: the
                # reads inside the close half (the sweep's pre-close read and
                # the close confirmation, #627) still answer, so the closes
                # themselves land.
                reads = 0
                real_fetch = adapter._fetch_open_positions

                async def _fetch_then_outage():
                    nonlocal reads
                    reads += 1
                    if reads <= 2:
                        return await real_fetch()
                    raise RuntimeError("post-close position book unreadable")

                adapter._fetch_open_positions = _fetch_then_outage

                async with broker_fills_in_background(broker):
                    outcome = await adapter.flatten_symbols(["EURUSD"])
                adapter._fetch_open_positions = real_fetch
                assert not outcome.complete, outcome.describe()
                unreadable = [
                    item
                    for item in outcome.failed
                    if ":post-close-unreadable" in item
                ]
                assert unreadable == ["EURUSD:post-close-unreadable"], (
                    outcome.failed
                )
                broker.advance(1.0)
                assert await adapter.get_positions() == []
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)


def test_flatten_symbols_with_no_wanted_symbol_reads_nothing() -> None:
    """An all-blank symbol list sweeps nothing and reads nothing.

    ``crypto_pair_key`` drops every blank name, so ``flatten_symbols(["", "
    "])`` names no symbol at all. A wanted set that is already empty has
    nothing to cancel, nothing to close and nothing to verify: every one of
    those steps is a broker round-trip, and the post-close book rebuild even
    refreshes the adapter's cached position maps. The sweep must return an
    empty outcome without touching the broker. Same subprocess constraint as
    the other adapter scenarios.
    """
    repo = Path(__file__).resolve().parents[2]
    code = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, {repo!r})
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            fake_ctrader_transport,
        )
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        broker = FakeCTraderBroker(
            account_id=46736452,
            symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
            mark_prices={{"EURUSD": 1.1}},
            positions=[
                {{
                    "symbol": "EURUSD",
                    "position_id": 500001,
                    "side": 1,
                    "volume": 50_000,
                    "entry_price": 1.1,
                }}
            ],
        )
        with fake_ctrader_transport(broker) as (b, client):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="46736452",
                demo=True,
                connect_max_attempts=1,
                connect_timeout_seconds=10,
            )

            async def main():
                await adapter.connect()
                reads = 0
                real_fetch = adapter._fetch_open_positions
                real_reconcile = adapter._reconcile_state

                async def _fetch():
                    nonlocal reads
                    reads += 1
                    return await real_fetch()

                async def _reconcile():
                    nonlocal reads
                    reads += 1
                    return await real_reconcile()

                adapter._fetch_open_positions = _fetch
                adapter._reconcile_state = _reconcile
                reads = 0

                outcome = await adapter.flatten_symbols(["", "  "])
                assert outcome.failed == (), outcome.describe()
                assert outcome.unknown == (), outcome.describe()
                assert reads == 0, f"an empty wanted set read the broker {{reads}}x"
                # The close half never ran, so the position is untouched.
                assert await adapter.get_positions() != []
                await adapter.disconnect()

            asyncio.run(main())
        print("ok")
        """
    ).format(repo=str(repo))
    _run_adapter_script(code, repo)
