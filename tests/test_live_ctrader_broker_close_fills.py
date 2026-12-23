"""Issue #144 / PR #277 decision: book a cTrader broker-side position close.

A cTrader SL/TP fill - and, through the same chain, a flatten or a manual close -
is a deal this platform never submitted, so its execution event names no signal
of ours and used to be retained forever: the ledger kept counting shares the
broker position no longer held, and #142's guard refused every later exit.

cTrader gives an exact chain the Alpaca bracket does not need: ``deal ->
positionId -> ProtoOAOrderListByPositionId -> the opening order's
clientOrderId/orderId -> the persisted signal``. The close is booked against the
parent signal's deployment ledger through the same
``record_live_broker_side_close_fill`` path, but ONLY when the chain resolves to
exactly one signal on this account. Anything else - no opening order, several
opening orders (a netted book), an unresolvable fill - is NOT guessed into a
ledger: the account+symbol is flagged ``ledger_reconciliation_required`` in the
control audit trail and the event is retained for reconciliation, per the
maintainer decision on #277.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlmodel import select

from live_runner.accounts_store import (
    get_live_adapter_state,
    set_live_adapter_state,
)
from live_runner.ctrader_adapter import (
    CTraderApiError,
    CTraderLiveAdapter,
    SymbolScale,
)
from live_runner.ledger.store import (
    BROKER_CLOSE_SIGNAL_SOURCE,
    LEDGER_RECONCILIATION_AUDIT_ACTION,
    LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION,
    broker_close_signal_id,
    flag_live_ledger_reconciliation,
    list_unresolved_ledger_reconciliation_flags,
    resolve_ledger_reconciliation_flag,
    save_live_execution,
    save_live_signal,
)
from live_runner.reconciliation.ctrader_scan import (
    BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS,
    BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS,
    BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS,
    BROKER_CLOSE_RECONCILE_WINDOW_MS,
)
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveControlAuditModel,
    LiveExecutionModel,
    LiveSignalModel,
)
from shared.models import LiveDeploymentConfig, LiveExecution, LiveSignal
from tests.conftest import seed_live_deployments

ACCOUNT = "ctrader-account-144"
DEP_ENTRY = "33333333-3333-4333-8333-cccccccccccc"
DEP_OTHER = "44444444-4444-4444-8444-dddddddddddd"
SYMBOL_ID = 101
POSITION_ID = 4242
ENTRY_ORDER_ID = 555
CLOSE_ORDER_ID = 777
PROTECTION_ORDER_ID = 888
# Fixture times stay inside every broker-read window the adapter computes
# (open-exposure minus margin, or the flat 7-day fallback): the shared fake
# honours ``fromTimestamp``/``toTimestamp`` like the real broker, so a fixed
# calendar date would silently age out of the windows as time passes.
T0 = datetime.now(timezone.utc) - timedelta(days=2)
T0_MS = int(T0.timestamp() * 1000)
T1 = T0 + timedelta(hours=4, minutes=30)
T1_MS = int(T1.timestamp() * 1000)


@pytest.fixture
def database(isolated_db):
    db = isolated_db[0]
    seed_live_deployments(db, [DEP_ENTRY, DEP_OTHER], account_id=ACCOUNT)
    return db


# ─── fixtures / helpers ───────────────────────────────────────────────────────────────────────


def _persist_entry(
    database,
    *,
    deployment_id: str = DEP_ENTRY,
    symbol: str = "AAPL",
    action: str = "buy",
    qty: float = 10.0,
    order_id: int | None = ENTRY_ORDER_ID,
    at: datetime | None = None,
) -> str:
    """One entry signal of one deployment, filled at the broker and recorded.

    ``order_id=None`` leaves ``broker_order_id`` unset - the state between
    the submit ack and ``set_live_signal_broker_order_id`` (or after a crash
    inside that window). ``at`` backdates the signal/execution timestamps;
    reconcile scan floors derive from the oldest open lot, so tests needing
    a deep scan window age the entry rather than the fake's clock.
    """
    entry_at = at or T0
    signal = LiveSignal(
        deployment_id=deployment_id,
        symbol=symbol,
        action=action,
        theoretical_price=100.0,
        timestamp=entry_at,
        metadata=(
            {"broker_order_id": str(order_id)} if order_id is not None else {}
        ),
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    assert database.save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=100.0,
            actual_price_observed="observed",
            filled_qty=qty,
            commission=0.0,
            timestamp=entry_at,
            broker_order_id=str(order_id or ""),
            dedupe_key=f"ctrader:test:entry:{signal_id}",
        )
    )
    return signal_id


def _ctrader_messages() -> tuple[Any, Any]:
    """``(OpenApiMessages_pb2, OpenApiModelMessages_pb2)`` after type loading."""
    from tests.fakes import ctrader as fakes_mod

    fakes_mod._ensure_types()
    return fakes_mod._m, fakes_mod._mm


def _entry_order(signal_id: str, *, order_id: int = ENTRY_ORDER_ID) -> Any:
    """The position's opening order as OrderListByPositionId reports it."""
    _m, mm = _ctrader_messages()
    order = mm.ProtoOAOrder()
    order.orderId = order_id
    order.clientOrderId = str(signal_id)
    order.positionId = POSITION_ID
    order.closingOrder = False
    order.orderType = mm.ProtoOAOrderType.MARKET
    order.orderStatus = mm.ProtoOAOrderStatus.ORDER_STATUS_FILLED
    order.executionPrice = 100.0
    order.executedVolume = 10
    order.utcLastUpdateTimestamp = T0_MS
    trade_data = order.tradeData
    trade_data.symbolId = SYMBOL_ID
    trade_data.volume = 10
    trade_data.tradeSide = mm.ProtoOATradeSide.BUY
    trade_data.openTimestamp = T0_MS
    return order


def _protection_order() -> Any:
    """The attached SL/TP order: on the position, but it names no signal."""
    _m, mm = _ctrader_messages()
    order = mm.ProtoOAOrder()
    order.orderId = PROTECTION_ORDER_ID
    order.clientOrderId = ""
    order.positionId = POSITION_ID
    order.closingOrder = False
    order.orderType = mm.ProtoOAOrderType.STOP_LOSS_TAKE_PROFIT
    order.orderStatus = mm.ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED
    order.executedVolume = 0
    order.utcLastUpdateTimestamp = T0_MS
    trade_data = order.tradeData
    trade_data.symbolId = SYMBOL_ID
    trade_data.volume = 10
    trade_data.tradeSide = mm.ProtoOATradeSide.SELL
    trade_data.openTimestamp = T0_MS
    return order


def _closing_order(*, order_id: int = CLOSE_ORDER_ID, volume: float = 10.0) -> Any:
    _m, mm = _ctrader_messages()
    order = mm.ProtoOAOrder()
    order.orderId = order_id
    order.clientOrderId = ""
    order.positionId = POSITION_ID
    order.closingOrder = True
    order.orderType = mm.ProtoOAOrderType.MARKET
    order.orderStatus = mm.ProtoOAOrderStatus.ORDER_STATUS_FILLED
    order.executedVolume = int(volume)
    order.executionPrice = 95.0
    order.utcLastUpdateTimestamp = T1_MS
    trade_data = order.tradeData
    trade_data.symbolId = SYMBOL_ID
    trade_data.volume = int(volume)
    trade_data.tradeSide = mm.ProtoOATradeSide.SELL  # SELL closes the long
    trade_data.openTimestamp = T1_MS
    return order


def _close_deal(
    *,
    deal_id: int = 9001,
    order_id: int = CLOSE_ORDER_ID,
    volume: float = 10.0,
    timestamp_ms: int = T1_MS,
) -> Any:
    _m, mm = _ctrader_messages()
    deal = mm.ProtoOADeal()
    deal.dealId = deal_id
    deal.orderId = order_id
    deal.positionId = POSITION_ID
    deal.symbolId = SYMBOL_ID
    deal.volume = int(volume)
    deal.filledVolume = int(volume)
    deal.dealStatus = mm.ProtoOADealStatus.FILLED
    deal.tradeSide = mm.ProtoOATradeSide.SELL
    deal.executionPrice = 95.0
    deal.executionTimestamp = timestamp_ms
    deal.utcLastUpdateTimestamp = 0
    deal.commission = 0
    deal.moneyDigits = 2
    # A deal that closed position volume: setting any subfield marks the
    # message present, which is what ``HasField("closePositionDetail")`` reads.
    deal.closePositionDetail.closedVolume = int(volume)
    return deal


def _event(order: Any, deal: Any, *, execution_type: int | None = None) -> Any:
    """A ProtoOAExecutionEvent carrying ``order`` and ``deal``."""
    m, mm = _ctrader_messages()
    if execution_type is None:
        execution_type = int(mm.ProtoOAExecutionType.ORDER_FILLED)
    event = m.ProtoOAExecutionEvent()
    event.executionType = execution_type
    if order is not None:
        event.order.CopyFrom(order)
    if deal is not None:
        event.deal.CopyFrom(deal)
    return event


_ADAPTER_LOOP: Any = None


def _shared_adapter_loop() -> Any:
    """One throwaway loop for ``_load_openapi_types``' ``_loop`` assert.

    The reactor pin is stubbed by the autouse fixture and the wire is faked
    at ``_send_request_with_refresh_retry``, so the loop never runs.
    """
    global _ADAPTER_LOOP
    if _ADAPTER_LOOP is None:
        _ADAPTER_LOOP = asyncio.new_event_loop()
    return _ADAPTER_LOOP


@pytest.fixture(autouse=True)
def _ctrader_adapter_without_reactor_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_load_openapi_types`` pins the asyncio reactor to ``adapter._loop``;
    these tests never touch the wire, so the pin is stubbed out."""
    from live_runner import ctrader_adapter as ctrader_module

    monkeypatch.setattr(
        ctrader_module, "_ensure_asyncio_twisted_reactor", lambda _loop: None
    )


def _adapter(
    database,
    *,
    position_orders: dict[int, list[Any]] | None = None,
    deal_list: list[Any] | None = None,
    deal_list_has_more: Any = False,
    deal_list_fail_predicate: Any = None,
    order_details: dict[int, Any] | None = None,
    order_details_deals: dict[int, list[Any]] | None = None,
) -> CTraderLiveAdapter:
    """A cTrader adapter whose broker is ``tests.fakes.ctrader.FakeCTraderBroker``.

    ``position_orders``/``order_details`` seed the broker's order book (the
    same rows ``OrderListByPositionId``/``OrderDetails`` report); ``deal_list``
    and ``order_details_deals`` seed its deal tape. ``deal_list_has_more`` and
    ``deal_list_fail_predicate`` reproduce window-dependent DealList
    truncation/failures the fake clock cannot express, applied in the
    transport shim below.
    """
    from tests.fakes import ctrader as fakes_mod
    from tests.fakes.ctrader import FakeCTraderBroker, FakeCTraderSymbol

    _m, _mm = _ctrader_messages()
    broker = FakeCTraderBroker(
        account_id=12345,
        symbols=[
            FakeCTraderSymbol.fx(
                "AAPL",
                SYMBOL_ID,
                digits=2,
                lot_size=100.0,  # volume_per_qty = lotSize / 100 = 1.0
                min_volume=1,
                step_volume=1,
            )
        ],
        mark_prices={"AAPL": 100.0},
    )

    def _seed_order(order: Any) -> None:
        order_id = int(getattr(order, "orderId", 0) or 0)
        assert order_id, "seeded order has no orderId"
        broker.orders[order_id] = fakes_mod._FakeOrder(
            proto=order,
            symbol_name="AAPL",
            symbol_id=SYMBOL_ID,
            accepted_ms=int(getattr(order, "utcLastUpdateTimestamp", 0) or 0),
        )

    for orders in (position_orders or {}).values():
        for order in orders:
            _seed_order(order)
    for order in (order_details or {}).values():
        _seed_order(order)

    seen_deal_ids: set[int] = set()
    for deal in list(deal_list or []) + [
        deal
        for deals in (order_details_deals or {}).values()
        for deal in deals
    ]:
        deal_id = int(getattr(deal, "dealId", 0) or 0)
        if deal_id and deal_id in seen_deal_ids:
            continue
        if deal_id:
            seen_deal_ids.add(deal_id)
        broker.deals.append(deal)

    real_handle = broker.handle

    def handle(request: Any) -> Any:
        if isinstance(request, _m.ProtoOADealListReq):
            from_ms = int(getattr(request, "fromTimestamp", 0) or 0)
            to_ms = int(getattr(request, "toTimestamp", 0) or 0)
            failure = (
                deal_list_fail_predicate(from_ms, to_ms)
                if callable(deal_list_fail_predicate)
                else None
            )
            if failure:
                if isinstance(failure, BaseException):
                    raise failure
                raise CTraderApiError("TOO_MANY_REQUESTS", "deal list window failed")
            response = real_handle(request)
            has_more = (
                deal_list_has_more(from_ms, to_ms)
                if callable(deal_list_has_more)
                else deal_list_has_more
            )
            response.hasMore = bool(has_more)
            return response
        return real_handle(request)

    broker.handle = handle  # type: ignore[assignment]

    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="12345",
        account_config_id=ACCOUNT,
        demo=True,
    )
    adapter._symbol_name_to_id = {"AAPL": SYMBOL_ID}
    # volume_per_qty=1.0: broker volume units ARE qty units, so test quantities
    # read the same on both sides of the conversion.
    adapter._symbol_props["AAPL"] = SymbolScale(
        volume_per_qty=1.0, price_digits=2, min_volume=1, lot_size=100.0, source="test"
    )
    adapter._loop = _shared_adapter_loop()
    adapter._load_openapi_types()

    requests_log: list[Any] = []

    async def fake_send(request: Any, *, timeout_seconds: int = 10, _depth: int = 0) -> Any:
        requests_log.append(request)
        return broker.handle(request)

    adapter._send_request_with_refresh_retry = fake_send  # type: ignore[assignment]
    adapter._test_requests = requests_log
    adapter._broker_close_deal_list_min_interval_seconds = 0.0
    adapter._fake_broker = broker
    return adapter


def _ledger(database, deployment_id: str = DEP_ENTRY, symbol: str = "AAPL") -> float:
    return float(database.get_live_deployment_net_filled_qty(deployment_id, symbol))


def _reconciliation_flags(database) -> list[dict[str, Any]]:
    return [
        row
        for row in database.list_live_control_audit(limit=200)
        if row["action"] == database.LEDGER_RECONCILIATION_AUDIT_ACTION
    ]


# ─── the stream path ──────────────────────────────────────────────────────────────────────────


def test_a_position_close_books_against_the_parent_deployment_ledger(database) -> None:
    """The issue's cTrader case: an SL/TP fill reduces the ledger to zero."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id), _protection_order()]},
    )

    asyncio.run(
        adapter._persist_execution_event(_event(_closing_order(), _close_deal()))
    )

    assert _ledger(database) == pytest.approx(0.0)
    assert _ledger(database, DEP_OTHER) == pytest.approx(0.0)


def test_a_cold_position_close_is_valued_once_the_lookup_succeeds(database) -> None:
    """#784: a stop recovered before any lookup must not stay NULL; the older
    entry row, whose rate is unknown, must."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id), _protection_order()]},
    )
    adapter._connected = True
    adapter._authenticated = True

    async def _lookup(symbol: str) -> Any:
        adapter._note_pip_value_for_ledger(symbol, 0.5)
        return SimpleNamespace(value=0.5)

    adapter.get_pip_value = _lookup  # type: ignore[method-assign]

    async def _run() -> None:
        await adapter._persist_execution_event(_event(_closing_order(), _close_deal()))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if asyncio.all_tasks() == {asyncio.current_task()}:
                return

    asyncio.run(_run())
    with _db_core.get_session() as session:
        rows = session.exec(select(LiveExecutionModel)).all()
    assert sorted((row.filled_qty, row.actual_price, row.pip_value) for row in rows) == [
        (10.0, 95.0, 0.5),
        (10.0, 100.0, None),
    ]


def test_the_close_lands_on_a_broker_close_signal_of_the_parents_deployment(database) -> None:

    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})

    asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    close_signal_id = broker_close_signal_id(signal_id)
    with _db_core.get_session() as session:
        close_signal = session.get(LiveSignalModel, close_signal_id)
        executions = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == close_signal_id
            )
        ).all()
    assert close_signal is not None
    assert close_signal.deployment_id == DEP_ENTRY
    assert close_signal.action == "sell"  # the reducing side of a buy entry
    assert close_signal.source == BROKER_CLOSE_SIGNAL_SOURCE
    assert float(executions[0].filled_qty) == pytest.approx(10.0)
    assert float(executions[0].actual_price) == pytest.approx(95.0)


def test_a_sell_entry_is_closed_by_a_buy_deal(database) -> None:
    signal_id = _persist_entry(database, action="sell", qty=4.0)
    closing = _closing_order(volume=4.0)
    closing.tradeData.tradeSide = 1  # BUY closes the short
    deal = _close_deal(volume=4.0)
    deal.tradeSide = 1
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})

    asyncio.run(adapter._persist_execution_event(_event(closing, deal)))

    assert _ledger(database) == pytest.approx(0.0)


def test_a_partial_close_leaves_the_remainder_in_the_ledger(database) -> None:
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})

    asyncio.run(
        adapter._persist_execution_event(
            _event(_closing_order(volume=4.0), _close_deal(deal_id=9001, volume=4.0))
        )
    )
    assert _ledger(database) == pytest.approx(6.0)

    asyncio.run(
        adapter._persist_execution_event(
            _event(
                _closing_order(order_id=778, volume=6.0),
                _close_deal(deal_id=9002, order_id=778, volume=6.0),
            )
        )
    )
    assert _ledger(database) == pytest.approx(0.0)


def test_a_redelivered_close_is_a_skip_not_a_second_close(database) -> None:
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    event = _event(_closing_order(), _close_deal())

    asyncio.run(adapter._persist_execution_event(event))
    asyncio.run(adapter._persist_execution_event(event))

    assert _ledger(database) == pytest.approx(0.0)

    with _db_core.get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == broker_close_signal_id(signal_id)
            )
        ).all()
    assert len(rows) == 1


def test_a_close_resolved_by_broker_order_id_alone_books(database) -> None:
    """After a restart the in-memory maps are empty: the opening order's id is
    recovered through ``find_live_signal_id_by_broker_order_id``."""
    _persist_entry(database, qty=10.0)
    entry = _entry_order("")  # no clientOrderId echoed
    entry.clientOrderId = ""
    adapter = _adapter(database, position_orders={POSITION_ID: [entry]})

    asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    assert _ledger(database) == pytest.approx(0.0)


# ─── flatten / manual / ambiguous: flag, never guess ──────────────────────────────────────────


def test_a_position_with_two_opening_orders_is_flagged_not_guessed(database) -> None:
    """A netted book: two opening orders name two signals, so no attribution."""
    first = _persist_entry(database, qty=6.0)
    second = _persist_entry(database, qty=4.0)
    adapter = _adapter(
        database,
        position_orders={
            POSITION_ID: [_entry_order(first), _entry_order(second, order_id=556)]
        },
    )

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    assert _ledger(database) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["target_id"] == f"{ACCOUNT}:AAPL"
    assert flags[0]["detail"]["cause"] == "ambiguous_parent"


def test_a_close_of_a_position_no_signal_opened_is_flagged(database) -> None:
    """Manual position, or one opened before the platform: nothing to book to."""
    adapter = _adapter(database, position_orders={POSITION_ID: []})

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    assert _reconciliation_flags(database)[0]["detail"]["cause"] == "no_opening_order"


def test_a_close_with_no_position_id_is_flagged(database) -> None:
    deal = _close_deal()
    deal.positionId = 0
    order = _closing_order()
    order.positionId = 0
    adapter = _adapter(database)

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(_event(order, deal)))

    assert _reconciliation_flags(database)[0]["detail"]["cause"] == "no_position_id"


def test_an_own_exit_fill_is_never_taken_for_a_broker_close(database) -> None:
    """Our ClosePositionReq orders persist their broker order id on the exit
    signal, so the normal path resolves them before the close path is tried."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_signal = LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=T1,
        metadata={
            "broker_order_id": str(CLOSE_ORDER_ID),
            "signal_intent": "exit",
            "exit_only": True,
            "risk_sizing_mode": "exit_only",
        },
    )
    exit_id, created = save_live_signal(exit_signal)
    assert created
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    # The fill landed on the EXIT signal (sell, -10), not on a broker_close row:
    # net ledger is entry(+10) + exit(-10) = 0 either way, so count the rows.
    with _db_core.get_session() as session:
        exit_rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == exit_id
            )
        ).all()
        close_rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == broker_close_signal_id(entry_id)
            )
        ).all()
    assert len(exit_rows) == 1
    assert exit_rows[0].dedupe_key == "ctrader:deal:9001"
    assert close_rows == []
    assert _reconciliation_flags(database) == []


# ─── own close fills whose clientOrderId is not ours (#144 follow-up) ──────────────────────────
#
# ``ProtoOAClosePositionReq`` has no ``clientOrderId`` field (payloadType,
# ctidTraderAccountId, positionId, volume), so the execution event for one of
# our exits carries an SDK/broker-assigned id - never the signal UUID. The
# attribution is the broker order id the submit persisted instead; without it
# the fill was booked as a synthetic broker-side close and every later
# reconcile of the exit signal hit the dedupe-key collision.

SDK_CLOSE_CLIENT_ORDER_ID = "12345-0f1e2d3c-ProtoOAClosePositionReq-3"


def _persist_exit_signal(
    database,
    *,
    deployment_id: str = DEP_ENTRY,
    order_id: int | None = CLOSE_ORDER_ID,
    action: str = "sell",
    metadata_extra: dict[str, Any] | None = None,
) -> str:
    """An exit-only signal as the internal runner persists it.

    ``order_id=None`` leaves ``broker_order_id`` unset, the state between
    ``save_live_signal`` and ``set_live_signal_broker_order_id``.
    """

    metadata: dict[str, Any] = {
        "signal_intent": "exit",
        "exit_only": True,
        "risk_sizing_mode": "exit_only",
        **(metadata_extra or {}),
    }
    if order_id is not None:
        metadata["broker_order_id"] = str(order_id)
    signal = LiveSignal(
        deployment_id=deployment_id,
        symbol="AAPL",
        action=action,
        theoretical_price=95.0,
        timestamp=T1,
        metadata=metadata,
    )
    signal_id, created = save_live_signal(signal)
    assert created
    return signal_id


def _sdk_closing_order(*, order_id: int = CLOSE_ORDER_ID, volume: float = 10.0) -> Any:
    """The closing order as the broker reports it for a ClosePositionReq:
    an SDK-assigned ``clientOrderId`` that is not our signal UUID."""
    order = _closing_order(order_id=order_id, volume=volume)
    order.clientOrderId = SDK_CLOSE_CLIENT_ORDER_ID
    return order


def _signal_execution_rows(database, signal_id: str) -> list[Any]:

    with _db_core.get_session() as session:
        return session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == signal_id
            )
        ).all()


def test_own_close_fill_with_sdk_client_order_id_attributes_by_broker_order_id(
    database,
) -> None:
    """The soak bug: the fill's clientOrderId parses as no signal, but its
    order id is persisted on the exit signal - attribute there, book no
    synthetic broker-side close."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(database)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    exit_rows = _signal_execution_rows(database, exit_id)
    assert len(exit_rows) == 1
    assert exit_rows[0].dedupe_key == "ctrader:deal:9001"
    assert exit_rows[0].broker_order_id == str(CLOSE_ORDER_ID)
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    with _db_core.get_session() as session:
        assert (
            session.get(LiveSignalModel, broker_close_signal_id(entry_id)) is None
        )
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_own_close_fill_attributes_via_the_in_memory_order_map(database) -> None:
    """Same attribution while the process lives: ``_order_id_to_signal_id``
    resolves the order id even before ``broker_order_id`` is persisted."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(database, order_id=None)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})
    adapter._order_id_to_signal_id[CLOSE_ORDER_ID] = exit_id

    asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    assert len(_signal_execution_rows(database, exit_id)) == 1
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _ledger(database) == pytest.approx(0.0)


def test_an_ambiguous_order_id_attributes_to_the_single_exit_owner(database) -> None:
    """Pre-mortem: ``broker_order_id`` is not unique, so a recovered duplicate
    can leave an entry and an exit signal sharing one order id. Only an
    exit-only signal can claim a position-close fill this way - when exactly
    one match is an exit it is the plausible owner; booking the fill as a
    broker-side close would leave the real exit looking unfilled."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(
        database,
        order_id=ENTRY_ORDER_ID,
        metadata_extra={"position_id": POSITION_ID},
    )
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(
        adapter._persist_execution_event(
            _event(
                _sdk_closing_order(order_id=ENTRY_ORDER_ID),
                _close_deal(order_id=ENTRY_ORDER_ID),
            )
        )
    )

    assert len(_signal_execution_rows(database, exit_id)) == 1
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _ledger(database) == pytest.approx(0.0)


def test_a_close_fill_on_another_position_does_not_attribute_to_the_exit(
    database,
) -> None:
    """Pre-mortem: a broker order id shared across signals can resolve to an
    exit that closed a DIFFERENT position. The fill's own ``positionId`` is
    the last check: a recorded position id that disagrees disproves the
    match, and the fill takes the broker-close path against the real
    opener."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(
        database,
        metadata_extra={"position_id": 9999},
    )
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    assert _signal_execution_rows(database, exit_id) == []
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)


def test_malformed_position_metadata_fails_closed_to_the_broker_close(
    database,
) -> None:
    """Pre-mortem: an exit signal whose ``position_ids`` metadata is
    malformed cannot disprove the order-id match, but a corrupt exit must
    not claim the fill either - attribution fails closed and the deal
    books against the position's real opener."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(
        database,
        metadata_extra={"position_ids": [1, 2]},
    )
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    assert _signal_execution_rows(database, exit_id) == []
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)


def test_a_string_false_exit_only_flag_is_not_an_exit(database) -> None:
    """Pre-mortem: ``exit_only`` can arrive as the string ``"false"`` in JSON
    metadata; the canonical predicate must not count it, so the fill takes
    the broker-close path instead of attributing to a non-exit."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(
        database,
        metadata_extra={"exit_only": "false", "risk_sizing_mode": "sized"},
    )
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    assert _signal_execution_rows(database, exit_id) == []
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)


def test_a_broker_side_close_with_an_sdk_style_client_order_id_still_books(
    database,
) -> None:
    """An order id no signal owns is still a genuine broker-side close: the
    non-UUID clientOrderId changes nothing for it."""

    entry_id = _persist_entry(database, qty=10.0)
    unknown_order_id = 999
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(
        adapter._persist_execution_event(
            _event(
                _sdk_closing_order(order_id=unknown_order_id),
                _close_deal(order_id=unknown_order_id),
            )
        )
    )

    close_rows = _signal_execution_rows(database, broker_close_signal_id(entry_id))
    assert len(close_rows) == 1
    assert _ledger(database) == pytest.approx(0.0)


def test_a_close_fill_during_an_in_flight_submit_is_retained_not_booked(
    database,
) -> None:
    """The fill can reach the listener before ``submit_order`` has the broker
    order id: while the close submit for the position is in flight the event
    is retained for reconciliation, never booked as a broker-side close."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(database, order_id=None)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}

    with pytest.raises(ValueError, match="in flight"):
        asyncio.run(
            adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal()))
        )

    # Nothing was booked while the submit was in flight.
    assert _ledger(database) == pytest.approx(10.0)
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []

    # The submit completes: broker order id persisted, pending mark cleared.
    database.set_live_signal_broker_order_id(exit_id, str(CLOSE_ORDER_ID))
    adapter._pending_close_positions.clear()
    asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    assert len(_signal_execution_rows(database, exit_id)) == 1
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _ledger(database) == pytest.approx(0.0)


def test_an_expired_pending_mark_does_not_hold_a_broker_close(
    database, caplog
) -> None:
    """A pending mark only covers the submit window: once it expires a close
    on the position takes the ordinary broker-close path again - and the
    expiry is logged so the lost retention is operator-visible."""
    import logging


    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})
    adapter._pending_close_positions[POSITION_ID] = {
        "00000000-0000-4000-8000-000000000000": time.monotonic() - 7200.0
    }

    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal())))

    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)
    assert any(
        "pending close mark expired" in record.getMessage() for record in caplog.records
    )


def test_restart_reconcile_of_an_attributed_close_fill_has_no_dedupe_collision(
    database, caplog
) -> None:
    """Regression for the 2026-11-26 ERROR: with the fill owned by the exit
    signal, the per-signal reconcile finds the dedupe key already stored
    under the SAME signal and skips it - no cross-signal collision."""
    import logging


    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(database)
    live_adapter = _adapter(
        database, position_orders={POSITION_ID: [_entry_order(entry_id)]}
    )
    asyncio.run(
        live_adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal()))
    )

    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id)]},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        order_details_deals={CLOSE_ORDER_ID: [_close_deal()]},
    )
    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter.reconcile_executions())

    assert not [
        record
        for record in caplog.records
        if "Dedupe key collision" in record.getMessage()
    ]
    with _db_core.get_session() as session:
        deal_rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.dedupe_key == "ctrader:deal:9001"
            )
        ).all()
    assert len(deal_rows) == 1
    assert deal_rows[0].signal_id == exit_id
    assert _ledger(database) == pytest.approx(0.0)


# ─── pending-mark lifecycle and the deal-list reconcile ───────────────────────
#
# ``submit_order`` marks a position while its ``ClosePositionReq`` is in
# flight; the mark must (a) keep BOTH fill paths - the stream listener and
# the deal-list reconcile - from booking our own close as a broker-side
# close, (b) lift as soon as the submit's outcome is known one way or the
# other, and (c) never spend the listener's retry budget while it lives.


def test_deal_list_reconcile_defers_a_close_while_its_submit_is_pending(
    database,
) -> None:
    """Blocker: the deal-list pass must honour the pending mark too.

    A retained stream fill sets ``_reconciliation_required`` with no backoff,
    so the very next listener loop runs ``reconcile_executions`` - while the
    close submit may still be in flight. Booking the deal there would
    mis-book our own exit exactly like the stream path used to.
    """

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(database, order_id=None)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id)]},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}

    recovered = asyncio.run(adapter.reconcile_executions())

    # Nothing booked, nothing flagged: the deal's window went back on the
    # scan cursor instead.
    assert recovered == 0
    assert _ledger(database) == pytest.approx(10.0)
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _reconciliation_flags(database) == []
    scan_state = database.get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan")
    assert scan_state is not None
    pending = scan_state.get("pending") or []
    assert any(
        int(start) <= T1_MS < int(end) for start, end in pending
    ), f"deferred deal window missing from pending ranges: {pending}"

    # Once the submit's outcome is known (mark lifted), the next pass books
    # the deferred deal through the ordinary broker-close path.
    adapter._pending_close_positions.clear()
    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1


def test_a_close_fill_for_an_entry_owned_order_id_takes_the_broker_close_path(
    database,
) -> None:
    """M2 pin: the broker-order-id fallback only attributes to an *exit*.

    A position-close fill whose order id resolves to a signal the ledger
    does not count as reducing must still take the broker-close path and
    book against the position's real opener - never onto the entry signal,
    where the fill would open quantity instead of closing it.
    """

    # The entry signal owns CLOSE_ORDER_ID: an order id a non-exit signal
    # carries must not claim the close fill.
    entry_id = _persist_entry(database, qty=10.0, order_id=CLOSE_ORDER_ID)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(
        adapter._persist_execution_event(
            _event(_sdk_closing_order(), _close_deal())
        )
    )

    # The fill booked as a broker-side close against the opener's ledger,
    # not as another fill on the entry signal.
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert len(_signal_execution_rows(database, entry_id)) == 1
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def _exit_submit_signal() -> LiveSignal:
    return LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=T1,
        metadata={
            "signal_intent": "exit",
            "exit_only": True,
            "risk_sizing_mode": "exit_only",
            "position_id": POSITION_ID,
        },
    )


def _close_submit_adapter(database, position_orders: dict[int, list[Any]] | None = None):
    """An adapter wired for ``submit_order`` on a ClosePositionReq."""
    adapter = _adapter(
        database,
        position_orders=position_orders or {POSITION_ID: []},
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._position_ids_by_symbol["AAPL"] = (POSITION_ID,)
    _m, _mm = _ctrader_messages()
    adapter._ProtoOAClosePositionReq = _m.ProtoOAClosePositionReq
    adapter._ProtoOAExecutionEvent = _m.ProtoOAExecutionEvent
    return adapter


def test_a_rejected_close_submit_clears_the_pending_mark(database) -> None:
    """M3 pin: a definitive broker refusal created no order, so nothing can
    fill - the pending mark lifts and a later broker-side close on the
    position books normally."""
    from live_runner.base_adapter import BrokerOrderRejectedError

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _close_submit_adapter(
        database, position_orders={POSITION_ID: [_entry_order(entry_id)]}
    )

    async def refuse(request: Any) -> Any:
        raise BrokerOrderRejectedError("Order rejected", error_code="TEST")

    adapter._submit_new_order_request = refuse  # type: ignore[assignment]
    with pytest.raises(BrokerOrderRejectedError):
        asyncio.run(adapter.submit_order(_exit_submit_signal(), qty=10.0))

    assert not adapter._pending_close_position_active(POSITION_ID)
    assert POSITION_ID not in adapter._pending_close_positions

    # A later genuine broker-side close on the position is booked, not
    # retained: the dead submit's mark no longer holds the guard.
    asyncio.run(
        adapter._persist_execution_event(
            _event(_closing_order(), _close_deal())
        )
    )
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)


def test_a_successful_close_submit_clears_the_pending_mark(database) -> None:
    """M5 pin: once the broker order id is persisted the mark has done its
    job - a later genuine broker close on the same position books, it is
    not retained as if a submit were still in flight."""

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _close_submit_adapter(
        database, position_orders={POSITION_ID: [_entry_order(entry_id)]}
    )

    _m, mm = _ctrader_messages()

    async def accept(request: Any) -> Any:
        return _event(
            _closing_order(),
            None,
            execution_type=int(mm.ProtoOAExecutionType.ORDER_ACCEPTED),
        )

    adapter._submit_new_order_request = accept  # type: ignore[assignment]
    order_id = asyncio.run(adapter.submit_order(_exit_submit_signal(), qty=10.0))
    assert order_id == str(CLOSE_ORDER_ID)

    assert not adapter._pending_close_position_active(POSITION_ID)
    assert POSITION_ID not in adapter._pending_close_positions

    # A genuine broker-side close (an order id no signal owns) on the same
    # position takes the ordinary broker-close path.
    broker_close_order_id = 999
    asyncio.run(
        adapter._persist_execution_event(
            _event(
                _closing_order(order_id=broker_close_order_id),
                _close_deal(order_id=broker_close_order_id, deal_id=9002),
            )
        )
    )
    close_rows = _signal_execution_rows(database, broker_close_signal_id(entry_id))
    assert [row.dedupe_key for row in close_rows] == ["ctrader:deal:9002"]
    assert _ledger(database) == pytest.approx(0.0)


def test_a_failed_order_id_persist_rolls_back_the_order_map(
    database, monkeypatch
) -> None:
    """M6 pin: when persisting the broker order id fails, the in-memory
    ownership maps roll back with it - a fill must not resolve to a signal
    whose order id was never durably recorded."""
    import live_runner.ctrader_adapter as adapter_module

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _close_submit_adapter(
        database, position_orders={POSITION_ID: [_entry_order(entry_id)]}
    )

    _m, mm = _ctrader_messages()

    async def accept(request: Any) -> Any:
        return _event(
            _closing_order(),
            None,
            execution_type=int(mm.ProtoOAExecutionType.ORDER_ACCEPTED),
        )

    adapter._submit_new_order_request = accept  # type: ignore[assignment]
    monkeypatch.setattr(
        adapter_module, "set_live_signal_broker_order_id", lambda *a, **k: False
    )

    with pytest.raises(RuntimeError, match="Failed to persist"):
        asyncio.run(adapter.submit_order(_exit_submit_signal(), qty=10.0))

    assert CLOSE_ORDER_ID not in adapter._order_id_to_signal_id
    assert CLOSE_ORDER_ID not in adapter._order_id_to_symbol
    # The pending mark stays: the submit's outcome is unknown, so fills on
    # the position keep being retained until reconciliation recovers the id.
    assert adapter._pending_close_position_active(POSITION_ID)


def test_an_unknown_outcome_close_submit_keeps_the_mark_and_parks_budget_free(
    database,
) -> None:
    """Should-fix: an UNKNOWN submit outcome (transport failure, not a
    refusal) keeps the mark for its TTL - but the retained fill parks in
    ``_unresolved_execution_events`` WITHOUT spending the retry budget, so
    the listener cannot crash-loop for the mark's whole lifetime."""
    from live_runner.ctrader_adapter import _PendingCloseFillRetentionError

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _close_submit_adapter(
        database, position_orders={POSITION_ID: [_entry_order(entry_id)]}
    )

    async def lose_connection(request: Any) -> Any:
        raise RuntimeError("connection lost before the broker answered")

    adapter._submit_new_order_request = lose_connection  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="connection lost"):
        asyncio.run(adapter.submit_order(_exit_submit_signal(), qty=10.0))

    # Unknown outcome: the mark stays (bounded by the TTL).
    assert adapter._pending_close_position_active(POSITION_ID)

    event = _event(_sdk_closing_order(), _close_deal())
    with pytest.raises(_PendingCloseFillRetentionError):
        asyncio.run(adapter._persist_execution_event(event))

    # What listen_executions does with that error: park, budget-free.
    adapter._park_budget_free_fill(event, reason="test")
    assert event in adapter._unresolved_execution_events
    assert id(event) in adapter._budget_free_fill_event_ids
    assert adapter._reconciliation_required is True
    assert id(event) not in adapter._execution_retry_counts

    # A reconciliation pass requeues the parked fill without spending budget.
    async def no_op_reconcile() -> int:
        return 0

    adapter.reconcile_executions = no_op_reconcile  # type: ignore[assignment]
    adapter._reconciliation_retry_at = 0.0
    asyncio.run(adapter._run_pending_reconciliation(2))

    assert adapter._execution_queue.get_nowait() is event
    assert id(event) not in adapter._execution_retry_counts
    assert adapter._budget_free_fill_event_ids == set()
    assert adapter._reconciliation_required is False

    # ``_ack_execution_event`` forgets a parked id as well: the id() is only
    # meaningful while the event is referenced, and a stale entry would
    # budget-free-requeue an unrelated fill that reuses the address.
    adapter._budget_free_fill_event_ids.add(id(event))
    adapter._execution_retry_counts[id(event)] = 1
    adapter._ack_execution_event(event)
    assert id(event) not in adapter._budget_free_fill_event_ids
    assert id(event) not in adapter._execution_retry_counts


@pytest.mark.parametrize(
    "retention_error_name",
    [
        "_PendingCloseFillRetentionError",
        "_PositionOrdersUnreadableRetentionError",
    ],
)
def test_the_listener_parks_a_budget_free_fill_without_spending_budget(
    database, monkeypatch, retention_error_name
) -> None:
    """Should-fix 3 pin: ``listen_executions`` must recognise the budget-free
    retention errors and park the fill budget-free on a paced reconcile - not
    requeue it against ``EXECUTION_RETRY_LIMIT`` (the crash loop the mark's
    TTL, or a flapping broker read, would cause) and not run a full broker
    reconcile on every iteration."""
    from live_runner import ctrader_adapter as module
    from live_runner.ctrader_adapter import (
        _PendingCloseFillRetentionError,
        _PositionOrdersUnreadableRetentionError,
    )

    retention_error = {
        "_PendingCloseFillRetentionError": _PendingCloseFillRetentionError,
        "_PositionOrdersUnreadableRetentionError": (
            _PositionOrdersUnreadableRetentionError
        ),
    }[retention_error_name]

    adapter = _adapter(database)
    adapter._connected = True
    adapter._authenticated = True
    event = _event(_sdk_closing_order(), _close_deal())
    persist_calls = 0
    reconcile_calls = 0

    async def _persist(received: Any) -> None:
        nonlocal persist_calls
        assert received is event
        persist_calls += 1
        raise retention_error(
            "cTrader fill retained for reconciliation."
        )

    async def _reconcile(*, max_signals: int = 200) -> int:
        nonlocal reconcile_calls
        reconcile_calls += 1
        # A parked fill must pace reconciliation, not run it every pass:
        # raising keeps the listener from hot-looping on a broken pacing
        # mutant long enough for the assertions below to observe it.
        raise RuntimeError("reconcile ran while a fill was parked")

    async def _sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(adapter, "_persist_execution_event", _persist)
    monkeypatch.setattr(adapter, "reconcile_executions", _reconcile)
    monkeypatch.setattr(module.asyncio, "sleep", _sleep)
    adapter._execution_queue.put_nowait(event)

    started = time.monotonic()
    # The listener loops forever; the outer timeout cancels it while it
    # waits on the (now empty) execution queue.
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(adapter.listen_executions(), timeout=0.5))

    # Parked once, budget-free: the event is never re-persisted, the retry
    # budget is untouched, and the listener cannot crash-loop for the
    # mark's whole TTL.
    assert persist_calls == 1
    assert event in adapter._unresolved_execution_events
    assert id(event) in adapter._budget_free_fill_event_ids
    assert adapter._execution_retry_counts == {}
    # Paced: the next reconcile is ~30 s out, so parking does not turn the
    # listener into one full broker reconcile per iteration.
    assert reconcile_calls == 0
    assert adapter._reconciliation_required is True
    assert (
        module._BUDGET_FREE_FILL_RECONCILE_SECONDS - 1.0
        < adapter._reconciliation_retry_at - started
        <= module._BUDGET_FREE_FILL_RECONCILE_SECONDS + 1.0
    )


def test_clearing_the_last_pending_mark_expedites_parked_fill_reconciliation(
    database,
) -> None:
    """A9 pin: when the last pending mark lifts while fills are parked, the
    next reconcile is expedited (``_reconciliation_retry_at = 0``) instead of
    waiting out the paced interval."""
    exit_id = _persist_exit_signal(
        database, order_id=None, metadata_extra={"position_id": POSITION_ID}
    )
    adapter = _adapter(database)
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}
    event = _event(_sdk_closing_order(), _close_deal())
    adapter._unresolved_execution_events.append(event)
    adapter._budget_free_fill_event_ids.add(id(event))
    adapter._reconciliation_required = True
    adapter._reconciliation_retry_at = time.monotonic() + 30.0

    adapter._clear_pending_close_mark(POSITION_ID, exit_id)

    assert POSITION_ID not in adapter._pending_close_positions
    assert adapter._reconciliation_retry_at == 0.0
    assert adapter._reconciliation_required is True


def test_reconciliation_prunes_ids_of_parked_events_that_left_the_deque(
    database,
) -> None:
    """A17 pin: ``_budget_free_fill_event_ids`` must only name events still
    in ``_unresolved_execution_events`` - a stale id would budget-free-requeue
    an unrelated fill that later reuses the address."""
    adapter = _adapter(database)
    parked = object()
    stuck = object()
    # One free queue slot: the parked fill requeues into it, the ordinary
    # retained fill finds the queue full and stays in the deque.
    adapter._execution_queue = asyncio.Queue(maxsize=2)
    adapter._execution_queue.put_nowait(object())
    adapter._unresolved_execution_events.extend([parked, stuck])
    adapter._budget_free_fill_event_ids.add(id(parked))
    adapter._reconciliation_required = True
    adapter._reconciliation_retry_at = 0.0

    async def no_op_reconcile() -> int:
        return 0

    adapter.reconcile_executions = no_op_reconcile  # type: ignore[assignment]
    asyncio.run(adapter._run_pending_reconciliation(2))

    assert list(adapter._unresolved_execution_events) == [stuck]
    assert id(parked) not in adapter._budget_free_fill_event_ids
    assert adapter._reconciliation_required is True


def test_a_recovered_close_order_id_clears_the_pending_mark(database) -> None:
    """Should-fix: when reconciliation recovers and persists the close's
    broker order id, the pending mark lifts - parked fills can attribute as
    soon as the order id is known instead of waiting out the TTL."""
    exit_id = _persist_exit_signal(
        database, order_id=None, metadata_extra={"position_id": POSITION_ID}
    )
    adapter = _adapter(database)
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}

    async def recovered_order_id(*_args: Any, **_kwargs: Any) -> str:
        return str(CLOSE_ORDER_ID)

    adapter._recover_broker_order_id = recovered_order_id  # type: ignore[assignment]
    recovered = asyncio.run(adapter._recover_and_persist_broker_order_id(exit_id))

    assert recovered == str(CLOSE_ORDER_ID)
    assert POSITION_ID not in adapter._pending_close_positions
    assert adapter._order_id_to_signal_id[CLOSE_ORDER_ID] == exit_id
    assert database.get_live_signal_broker_order_id(exit_id) == str(CLOSE_ORDER_ID)


def test_a_recovered_persisted_signal_order_id_clears_the_pending_mark(
    database,
) -> None:
    """Same lift on the duplicate-signal recovery path."""
    exit_id = _persist_exit_signal(
        database, order_id=None, metadata_extra={"position_id": POSITION_ID}
    )
    adapter = _adapter(database)
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}

    async def recovered_order_id(*_args: Any, **_kwargs: Any) -> str:
        return str(CLOSE_ORDER_ID)

    adapter._recover_broker_order_id = recovered_order_id  # type: ignore[assignment]
    recovered = asyncio.run(
        adapter._recover_persisted_signal_order_id(
            exit_id,
            signal_timestamp=T1,
            unrecovered_error="unrecovered",
            unpersisted_error="unpersisted",
        )
    )

    assert recovered == str(CLOSE_ORDER_ID)
    assert POSITION_ID not in adapter._pending_close_positions


def test_a_duplicate_signal_with_persisted_order_id_clears_the_pending_mark(
    database,
) -> None:
    """Pre-mortem: the duplicate early-return must lift the mark too - the
    close's broker order id is already known, so a genuine broker-side close
    on the position must not stay parked until the TTL."""
    exit_id = _persist_exit_signal(
        database,
        order_id=CLOSE_ORDER_ID,
        metadata_extra={"position_id": POSITION_ID},
    )
    adapter = _adapter(database)
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}

    recovered = asyncio.run(adapter._recover_duplicate_signal_order_id(exit_id))

    assert recovered == str(CLOSE_ORDER_ID)
    assert POSITION_ID not in adapter._pending_close_positions
    assert adapter._order_id_to_signal_id[CLOSE_ORDER_ID] == exit_id


def test_an_exit_only_signal_without_risk_sizing_mode_still_lifts_the_mark(
    database,
) -> None:
    """Pre-mortem: ``_persisted_exit_position_id`` must use the ledger's exit
    predicate, not only ``risk_sizing_mode=exit_only`` - an ``exit_only``
    signal with different sizing metadata is still a close the ledger
    counts, so its pending mark must lift on order-id recovery."""
    exit_id = _persist_exit_signal(
        database,
        order_id=CLOSE_ORDER_ID,
        metadata_extra={
            "risk_sizing_mode": "sized",
            "position_id": POSITION_ID,
        },
    )
    adapter = _adapter(database)
    adapter._pending_close_positions[POSITION_ID] = {exit_id: time.monotonic()}

    recovered = asyncio.run(adapter._recover_duplicate_signal_order_id(exit_id))

    assert recovered == str(CLOSE_ORDER_ID)
    assert POSITION_ID not in adapter._pending_close_positions


def test_deal_list_reconcile_flags_an_ambiguous_broker_order_id(
    database,
) -> None:
    """Pre-mortem BLOCK: ``broker_order_id`` is indexed, not unique - two
    signals on the account can share one. The deal may be ours or a
    broker-side close, so the pass must flag it for an operator rather than
    book it against the wrong ledger side (or silently skip it as "ours")."""
    entry_id = _persist_entry(database, qty=10.0)
    first_exit = _persist_exit_signal(
        database,
        order_id=CLOSE_ORDER_ID,
        metadata_extra={"position_id": POSITION_ID},
    )
    second_exit = _persist_exit_signal(
        database,
        order_id=CLOSE_ORDER_ID,
        metadata_extra={"position_id": POSITION_ID},
    )
    assert first_exit != second_exit
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id)]},
        deal_list=[_close_deal()],
    )

    asyncio.run(adapter.reconcile_executions())

    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "ambiguous_broker_order_id"
    # The close was NOT booked: the entry stays open on the ledger.
    assert _ledger(database) == pytest.approx(10.0)


# ─── the reconciliation backfill ──────────────────────────────────────────────────────────────


def _reconcilable_adapter(database, **kwargs) -> CTraderLiveAdapter:
    adapter = _adapter(database, **kwargs)
    adapter._client = object()
    adapter._authenticated = True
    return adapter


def _deal_list_requests(adapter: CTraderLiveAdapter) -> list[Any]:
    m, _mm = _ctrader_messages()
    return [r for r in adapter._test_requests if isinstance(r, m.ProtoOADealListReq)]


def _order_list_requests(adapter: CTraderLiveAdapter) -> list[Any]:
    m, _mm = _ctrader_messages()
    return [
        r
        for r in adapter._test_requests
        if isinstance(r, m.ProtoOAOrderListByPositionIdReq)
    ]


def _deal_windows(adapter: CTraderLiveAdapter) -> list[tuple[int, int]]:
    return [
        (int(r.fromTimestamp), int(r.toTimestamp)) for r in _deal_list_requests(adapter)
    ]


def test_reconcile_backfills_a_position_close_missed_while_down(database) -> None:
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered >= 1
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_books_a_close_older_than_the_flat_week_window(database) -> None:
    """The 2026-11-24 soak regression: a position closed at the broker while
    the daemon was down for weeks kept its ledger quantity forever, because
    the deal-list pass only scanned the last 7 days. The scan now pages back
    to the oldest persisted signal's timestamp."""
    signal_id = _persist_entry(database, qty=10.0)
    # The entry signal is timestamped T0 (months before "now"); the close deal
    # sits one hour later - far outside any 7-day window ending today.
    old_close = _close_deal(deal_id=9001, timestamp_ms=T0_MS + 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[old_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered >= 1
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_books_a_recent_close_when_an_older_window_fails(database) -> None:
    """Newest-first coverage: a failed OLD window must not drop the recent
    close the old forward scan would have reached only after paging from the
    floor (#415 B1)."""
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    recent_close = _close_deal(
        deal_id=9100,
        timestamp_ms=now_ms - (24 * 60 * 60 * 1000),
    )
    cutoff_ms = now_ms - (30 * 24 * 60 * 60 * 1000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[recent_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_fail_predicate=lambda from_ms, _to_ms: from_ms < cutoff_ms,
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered >= 1
    assert _ledger(database) == pytest.approx(0.0)
    first_window = _deal_windows(adapter)[0]
    assert first_window[0] >= cutoff_ms


def test_reconcile_scans_back_only_to_the_oldest_open_exposure(database) -> None:
    """Flat history is not open exposure: an old closed signal must not drag
    the scan floor back months when the only live lot is newer (#415 B5)."""

    # The scan floor only reaches past the flat 7-day window when the open
    # lot itself is older than that, so the closed pair sits at ~60d and the
    # surviving lot at ~30d.
    old_at = datetime.now(timezone.utc) - timedelta(days=60)
    open_timestamp = datetime.now(timezone.utc) - timedelta(days=30)
    old_signal = LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=old_at,
        metadata={"broker_order_id": str(ENTRY_ORDER_ID)},
    )
    old_signal_id, created = save_live_signal(old_signal)
    assert created
    assert save_live_execution(
        LiveExecution(
            signal_id=UUID(old_signal_id),
            actual_price=100.0,
            actual_price_observed="observed",
            filled_qty=10.0,
            commission=0.0,
            timestamp=old_at,
            broker_order_id=str(ENTRY_ORDER_ID),
            dedupe_key=f"ctrader:test:entry:{old_signal_id}",
        )
    )
    old_exit = LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=old_at + timedelta(hours=1),
        metadata={
            "broker_order_id": str(ENTRY_ORDER_ID + 1),
            "risk_sizing_mode": "exit_only",
        },
    )
    old_exit_id, created = save_live_signal(old_exit)
    assert created
    assert save_live_execution(
        LiveExecution(
            signal_id=UUID(old_exit_id),
            actual_price=95.0,
            actual_price_observed="observed",
            filled_qty=10.0,
            commission=0.0,
            timestamp=old_exit.timestamp,
            broker_order_id=str(ENTRY_ORDER_ID + 1),
            dedupe_key=f"ctrader:test:exit:{old_exit_id}",
        )
    )

    open_signal = LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=open_timestamp,
        metadata={"broker_order_id": str(ENTRY_ORDER_ID + 10)},
    )
    open_signal_id, created = save_live_signal(open_signal)
    assert created
    assert save_live_execution(
        LiveExecution(
            signal_id=UUID(open_signal_id),
            actual_price=100.0,
            actual_price_observed="observed",
            filled_qty=10.0,
            commission=0.0,
            timestamp=open_timestamp,
            broker_order_id=str(ENTRY_ORDER_ID + 10),
            dedupe_key=f"ctrader:test:entry:{open_signal_id}",
        )
    )
    adapter = _reconcilable_adapter(database, deal_list=[])

    asyncio.run(adapter.reconcile_executions())

    expected_floor_ms = int(open_timestamp.timestamp() * 1000) - (
        BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
    )
    windows = _deal_windows(adapter)
    assert windows
    assert min(from_ms for from_ms, _to_ms in windows) == expected_floor_ms
    # The floor tracks the surviving lot, not the closed pair's older era.
    assert expected_floor_ms > int(old_at.timestamp() * 1000)


def test_reconcile_caps_deal_list_requests_when_has_more_persists(
    database, caplog
) -> None:
    """A pathological ``hasMore`` account must not turn one pass into
    thousands of deal-list requests (#415 B2)."""
    import logging

    # A ~300-day-old open lot puts the scan floor far enough back that the
    # request budget is genuinely exhausted within one pass.
    signal_id = _persist_entry(
        database, qty=10.0, at=T0 - timedelta(days=300)
    )
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_has_more=lambda _from_ms, _to_ms: True,
    )

    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter.reconcile_executions())

    deal_requests = _deal_list_requests(adapter)
    assert len(deal_requests) == BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS
    has_more_warnings = [
        record for record in caplog.records if "hasMore" in record.getMessage()
    ]
    assert len(has_more_warnings) == 1
    assert "uncovered" in has_more_warnings[0].getMessage()


def test_reconcile_processes_gathered_deals_when_a_window_times_out(database) -> None:
    """A Twisted/asyncio timeout is a per-window failure, not a reason to
    discard every newer window already gathered (#415 should-fix 6)."""
    signal_id = _persist_entry(database, qty=10.0)
    recent_close = _close_deal(
        deal_id=9400,
        timestamp_ms=int(datetime.now(timezone.utc).timestamp() * 1000)
        - (24 * 60 * 60 * 1000),
    )
    cutoff_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - (
        30 * 24 * 60 * 60 * 1000
    )
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[recent_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_fail_predicate=lambda from_ms, _to_ms: (
            TimeoutError("deal list timed out") if from_ms < cutoff_ms else None
        ),
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered >= 1
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_does_not_reflag_a_resolved_close_after_restart(database) -> None:
    """The durable flag set survives a new adapter on the same DB: an
    unattributable close older than the old 7-day window must not be flagged
    (and re-break a resolution) on every process start (#415 B3). The set
    suppresses re-FLAGGING only - the booking attempt is still retried, so
    the order list IS read again; it just must not write a second flag."""

    _persist_entry(database, qty=10.0)
    old_close = _close_deal(deal_id=9501, timestamp_ms=T0_MS + 3_600_000)
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[old_close],
    )
    asyncio.run(first.reconcile_executions())
    assert len(_reconciliation_flags(database)) == 1

    resolve_ledger_reconciliation_flag(
        account_id=ACCOUNT,
        symbol="AAPL",
        actor="operator",
        note="reconciled by hand",
    )
    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[old_close],
    )
    asyncio.run(second.reconcile_executions())

    assert len(_reconciliation_flags(database)) == 1
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == []
    # The retry happened (the flagged deal's window was re-scanned) but the
    # durable flag set kept it from writing a second audit row.
    assert _order_list_requests(second)


def test_reconcile_skips_an_already_booked_close_before_broker_reads(database) -> None:
    """Deal-id dedupe runs before position-order/order-detail reads: a close
    the ledger already booked costs no extra broker requests on reconnect
    (#415 B4)."""
    signal_id = _persist_entry(database, qty=10.0)
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[_close_deal(deal_id=9601)],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(first.reconcile_executions())
    assert _ledger(database) == pytest.approx(0.0)

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[_close_deal(deal_id=9601)],
        order_details={},
    )
    asyncio.run(second.reconcile_executions())

    assert _order_list_requests(second) == []
    assert _reconciliation_flags(database) == []
    assert _ledger(database) == pytest.approx(0.0)


def test_fetch_broker_close_window_halves_has_more_and_keeps_second_half(
    database,
) -> None:
    """The ``hasMore`` recursion must actually fetch both halves: a close in
    the newer half of a truncated window is still booked (#415 should-fix 8)."""
    start_ms = 1_700_000_000_000
    end_ms = start_ms + (7 * 24 * 60 * 60 * 1000)
    mid_ms = start_ms + (end_ms - start_ms) // 2
    first_half_deal = _close_deal(
        deal_id=9701, timestamp_ms=start_ms + (end_ms - start_ms) // 4
    )
    second_half_deal = _close_deal(
        deal_id=9702, timestamp_ms=mid_ms + (end_ms - mid_ms) // 2
    )
    adapter = _adapter(
        database,
        deal_list=[first_half_deal, second_half_deal],
        deal_list_has_more=lambda from_ms, to_ms: (from_ms, to_ms)
        == (start_ms, end_ms),
    )
    budget = {
        "remaining": 10,
        "last_request_at": 0.0,
        "exhausted": False,
        "truncated_ranges": [],
        "failed_ranges": [],
    }

    deals = asyncio.run(
        adapter._fetch_broker_close_deal_window(start_ms, end_ms, budget=budget)
    )

    assert deals is not None
    assert {deal.dealId for deal in deals} == {9701, 9702}
    assert len(_deal_list_requests(adapter)) == 3


def test_reconcile_processes_a_timestamp_less_deal_once_per_pass(database) -> None:
    """Boundary/duplicate deals returned by every window are processed once:
    ``seen_deal_ids`` is the only guard that runs before broker reads (#415
    should-fix 8)."""
    _persist_entry(database, qty=10.0)
    deal = _close_deal(deal_id=9801)
    deal.executionTimestamp = 0
    deal.utcLastUpdateTimestamp = 0
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[deal],
    )
    # An undated deal cannot be placed in any ``[from, to)`` window, so the
    # broker surfaces it on every window's page - the dedupe guard is the
    # only thing keeping it to one booking.
    inner_send = adapter._send_request_with_refresh_retry
    deal_list_req = _ctrader_messages()[0].ProtoOADealListReq

    async def undated_deal_on_every_window(request: Any, **kwargs: Any) -> Any:
        response = await inner_send(request, **kwargs)
        if isinstance(request, deal_list_req):
            response.deal.add().CopyFrom(deal)
        return response

    adapter._send_request_with_refresh_retry = undated_deal_on_every_window  # type: ignore[assignment]
    calls = 0
    original = adapter._reconcile_position_close_deal

    async def counting(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        return await original(*args, **kwargs)

    adapter._reconcile_position_close_deal = counting  # type: ignore[assignment]
    asyncio.run(adapter.reconcile_executions())

    assert calls == 1
    assert len(_reconciliation_flags(database)) == 1


def test_reconcile_without_open_exposure_keeps_the_recent_window_floor(
    database,
) -> None:
    """``not_before_ms=None`` still means the old flat 7-day floor, not an
    unbounded scan (#415 should-fix 8)."""
    adapter = _reconcilable_adapter(database, deal_list=[])
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    asyncio.run(adapter.reconcile_executions())

    windows = _deal_windows(adapter)
    assert len(windows) == 1
    assert windows[0][1] - windows[0][0] <= BROKER_CLOSE_RECONCILE_WINDOW_MS
    assert windows[0][0] >= now_ms - BROKER_CLOSE_RECONCILE_WINDOW_MS - 60_000


def test_reconcile_position_order_lookup_uses_the_open_exposure_window(
    database,
) -> None:
    """``OrderListByPositionId`` gets an explicit window reaching the opening
    signal, so a ~60-day-old opener is not missed by a default recent lookup
    (#415 should-fix 7)."""
    signal_id = _persist_entry(database, qty=10.0)
    old_close = _close_deal(deal_id=9901, timestamp_ms=T0_MS + 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[old_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )

    asyncio.run(adapter.reconcile_executions())

    order_requests = _order_list_requests(adapter)
    assert order_requests
    request = order_requests[0]
    assert int(request.fromTimestamp) == T0_MS - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
    assert int(request.toTimestamp) > T0_MS


def test_reconcile_close_beyond_max_lookback_is_not_booked(database, caplog) -> None:
    """The paged scan is still bounded: a signal (and so any position it
    opened) older than ``BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS`` is outside
    the pass, and the truncation is logged rather than silent."""
    import logging

    ancient = T0.timestamp() - (401 * 24 * 60 * 60)
    signal = LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.fromtimestamp(ancient, tz=timezone.utc),
        metadata={"broker_order_id": str(ENTRY_ORDER_ID)},
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    assert database.save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=100.0,
            actual_price_observed="observed",
            filled_qty=10.0,
            commission=0.0,
            timestamp=signal.timestamp,
            broker_order_id=str(ENTRY_ORDER_ID),
            dedupe_key=f"ctrader:test:entry:{signal_id}",
        )
    )
    ancient_close = _close_deal(
        deal_id=9001, timestamp_ms=int(ancient * 1000) + 3_600_000
    )
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[ancient_close],
    )

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)
    assert any("maximum lookback" in record.getMessage() for record in caplog.records)
    windows = _deal_windows(adapter)
    assert windows
    oldest_from_ms = min(from_ms for from_ms, _to_ms in windows)
    assert oldest_from_ms >= now_ms - BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS - 60_000
    ancient_close_ms = int(ancient * 1000) + 3_600_000
    assert all(
        not (from_ms <= ancient_close_ms < to_ms) for from_ms, to_ms in windows
    )


def test_reconcile_skips_a_close_our_own_exit_order_made(database) -> None:
    """A deal whose order id is a persisted signal's broker order is ours:
    the per-signal reconcile books it, the broker-close pass must not."""

    _persist_entry(database, qty=10.0)
    exit_signal = LiveSignal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=T1,
        metadata={"broker_order_id": str(CLOSE_ORDER_ID)},
    )
    exit_signal_id, _ = save_live_signal(exit_signal)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )

    asyncio.run(adapter.reconcile_executions())

    # The per-signal pass books the exit order's own fill (its OrderDetails
    # page carries the deal, as the real broker reports it); the broker-close
    # pass must not book it a second time as a synthetic close.
    assert _reconciliation_flags(database) == []
    entry_id = _entry_row_id(database)
    with _db_core.get_session() as session:
        close_rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == broker_close_signal_id(entry_id)
            )
        ).all()
    assert close_rows == []
    exit_rows = _signal_execution_rows(database, exit_signal_id)
    assert [row.dedupe_key for row in exit_rows] == ["ctrader:deal:9001"]
    assert _ledger(database) == pytest.approx(0.0)


def _entry_row_id(database) -> str:

    with _db_core.get_session() as session:
        row = session.exec(
            select(LiveSignalModel).where(LiveSignalModel.action == "buy")
        ).first()
    return str(row.id)


def test_reconcile_flags_an_unattributable_close_once_per_pass(database) -> None:
    _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[_close_deal()],
    )

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)
    assert _reconciliation_flags(database)[0]["detail"]["cause"] == "no_opening_order"


def test_reconcile_flags_each_unattributable_deal_only_once(database) -> None:
    """The reconcile pass runs on every connect and every pending retry: one
    audit row and one alert per deal, not one per pass (#144 review)."""
    _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: []},
        deal_list=[_close_deal(deal_id=9001), _close_deal(deal_id=9002, order_id=778)],
    )

    for _ in range(3):
        asyncio.run(adapter.reconcile_executions())

    flags = _reconciliation_flags(database)
    assert sorted(flag["detail"]["deal_id"] for flag in flags) == [9001, 9002]


def test_a_closing_order_on_the_position_is_never_an_opener(database) -> None:
    """``closingOrder`` marks the reduce side: it must not count as a second
    opening signal, or every scaled position would read ambiguous (#144)."""
    first = _persist_entry(database, qty=10.0)
    second = _persist_entry(database, qty=5.0, order_id=556)
    closer = _entry_order(second, order_id=557)
    closer.closingOrder = True
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(first), closer]},
    )

    asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    assert _ledger(database) == pytest.approx(5.0)
    assert _reconciliation_flags(database) == []


def test_reconcile_ignores_a_deal_that_is_not_filled(database) -> None:
    """Only FILLED/PARTIALLY_FILLED deals carry volume worth booking (#144)."""
    signal_id = _persist_entry(database, qty=10.0)
    deal = _close_deal()
    deal.dealStatus = _ctrader_messages()[1].ProtoOADealStatus.REJECTED
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal],
    )

    assert asyncio.run(adapter.reconcile_executions()) == 0

    assert _ledger(database) == pytest.approx(10.0)
    assert _reconciliation_flags(database) == []


def test_reconcile_warns_when_the_deal_list_reports_more_rows(database, caplog) -> None:
    """``maxRows`` truncates silently at the broker: a busy account's older
    closes are missed, so the truncation has to be loud (#144 review)."""
    import logging

    signal_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[_close_deal()],
        deal_list_has_more=True,
    )

    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter.reconcile_executions())

    assert any("hasMore" in record.getMessage() for record in caplog.records)


def test_a_close_naming_another_accounts_signal_is_flagged_not_booked(database) -> None:
    """``clientOrderId`` is a bare UUID: it only counts when the signal it names
    lives on THIS account, or a close would reduce another ledger (#144)."""
    foreign_account = "ctrader-account-other"
    foreign_dep = "55555555-5555-4555-8555-eeeeeeeeeeee"
    seed_live_deployments(database, [foreign_dep], account_id=foreign_account)
    foreign_signal = _persist_entry(
        database, deployment_id=foreign_dep, qty=10.0, order_id=999
    )
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(foreign_signal, order_id=999)]},
    )

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    assert _reconciliation_flags(database)[0]["detail"]["cause"] == "no_opening_order"
    assert _ledger(database) == pytest.approx(0.0)
    assert _ledger(database, foreign_dep) == pytest.approx(10.0)


def test_a_refused_close_on_a_fresh_dedupe_key_is_flagged_and_retained(database) -> None:
    """``record_live_broker_side_close_fill`` returns 0.0 for a refusal exactly
    like a duplicate; only a stored dedupe key makes it "handled" (#144)."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    order = _closing_order()
    order.tradeData.tradeSide = 1  # BUY extends the long the parent opened: refused as a close
    deal = _close_deal()
    deal.tradeSide = 1

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(_event(order, deal)))

    assert _ledger(database) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "record_refused"


def test_one_deal_reaching_both_fill_paths_is_booked_once(database) -> None:
    """The stream's normal path and the broker-close path must share ONE dedupe
    key per deal: ``ctrader:deal:{dealId}``, the key ``_build_dedupe_key``
    already derives (#144). A deal booked as a broker close and then resolved
    to a signal (the exit's broker order id persisted after a crash) is a skip,
    never a second row."""

    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})

    # First the broker-close path books the deal (its order names no signal yet).
    asyncio.run(
        adapter._persist_execution_event(
            _event(_closing_order(order_id=999), _close_deal(deal_id=9001, order_id=999))
        )
    )
    assert _ledger(database) == pytest.approx(0.0)

    # Then the same deal arrives resolved to the entry signal itself.
    asyncio.run(
        adapter._persist_execution_event(
            _event(_entry_order(signal_id), _close_deal(deal_id=9001, order_id=ENTRY_ORDER_ID))
        )
    )

    with _db_core.get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.dedupe_key == "ctrader:deal:9001"
            )
        ).all()
    assert len(rows) == 1
    # 10 entry - 10 broker close; the re-resolved deal added nothing.
    assert _ledger(database) == pytest.approx(0.0)


# ─── #519: an SL/TP close order that echoes the entry's clientOrderId ─────────────────────────
#
# On the live accounts a broker-side SL/TP close does not arrive unnamed: the
# close order the broker generates carries the ENTRY order's ``clientOrderId``
# (or an order id that resolves to the entry signal), so the fill resolves to
# the entry signal and the order's cumulative cap then swallows it as a
# "duplicate, or beyond the broker cumulative so far". The close only lands at
# the next reconnect through ``_reconcile_position_close_deal`` - hours of
# ``position_qty_mismatch`` and Sentry noise in between. A deal that closes
# position volume may be booked as an ordinary fill ONLY by an exit-only
# signal; anything else takes the broker-close path, which resolves the
# position's real opener and books the same synthetic close signal the
# reconnect path would.


def _sltp_closing_order(
    entry_signal_id: str, *, order_id: int = CLOSE_ORDER_ID, volume: float = 10.0
) -> Any:
    """The SL/TP-triggered close order as cTrader reports it on the wire.

    ``closingOrder`` plus the deal's ``closePositionDetail`` mark it a
    position close, and its ``clientOrderId`` echoes the ENTRY order's - the
    #519 attribution trap.
    """
    order = _closing_order(order_id=order_id, volume=volume)
    order.orderType = 4  # STOP_LOSS_TAKE_PROFIT
    order.clientOrderId = str(entry_signal_id)
    return order


def test_a_stop_loss_close_echoing_the_entry_client_order_id_books_live(
    database,
) -> None:
    """#519: the SL/TP close order carries the entry's clientOrderId, so the
    fill resolves to the ENTRY signal - and the cumulative cap then swallows
    it. The position-close check must run before that booking: the close is
    booked live against the parent's synthetic close signal, not skipped."""

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id), _protection_order()]},
    )

    asyncio.run(
        adapter._persist_execution_event(
            _event(_sltp_closing_order(entry_id), _close_deal())
        )
    )

    assert _ledger(database) == pytest.approx(0.0)
    close_rows = _signal_execution_rows(database, broker_close_signal_id(entry_id))
    assert [row.dedupe_key for row in close_rows] == ["ctrader:deal:9001"]
    # The entry signal keeps only its own fill: the close never touched it.
    assert len(_signal_execution_rows(database, entry_id)) == 1
    assert _reconciliation_flags(database) == []


def test_a_reconnect_reconcile_does_not_double_book_the_stream_close(
    database,
) -> None:
    """#519 idempotency: the stream books the SL/TP close live; the reconnect
    deal-list pass must see the same ``ctrader:deal:{dealId}`` key and skip -
    the two paths share one identity, so no second row and no re-flag."""

    entry_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    deal = _close_deal(timestamp_ms=now_ms)
    stream_adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id), _protection_order()]},
    )
    asyncio.run(
        stream_adapter._persist_execution_event(
            _event(_sltp_closing_order(entry_id), deal)
        )
    )
    assert _ledger(database) == pytest.approx(0.0)

    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id)]},
        deal_list=[deal],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(adapter.reconcile_executions())

    with _db_core.get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.dedupe_key == "ctrader:deal:9001"
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].signal_id == broker_close_signal_id(entry_id)
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_an_own_exit_close_still_attributes_when_the_order_echoes_an_entry_id(
    database,
) -> None:
    """#519 must not break #441: when the close order's broker order id is
    owned by an exit signal, the fill lands on that exit even though the
    order echoes the ENTRY's clientOrderId - the entry signal a position
    close resolves to is never a fill target, and the exit-order-id fallback
    still runs before the broker-close path."""

    entry_id = _persist_entry(database, qty=10.0)
    exit_id = _persist_exit_signal(database)  # owns CLOSE_ORDER_ID
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(
        adapter._persist_execution_event(
            _event(_sltp_closing_order(entry_id), _close_deal())
        )
    )

    exit_rows = _signal_execution_rows(database, exit_id)
    assert len(exit_rows) == 1
    assert exit_rows[0].dedupe_key == "ctrader:deal:9001"
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_a_partial_stop_loss_close_books_only_the_closed_slice(database) -> None:
    """A partial SL/TP fill on the echoed-clientOrderId close order books
    just its slice against the parent's close signal - capped by the closing
    order's own cumulative - and the remainder stays open in the ledger."""

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id), _protection_order()]},
    )

    # First slice: 4 of 10 closed; the closing order's executedVolume is 4.
    asyncio.run(
        adapter._persist_execution_event(
            _event(
                _sltp_closing_order(entry_id, volume=4.0),
                _close_deal(deal_id=9001, volume=4.0),
            )
        )
    )
    assert _ledger(database) == pytest.approx(6.0)

    # Second slice: the order's cumulative is now 10, the deal adds 6.
    asyncio.run(
        adapter._persist_execution_event(
            _event(
                _sltp_closing_order(entry_id, volume=10.0),
                _close_deal(deal_id=9002, order_id=CLOSE_ORDER_ID, volume=6.0),
            )
        )
    )

    assert _ledger(database) == pytest.approx(0.0)
    close_rows = _signal_execution_rows(database, broker_close_signal_id(entry_id))
    assert [row.dedupe_key for row in close_rows] == [
        "ctrader:deal:9001",
        "ctrader:deal:9002",
    ]
    assert _reconciliation_flags(database) == []


# ─── #519 review: order identity, account ownership, both arrival orders ──────────────────────


def test_a_netted_book_entry_fill_carrying_close_detail_books_to_the_entry(
    database,
) -> None:
    """Review B2: on a NETTED book our own entry in the opposite direction
    reduces the open position, so its deal legitimately carries
    ``closePositionDetail``. Order identity - not the close marker - decides
    ownership: the fill's order id IS the entry's own broker order id, so it
    books on the entry signal. Rerouting it to the broker-close path would
    book deployment B's entry fill as a synthetic close of deployment A's
    parent and leave B's entry looking unfilled. (The SL/TP echo - a
    DIFFERENT order id - still takes the broker-close path:
    ``test_a_stop_loss_close_echoing_the_entry_client_order_id_books_live``.)
    """

    entry_id = _persist_entry(database, qty=10.0)
    # Deployment B's opposite-direction entry on the same netted book.
    other_id = _persist_entry(
        database, deployment_id=DEP_OTHER, action="sell", qty=4.0, order_id=556
    )
    adapter = _adapter(database)

    order = _entry_order(other_id, order_id=556)
    order.positionId = POSITION_ID
    deal = _close_deal(order_id=556, volume=4.0, deal_id=9101)

    asyncio.run(adapter._persist_execution_event(_event(order, deal)))

    rows = _signal_execution_rows(database, other_id)
    assert [row.dedupe_key for row in rows] == [
        f"ctrader:test:entry:{other_id}",
        "ctrader:deal:9101",
    ]
    # No synthetic broker-close row was created for either deployment.
    assert _signal_execution_rows(database, broker_close_signal_id(other_id)) == []
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _ledger(database) == pytest.approx(10.0)
    assert _ledger(database, DEP_OTHER) == pytest.approx(-8.0)
    assert _reconciliation_flags(database) == []


def test_position_close_order_identity_checks_map_then_persisted_id(
    database,
) -> None:
    """The identity check behind B2: the in-memory submit map wins, then the
    persisted ``broker_order_id`` - and a persisted match only counts for a
    signal on THIS account, since broker order ids are per-account
    sequences. ``False`` means proven mismatch only; every unverifiable
    case keeps the resolved signal."""
    entry_id = _persist_entry(database, qty=10.0)  # persisted broker_order_id "555"
    adapter = _adapter(database)
    signal_uuid = UUID(entry_id)

    # The in-memory map proves ownership for this session's submits even
    # when the persisted id differs - and the comparison is UUID-canonical,
    # so a casing drift in the stored id cannot reroute our own fill.
    adapter._order_id_to_signal_id[999] = entry_id
    adapter._order_id_to_signal_id[997] = entry_id.upper()
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(signal_uuid, order_id=999)
        )
        is True
    )
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(signal_uuid, order_id=997)
        )
        is True
    )
    # The persisted broker_order_id proves it once the map is empty (restart).
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(
                signal_uuid, order_id=ENTRY_ORDER_ID
            )
        )
        is True
    )
    # An order id the persisted id disproves is a proven mismatch.
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(signal_uuid, order_id=777)
        )
        is False
    )
    # No broker order id to compare at all is not proof either way: the
    # signal keeps the fill, exactly as before this check existed.
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(signal_uuid, order_id=None)
        )
        is True
    )
    # An order id mapped to a DIFFERENT signal is not this signal's fill.
    adapter._order_id_to_signal_id[778] = "00000000-0000-4000-8000-000000000000"
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(signal_uuid, order_id=778)
        )
        is False
    )
    # A non-UUID value in the map cannot be compared at all - not proof of
    # mismatch, so the signal keeps the fill.
    adapter._order_id_to_signal_id[779] = "not-a-uuid"
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(signal_uuid, order_id=779)
        )
        is True
    )
    # A persisted id match on ANOTHER account's signal is not proof either.
    foreign_dep = "55555555-5555-4555-8555-eeeeeeeeeeee"
    seed_live_deployments(database, [foreign_dep], account_id="ctrader-account-other")
    foreign_id = _persist_entry(database, deployment_id=foreign_dep, order_id=777)
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(UUID(foreign_id), order_id=777)
        )
        is False
    )


def test_position_close_order_identity_without_a_persisted_id_still_owns(
    database,
) -> None:
    """The crash window: a signal whose ``broker_order_id`` was never
    persisted (submit ack landed, persist did not) can neither prove nor
    disprove that the fill's order id is its own. That is not a mismatch -
    the resolved signal keeps the fill, the same behaviour as before the
    order-identity check existed."""
    entry_id = _persist_entry(database, qty=10.0, order_id=None)
    adapter = _adapter(database)
    signal_uuid = UUID(entry_id)

    # In-memory map miss + no persisted id -> owns, not disproven.
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(
                signal_uuid, order_id=ENTRY_ORDER_ID
            )
        )
        is True
    )
    # The map still proves ownership when it saw the submit.
    adapter._order_id_to_signal_id[ENTRY_ORDER_ID] = entry_id
    assert (
        asyncio.run(
            adapter._resolved_signal_owns_fill_order(
                signal_uuid, order_id=ENTRY_ORDER_ID
            )
        )
        is True
    )


def test_a_close_deal_resolving_to_no_signal_row_takes_the_broker_close_path(
    database,
) -> None:
    """Order identity is mismatch-only-on-proof: a ``clientOrderId`` that
    parses to a UUID with NO signal row cannot be our own netted entry -
    signal rows are saved before submit, so an absent row disproves
    ownership. The fill is not kept on the phantom signal; it takes the
    broker-close path and books against the position's real opener."""

    entry_id = _persist_entry(database, qty=10.0)
    phantom_id = "99999999-9999-4999-8999-999999999999"
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    order = _closing_order()
    order.clientOrderId = phantom_id
    asyncio.run(adapter._persist_execution_event(_event(order, _close_deal())))

    assert _signal_execution_rows(database, phantom_id) == []
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_an_echoed_client_order_id_naming_a_foreign_exit_is_not_claimed(
    database,
) -> None:
    """Review B3: the shared exit-claim predicate enforces account ownership
    on the ``clientOrderId`` path too. An SL/TP close echoing the id of an
    exit-only signal on ANOTHER account must not book there: it falls
    through to the broker-close path against this position's real opener,
    and the foreign ledger is untouched."""

    foreign_dep = "55555555-5555-4555-8555-eeeeeeeeeeee"
    seed_live_deployments(database, [foreign_dep], account_id="ctrader-account-other")
    foreign_exit = _persist_exit_signal(
        database, deployment_id=foreign_dep, order_id=None
    )

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    asyncio.run(
        adapter._persist_execution_event(
            _event(_sltp_closing_order(foreign_exit), _close_deal())
        )
    )

    assert _signal_execution_rows(database, foreign_exit) == []
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)
    assert _ledger(database, foreign_dep) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_another_accounts_exit_is_not_claimed_via_the_order_id_map(
    database,
) -> None:
    """Review B3, #441 path: ``_order_id_to_signal_id`` resolving a close
    fill's order id to an exit signal on ANOTHER account must not claim it
    either - the account check lives inside the shared predicate, so the
    in-memory map cannot bypass it."""

    foreign_dep = "55555555-5555-4555-8555-eeeeeeeeeeee"
    seed_live_deployments(database, [foreign_dep], account_id="ctrader-account-other")
    foreign_exit = _persist_exit_signal(
        database,
        deployment_id=foreign_dep,
        order_id=None,
        metadata_extra={"position_id": POSITION_ID},
    )

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})
    # The strongest form of the claim short of a persisted broker_order_id.
    adapter._order_id_to_signal_id[CLOSE_ORDER_ID] = foreign_exit

    asyncio.run(
        adapter._persist_execution_event(_event(_sdk_closing_order(), _close_deal()))
    )

    assert _signal_execution_rows(database, foreign_exit) == []
    assert len(_signal_execution_rows(database, broker_close_signal_id(entry_id))) == 1
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_reconnect_first_then_the_stream_echo_is_booked_once(database) -> None:
    """Review N1: the OTHER arrival order - ``reconcile_executions`` books
    the SL/TP deal first, then the stream event carrying the echoed entry id
    arrives. The dedupe key is shared, so the stream pass sees the close
    already recorded: one row, no flag."""

    entry_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    deal = _close_deal(timestamp_ms=now_ms)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id), _protection_order()]},
        deal_list=[deal],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        order_details_deals={CLOSE_ORDER_ID: [deal]},
    )
    asyncio.run(adapter.reconcile_executions())
    assert _ledger(database) == pytest.approx(0.0)

    # The same adapter now sees the stream event with the echoed entry id.
    asyncio.run(
        adapter._persist_execution_event(_event(_sltp_closing_order(entry_id), deal))
    )

    with _db_core.get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.dedupe_key == "ctrader:deal:9001"
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].signal_id == broker_close_signal_id(entry_id)
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_an_unreadable_position_order_list_parks_the_close_fill_budget_free(
    database,
) -> None:
    """Review S2: every SL/TP close now takes the broker-close path, whose
    position-order read can fail transiently. ``position_orders_unreadable``
    is a RETRYABLE cause - the event parks budget-free like a pending-close
    fill instead of spending ``EXECUTION_RETRY_LIMIT`` and killing the
    listener on a flapping broker read."""
    from live_runner.ctrader_adapter import (
        _BudgetFreeFillRetentionError,
        _PositionOrdersUnreadableRetentionError,
    )

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})
    inner_send = adapter._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq

    async def unreadable_order_list(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req):
            return object()
        return await inner_send(request, **kwargs)

    adapter._send_request_with_refresh_retry = unreadable_order_list  # type: ignore[assignment]

    event = _event(_closing_order(), _close_deal())
    persist = adapter._persist_execution_event(event)
    with pytest.raises(_PositionOrdersUnreadableRetentionError) as excinfo:
        asyncio.run(persist)
    assert isinstance(excinfo.value, _BudgetFreeFillRetentionError)

    # Flagged once for the operator; nothing booked.
    assert _ledger(database) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "position_orders_unreadable"

    # The listener parks it budget-free; a reconcile pass requeues it
    # without spending EXECUTION_RETRY_LIMIT.
    adapter._park_budget_free_fill(event, reason="test")
    assert event in adapter._unresolved_execution_events
    assert id(event) in adapter._budget_free_fill_event_ids
    assert id(event) not in adapter._execution_retry_counts

    async def no_op_reconcile() -> int:
        return 0

    adapter.reconcile_executions = no_op_reconcile  # type: ignore[assignment]
    adapter._reconciliation_retry_at = 0.0
    asyncio.run(adapter._run_pending_reconciliation(2))
    assert adapter._execution_queue.get_nowait() is event
    assert id(event) not in adapter._execution_retry_counts


def test_a_failed_position_order_read_parks_the_close_fill_budget_free(
    database,
) -> None:
    """Pre-mortem: ``position_orders_unreadable`` must cover a FAILED read,
    not only a wrong response type. A broker error or timeout on the
    position-order request is the same transient cause - the fill parks
    budget-free instead of spending ``EXECUTION_RETRY_LIMIT``."""
    from live_runner.ctrader_adapter import _PositionOrdersUnreadableRetentionError

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})
    inner_send = adapter._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq

    async def failing_order_list(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req):
            raise CTraderApiError("TOO_MANY_REQUESTS", "position order list failed")
        return await inner_send(request, **kwargs)

    adapter._send_request_with_refresh_retry = failing_order_list  # type: ignore[assignment]

    event = _event(_closing_order(), _close_deal())
    persist = adapter._persist_execution_event(event)
    with pytest.raises(_PositionOrdersUnreadableRetentionError):
        asyncio.run(persist)

    assert _ledger(database) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "position_orders_unreadable"

    adapter._park_budget_free_fill(event, reason="test")
    assert event in adapter._unresolved_execution_events
    assert id(event) in adapter._budget_free_fill_event_ids
    assert id(event) not in adapter._execution_retry_counts
def test_a_non_read_failure_in_close_attribution_is_not_parked_as_unreadable(
    database,
) -> None:
    """Pre-mortem: only a FAILED BROKER READ is the transient
    ``position_orders_unreadable`` cause. A defect in the attribution code
    itself must propagate loudly through the budgeted retain path, not park
    budget-free disguised as a flapping read."""
    entry_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(entry_id)]})

    async def broken_resolver(position_id: int, **kwargs: Any) -> Any:
        raise AttributeError("simulated attribution defect")

    adapter._resolve_position_parent_signal = broken_resolver  # type: ignore[assignment]

    with pytest.raises(AttributeError, match="simulated attribution defect"):
        asyncio.run(
            adapter._persist_execution_event(_event(_closing_order(), _close_deal()))
        )

    assert _reconciliation_flags(database) == []


def test_extract_order_and_client_ids_keeps_full_int64_order_ids(database) -> None:
    """``orderId`` is int64; routing it through ``float`` loses precision
    above 2^53, and the order-identity check would then compare a truncated
    id and reroute our own fill."""
    adapter = _adapter(database)
    big_order_id = 2**53 + 1
    order = SimpleNamespace(orderId=big_order_id, clientOrderId="")
    deal = SimpleNamespace(orderId=0)

    order_id, _ = adapter._extract_order_and_client_ids(order, deal)
    assert order_id == big_order_id

    # The deal fallback reads int64 the same way.
    order_id, _ = adapter._extract_order_and_client_ids(None, deal.__class__(orderId=big_order_id))
    assert order_id == big_order_id

    # An integral float still parses.
    order_id, _ = adapter._extract_order_and_client_ids(
        SimpleNamespace(orderId=555.0, clientOrderId=""), None
    )
    assert order_id == 555


# ─── the flag itself ──────────────────────────────────────────────────────────────────────────


def test_flag_live_ledger_reconciliation_writes_a_durable_audit_row(database) -> None:

    flag_live_ledger_reconciliation(
        account_id=ACCOUNT,
        symbol="aapl",
        cause="test_cause",
        detail={"deal_id": 1},
    )

    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["target_type"] == "account_symbol"
    assert flags[0]["target_id"] == f"{ACCOUNT}:AAPL"
    assert flags[0]["succeeded"] is True
    assert flags[0]["detail"]["cause"] == "test_cause"
    assert flags[0]["detail"]["symbol"] == "AAPL"


def test_the_exit_ledger_mismatch_alert_also_flags_reconciliation(database) -> None:
    """Flatten/manual closes the adapters cannot attribute still surface: the
    exit-time mismatch alert writes the same durable flag (#144 decision)."""
    from live_runner.daemon import _alert_ledger_mismatch
    from live_runner.exit_signals import LedgerMismatchError

    deployment = LiveDeploymentConfig(
        id=DEP_ENTRY,
        strategy_name="fixture",
        account_id=ACCOUNT,
        symbols=["AAPL"],
        timeframe="1m",
        status="ACTIVE",
    )
    exc = LedgerMismatchError(
        "ledgers do not match",
        ledgers={DEP_ENTRY: 10.0},
        broker_qty=4.0,
        tolerance=1e-9,
    )

    asyncio.run(_alert_ledger_mismatch(deployment, "AAPL", exc, own_qty=10.0, exit_qty=4.0))

    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["target_id"] == f"{ACCOUNT}:AAPL"
    assert flags[0]["detail"]["cause"] == "exit_ledger_mismatch"


# ─── position parent-signal provenance read ─────────────────────────────────


def test_resolve_position_parent_signal_proves_the_single_opener(
    database,
) -> None:
    """One persisted opening order -> its signal id; protection legs and
    closing orders never count."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(
        database,
        position_orders={
            POSITION_ID: [
                _entry_order(signal_id),
                _protection_order(),
                _closing_order(),
            ]
        },
    )

    assert asyncio.run(adapter._resolve_position_parent_signal(POSITION_ID)) == (
        signal_id,
        "ok",
    )


def test_resolve_position_parent_signal_manual_opener_proves_nothing(
    database,
) -> None:
    """A manual/foreign opener (no persisted signal) resolves to no signal -
    the caller treats that as fail-closed."""
    adapter = _adapter(
        database,
        position_orders={
            POSITION_ID: [_entry_order("not-a-uuid", order_id=999)]
        },
    )

    assert asyncio.run(adapter._resolve_position_parent_signal(POSITION_ID)) == (
        None,
        "no_opening_order",
    )


def test_resolve_position_parent_signal_ambiguous_openers_prove_nothing(
    database,
) -> None:
    """Two distinct persisted openers -> no attribution: the book cannot say
    which signal owns the position."""
    first = _persist_entry(database, qty=10.0, order_id=555)
    second = _persist_entry(
        database, deployment_id=DEP_OTHER, qty=4.0, order_id=556
    )
    adapter = _adapter(
        database,
        position_orders={
            POSITION_ID: [
                _entry_order(first, order_id=555),
                _entry_order(second, order_id=556),
            ]
        },
    )

    assert asyncio.run(adapter._resolve_position_parent_signal(POSITION_ID)) == (
        None,
        "ambiguous_parent",
    )


def test_resolve_position_parent_signal_closing_orders_are_skipped(
    database,
) -> None:
    """Only closingOrder=False rows can open a position: a position whose
    order list holds just a close proves nothing."""
    adapter = _adapter(
        database, position_orders={POSITION_ID: [_closing_order()]}
    )

    assert asyncio.run(adapter._resolve_position_parent_signal(POSITION_ID)) == (
        None,
        "no_opening_order",
    )


def test_resolve_position_parent_signal_unreadable_reports_the_cause(
    database,
) -> None:
    """An unreadable order list reports ``position_orders_unreadable`` - a
    transient answer the caller can retry, distinct from proven foreign."""
    adapter = _adapter(database)

    async def _wrong_response(request: Any, **_kwargs: Any) -> Any:
        return object()

    adapter._send_request_with_refresh_retry = _wrong_response  # type: ignore[method-assign]

    assert asyncio.run(adapter._resolve_position_parent_signal(POSITION_ID)) == (
        None,
        "position_orders_unreadable",
    )


# ─── bundle-74 findings: flags retry, stream window, scan cursor ────────────────────────────────


def test_reconcile_retries_a_flagged_close_once_the_broker_recovers(database) -> None:
    """N1: the durable flag set suppresses re-FLAGGING, never the booking attempt.

    A close flagged for a transient cause (here an unreadable order list) is
    retried on a later pass; once the broker answers, the fill is booked and
    the flag is superseded as resolved-by-booking - no second audit row, no
    permanent never-book."""

    signal_id = _persist_entry(database, qty=10.0)
    old_close = _close_deal(deal_id=9101, timestamp_ms=T0_MS + 3_600_000)
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[old_close],
    )
    inner_send = first._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq

    async def unreadable_order_list(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req):
            return object()
        return await inner_send(request, **kwargs)

    first._send_request_with_refresh_retry = unreadable_order_list  # type: ignore[assignment]
    asyncio.run(first.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "position_orders_unreadable"

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[old_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(second.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)
    # No second flag row for the same deal, and the booking superseded the flag.
    assert len(_reconciliation_flags(database)) == 1
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == []
    resolved = [
        row
        for row in database.list_live_control_audit(limit=200)
        if row["action"] == LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION
    ]
    assert resolved
    # The retry happened through the order-list read, not a re-flag.
    assert _order_list_requests(second)


def test_stream_close_order_lookup_uses_the_open_exposure_window(database) -> None:
    """N2: the stream path bounds ``OrderListByPositionId`` exactly like the
    reconcile pass, so a months-old opener is not missed by a default recent
    lookup and flagged ``no_opening_order`` forever."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(
        database, position_orders={POSITION_ID: [_entry_order(signal_id)]}
    )

    asyncio.run(adapter._persist_execution_event(_event(_closing_order(), _close_deal())))

    assert _ledger(database) == pytest.approx(0.0)
    order_requests = _order_list_requests(adapter)
    assert order_requests
    request = order_requests[0]
    assert int(getattr(request, "fromTimestamp", 0) or 0) == (
        T0_MS - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
    )
    assert int(getattr(request, "toTimestamp", 0) or 0) > T0_MS


def test_reconcile_keeps_window_rows_when_the_subwindow_budget_runs_out(
    database, monkeypatch
) -> None:
    """S1: rows the broker already returned survive a budget-starved
    subdivision - the parent's deals are the only coverage of the half that
    could not be fetched."""
    monkeypatch.setattr(
        "live_runner.reconciliation.ctrader_scan.BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS",
        2,
    )
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    window_ms = BROKER_CLOSE_RECONCILE_WINDOW_MS
    # Second half of the newest window: reachable only through the parent rows
    # once the request budget is gone.
    late_close = _close_deal(deal_id=9201, timestamp_ms=now_ms - window_ms // 4)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[late_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_has_more=lambda from_ms, to_ms: (to_ms - from_ms) == window_ms,
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered >= 1
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_keeps_the_newest_window_when_a_subwindow_times_out(
    database,
) -> None:
    """S2: a failed sub-window must not discard its sibling half or the parent
    rows - the newest window's recent close still books."""
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    window_ms = BROKER_CLOSE_RECONCILE_WINDOW_MS
    recent_close = _close_deal(deal_id=9202, timestamp_ms=now_ms - 3_600_000)
    mid_ms = now_ms - window_ms // 2
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[recent_close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_has_more=lambda from_ms, to_ms: (to_ms - from_ms) == window_ms,
        deal_list_fail_predicate=lambda from_ms, to_ms: (
            TimeoutError("sub-window timed out")
            if (to_ms - from_ms) < window_ms and from_ms >= mid_ms - 60_000
            else None
        ),
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered >= 1
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_cursor_carries_coverage_forward_instead_of_rescanning(
    database, monkeypatch
) -> None:
    """The persisted scan cursor lets a later pass continue further back
    rather than restarting at ``now`` and starving older windows behind the
    request cap."""
    monkeypatch.setattr(
        "live_runner.reconciliation.ctrader_scan.BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS",
        3,
    )
    # A ~30-day floor gives the capped first pass real older ranges to leave
    # pending for the second pass to resume.
    _persist_entry(database, qty=10.0, at=T0 - timedelta(days=30))
    first = _reconcilable_adapter(database, deal_list=[])
    asyncio.run(first.reconcile_executions())
    first_windows = _deal_windows(first)
    assert first_windows

    second = _reconcilable_adapter(database, deal_list=[])
    asyncio.run(second.reconcile_executions())
    second_windows = _deal_windows(second)

    assert second_windows
    assert min(from_ms for from_ms, _ in second_windows) < min(
        from_ms for from_ms, _ in first_windows
    )


def test_reconcile_after_a_complete_pass_only_scans_the_fresh_gap(
    database,
) -> None:
    """Once a pass covered ``floor..now`` with nothing left pending, the next
    pass only pays for the deals that arrived since - not the whole history
    again on every reconnect."""
    _persist_entry(database, qty=10.0)
    first = _reconcilable_adapter(database, deal_list=[])
    asyncio.run(first.reconcile_executions())
    covered_top_ms = max(to_ms for _, to_ms in _deal_windows(first))

    second = _reconcilable_adapter(database, deal_list=[])
    asyncio.run(second.reconcile_executions())
    windows = _deal_windows(second)

    assert len(windows) <= 2
    assert min(from_ms for from_ms, _ in windows) > (
        covered_top_ms - BROKER_CLOSE_RECONCILE_WINDOW_MS
    )


def test_reconcile_incomplete_coverage_alerts_once_per_process(
    database, monkeypatch, caplog
) -> None:
    """A cap-truncated pass that may hide an open lot's close is an ERROR
    alert - once, not on every pass."""
    import logging

    monkeypatch.setattr(
        "live_runner.reconciliation.ctrader_scan.BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS",
        1,
    )
    # A ~30-day floor leaves uncovered ranges that reach the open exposure,
    # which is what the once-per-process incomplete-coverage alert watches.
    _persist_entry(database, qty=10.0, at=T0 - timedelta(days=30))
    adapter = _reconcilable_adapter(database, deal_list=[])

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter.reconcile_executions())
        asyncio.run(adapter.reconcile_executions())

    alerts = [
        record
        for record in caplog.records
        if "incomplete deal coverage" in record.getMessage()
    ]
    assert len(alerts) == 1


def test_reconcile_paces_order_reads_like_deal_list_reads(database) -> None:
    """S4: ``OrderListByPositionId``/``OrderDetails`` reads during the pass
    share the same pacing clock as deal-list reads."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[_close_deal(deal_id=9301, timestamp_ms=T1_MS)],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    adapter._broker_close_deal_list_min_interval_seconds = 0.01
    paced_calls = 0
    original_pace = adapter._pace_broker_read

    async def counting_pace(pacer: dict[str, Any]) -> None:
        nonlocal paced_calls
        paced_calls += 1
        await original_pace(pacer)

    adapter._pace_broker_read = counting_pace  # type: ignore[assignment]

    asyncio.run(adapter.reconcile_executions())

    # The per-signal pass also reads OrderDetails for the entry order; only
    # the broker-close pass's reads share the pace clock.
    close_order_details = [
        r
        for r in adapter._test_requests
        if isinstance(r, _ctrader_messages()[0].ProtoOAOrderDetailsReq)
        and int(r.orderId) == CLOSE_ORDER_ID
    ]
    broker_close_reads = (
        len(_deal_list_requests(adapter))
        + len(_order_list_requests(adapter))
        + len(close_order_details)
    )
    assert broker_close_reads > 0
    assert paced_calls == broker_close_reads


# ─── bundle-78 findings: per-deal flag resolution, cursor coverage, retry ─────────────────────


def _resolved_flag_rows(database) -> list[dict[str, Any]]:

    return [
        row
        for row in database.list_live_control_audit(limit=200)
        if row["action"] == LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION
    ]


def test_a_booked_close_does_not_resolve_a_sibling_unresolved_flag(database) -> None:
    """B1: flag resolution is per ``account:symbol``, so booking deal A must
    not clear deal B's still-outstanding flag - the loss-breaker halt has to
    stay while the ledger is still wrong."""

    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    deal_a = _close_deal(
        deal_id=9301, order_id=CLOSE_ORDER_ID, timestamp_ms=now_ms - 26 * 3_600_000
    )
    deal_b = _close_deal(
        deal_id=9302, order_id=779, volume=5.0, timestamp_ms=now_ms - 2 * 3_600_000
    )
    deal_b.positionId = POSITION_ID + 1  # a different position, no opener

    first = _reconcilable_adapter(
        database, position_orders={}, deal_list=[deal_a, deal_b]
    )
    asyncio.run(first.reconcile_executions())
    assert len(_reconciliation_flags(database)) == 2

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal_a, deal_b],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(second.reconcile_executions())

    # Deal A booked; deal B is still unattributable, so the target stays
    # unresolved and no resolution row may be written.
    assert _ledger(database) == pytest.approx(0.0)
    assert _resolved_flag_rows(database) == []
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == [
        f"{ACCOUNT}:AAPL"
    ]


def test_a_later_deterministic_flag_survives_a_reconnect_pass(database) -> None:
    """B1: a booked-and-resolved deal must not be re-fetched (and re-resolved)
    on reconnect, and a later deterministic flag on the same symbol must not
    be cleared by it."""

    signal_id = _persist_entry(database, qty=10.0)
    # A PARTIAL close: 6 units stay open, so the scan floor keeps reaching
    # back to the deal's era and its flag retry window is not clamped away.
    deal = _close_deal(
        deal_id=9401, volume=4.0, timestamp_ms=T0_MS + 3_600_000
    )
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal],
    )
    inner_send = first._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq

    async def unreadable_order_list(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req):
            return object()
        return await inner_send(request, **kwargs)

    first._send_request_with_refresh_retry = unreadable_order_list  # type: ignore[assignment]
    asyncio.run(first.reconcile_executions())
    assert len(_reconciliation_flags(database)) == 1

    # The broker recovers: the flagged deal books and - being the only
    # outstanding flag on the target - the flag resolves once.
    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal],
        order_details={
            CLOSE_ORDER_ID: _closing_order(order_id=CLOSE_ORDER_ID, volume=4.0)
        },
    )
    asyncio.run(second.reconcile_executions())
    assert _ledger(database) == pytest.approx(6.0)
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == []
    assert len(_resolved_flag_rows(database)) == 1

    # The stream then flags a genuine deterministic cause on the same symbol.
    flag_live_ledger_reconciliation(
        account_id=ACCOUNT,
        symbol="AAPL",
        cause="ambiguous_parent",
        detail={"deal_id": 9555, "position_id": POSITION_ID + 9},
    )
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == [
        f"{ACCOUNT}:AAPL"
    ]

    # A reconnect pass must not re-fetch the booked deal's retry window, and
    # even a dedupe hit may not resolve over the deterministic flag.
    third = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal],
        order_details={
            CLOSE_ORDER_ID: _closing_order(order_id=CLOSE_ORDER_ID, volume=4.0)
        },
    )
    asyncio.run(third.reconcile_executions())

    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == [
        f"{ACCOUNT}:AAPL"
    ]
    assert len(_resolved_flag_rows(database)) == 1
    # The booked deal's window was not re-queued: the only deal-list request
    # is the fresh gap, which does not reach back to the old deal.
    deal_ts = T0_MS + 3_600_000
    assert all(
        not (from_ms <= deal_ts < to_ms)
        for from_ms, to_ms in _deal_windows(third)
    )


def _strip_hasmore_parent_rows(adapter: CTraderLiveAdapter) -> None:
    """Make ``hasMore`` windows return no rows, like a >maxRows account."""
    inner_send = adapter._send_request_with_refresh_retry
    deal_list_req = _ctrader_messages()[0].ProtoOADealListReq

    async def stripped(request: Any, **kwargs: Any) -> Any:
        response = await inner_send(request, **kwargs)
        if isinstance(request, deal_list_req) and getattr(
            response, "hasMore", False
        ):
            response.ClearField("deal")
        return response

    adapter._send_request_with_refresh_retry = stripped  # type: ignore[assignment]


def test_reconcile_requeues_a_failed_hasmore_subwindow(database, caplog) -> None:
    """B2: a ``hasMore`` sub-window that fails is uncovered, not covered - it
    must go back on the cursor and raise the coverage alert."""
    import logging

    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    window_ms = BROKER_CLOSE_RECONCILE_WINDOW_MS
    close = _close_deal(deal_id=9601, timestamp_ms=now_ms - 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_has_more=lambda from_ms, to_ms: (
            to_ms - from_ms == window_ms and to_ms > now_ms - 86_400_000
        ),
        deal_list_fail_predicate=lambda from_ms, _to_ms: (
            TimeoutError("sub-window timed out")
            if from_ms > now_ms - 4 * 86_400_000
            else None
        ),
    )
    _strip_hasmore_parent_rows(adapter)

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter.reconcile_executions())

    # The close sat in the failed half: nothing was booked, the range is
    # pending, and the coverage gap alerts.
    assert _ledger(database) == pytest.approx(10.0)
    assert any(
        "incomplete deal coverage" in record.getMessage()
        for record in caplog.records
    )

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(second.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_requeues_a_budget_cut_hasmore_subwindow(
    database, monkeypatch, caplog
) -> None:
    """B2/P3: a request budget that runs out mid-subdivision leaves the
    unfetched half pending, not silently covered."""
    import logging

    monkeypatch.setattr(
        "live_runner.reconciliation.ctrader_scan.BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS",
        2,
    )
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    window_ms = BROKER_CLOSE_RECONCILE_WINDOW_MS
    close = _close_deal(deal_id=9602, timestamp_ms=now_ms - 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        deal_list_has_more=lambda from_ms, to_ms: (
            to_ms - from_ms == window_ms and to_ms > now_ms - 86_400_000
        ),
    )
    _strip_hasmore_parent_rows(adapter)

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)
    assert any(
        "incomplete deal coverage" in record.getMessage()
        for record in caplog.records
    )

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(second.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_retries_a_deal_whose_processing_timed_out(database) -> None:
    """B3: a deal skipped by a transient processing error keeps its window
    pending - the cursor may not advance past an unbooked deal."""
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    close = _close_deal(deal_id=9701, timestamp_ms=now_ms - 2 * 86_400_000)
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    inner_send = first._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq

    async def timeout_order_list(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req):
            raise TimeoutError("order list timed out")
        return await inner_send(request, **kwargs)

    first._send_request_with_refresh_retry = timeout_order_list  # type: ignore[assignment]
    asyncio.run(first.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)
    assert _reconciliation_flags(database) == []

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(second.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_retries_unprocessed_deals_after_an_order_list_api_error(
    database,
) -> None:
    """B3: a ``CTraderApiError`` aborts the pass, but the cursor persisted
    afterwards still carries the failed deal AND every later deal."""
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    deal_old = _close_deal(
        deal_id=9801, order_id=CLOSE_ORDER_ID, volume=4.0,
        timestamp_ms=now_ms - 2 * 86_400_000,
    )
    deal_new = _close_deal(
        deal_id=9802, order_id=779, volume=6.0,
        timestamp_ms=now_ms - 86_400_000,
    )
    order_details = {
        CLOSE_ORDER_ID: _closing_order(order_id=CLOSE_ORDER_ID, volume=4.0),
        779: _closing_order(order_id=779, volume=6.0),
    }
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal_old, deal_new],
        order_details=order_details,
    )
    inner_send = first._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq
    failed_once = {"done": False}

    async def fail_order_list_once(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req) and not failed_once["done"]:
            failed_once["done"] = True
            raise CTraderApiError("TEST_FAILURE", "order list failed")
        return await inner_send(request, **kwargs)

    first._send_request_with_refresh_retry = fail_order_list_once  # type: ignore[assignment]
    with pytest.raises(CTraderApiError):
        asyncio.run(first.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal_old, deal_new],
        order_details=order_details,
    )
    asyncio.run(second.reconcile_executions())

    # Both the failed deal and the one never reached are booked on pass 2.
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_retries_unprocessed_deals_after_a_cancellation(
    database,
) -> None:
    """C1: ``asyncio.CancelledError`` is a ``BaseException`` - the ``finally``
    used to persist the cursor as fully covered anyway, and every deal not
    yet processed was lost forever. The interrupted deal AND the one never
    reached must go back on the cursor so the next healthy pass books them."""
    signal_id = _persist_entry(database, qty=10.0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    deal_old = _close_deal(
        deal_id=9811, order_id=CLOSE_ORDER_ID, volume=4.0,
        timestamp_ms=now_ms - 2 * 86_400_000,
    )
    deal_new = _close_deal(
        deal_id=9812, order_id=779, volume=6.0,
        timestamp_ms=now_ms - 86_400_000,
    )
    order_details = {
        CLOSE_ORDER_ID: _closing_order(order_id=CLOSE_ORDER_ID, volume=4.0),
        779: _closing_order(order_id=779, volume=6.0),
    }
    first = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal_old, deal_new],
        order_details=order_details,
    )
    inner_send = first._send_request_with_refresh_retry
    order_list_req = _ctrader_messages()[0].ProtoOAOrderListByPositionIdReq
    cancelled_once = {"done": False}

    async def cancel_order_list_once(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, order_list_req) and not cancelled_once["done"]:
            cancelled_once["done"] = True
            raise asyncio.CancelledError()
        return await inner_send(request, **kwargs)

    first._send_request_with_refresh_retry = cancel_order_list_once  # type: ignore[assignment]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(first.reconcile_executions())

    assert _ledger(database) == pytest.approx(10.0)

    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[deal_old, deal_new],
        order_details=order_details,
    )
    asyncio.run(second.reconcile_executions())

    # The cancelled deal and the one never reached are both booked on pass 2.
    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_persists_the_scan_cursor_off_the_event_loop(
    database, monkeypatch
) -> None:
    """S-new: the cursor write runs through ``asyncio.to_thread`` like every
    other DB call in the pass - a locked SQLite file must not stall the event
    loop (and every cTrader connection's heartbeats) for the 30 s busy
    timeout."""
    import threading


    signal_id = _persist_entry(database, qty=10.0)
    close = _close_deal(deal_id=9903, timestamp_ms=T0_MS + 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    write_threads: list[threading.Thread] = []
    real_set_state = set_live_adapter_state

    def recording_set_state(*args: Any, **kwargs: Any) -> Any:
        write_threads.append(threading.current_thread())
        return real_set_state(*args, **kwargs)

    monkeypatch.setattr(
        "live_runner.ctrader_adapter.set_live_adapter_state",
        recording_set_state,
    )
    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)
    assert write_threads
    main_thread = threading.main_thread()
    assert all(thread is not main_thread for thread in write_threads)


def test_reconcile_scan_gap_overlaps_the_previous_covered_top(database) -> None:
    """S1: the fresh gap starts a margin BELOW the last covered top, so a
    deal the deal list had not yet shown - or one stamped before it by clock
    skew - is re-read instead of skipped forever."""
    from live_runner.reconciliation.ctrader_scan import BROKER_CLOSE_SCAN_CURSOR_OVERLAP_MS

    _persist_entry(database, qty=10.0)
    first = _reconcilable_adapter(database, deal_list=[])
    asyncio.run(first.reconcile_executions())
    covered_top_ms = max(to_ms for _, to_ms in _deal_windows(first))

    second = _reconcilable_adapter(database, deal_list=[])
    asyncio.run(second.reconcile_executions())
    windows = _deal_windows(second)

    assert windows
    min_from_ms = min(from_ms for from_ms, _ in windows)
    expected_from_ms = covered_top_ms - BROKER_CLOSE_SCAN_CURSOR_OVERLAP_MS
    assert abs(min_from_ms - expected_from_ms) < 60_000


def test_reconcile_state_read_failure_still_books_the_close(
    database, monkeypatch
) -> None:
    """S2: an unreadable scan cursor degrades to the full floor..now scan -
    it must not abort the pass."""
    signal_id = _persist_entry(database, qty=10.0)
    close = _close_deal(deal_id=9901, timestamp_ms=T0_MS + 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )

    def unreadable_state(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(
        "live_runner.ctrader_adapter.get_live_adapter_state", unreadable_state
    )
    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)


def test_reconcile_state_write_failure_still_books_the_close(
    database, monkeypatch, caplog
) -> None:
    """S2: a cursor that cannot be persisted is an ERROR, not an abort - the
    gathered deals are still processed and the next pass rescans."""
    import logging

    signal_id = _persist_entry(database, qty=10.0)
    close = _close_deal(deal_id=9902, timestamp_ms=T0_MS + 3_600_000)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[close],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )

    def unwritable_state(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(
        "live_runner.ctrader_adapter.set_live_adapter_state", unwritable_state
    )
    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)
    assert any(
        "scan cursor could not be persisted" in record.getMessage()
        for record in caplog.records
    )


def test_a_flag_without_deal_timestamp_retries_from_its_audit_time(database) -> None:
    """S3: flags written before ``deal_timestamp_ms`` existed still get a
    retry window, derived from the flag row's own timestamp."""

    flag_at = datetime.now(timezone.utc) - timedelta(hours=2)
    with _db_core.get_session() as session:
        session.add(
            LiveControlAuditModel(
                id="legacy-flag-1",
                created_at=flag_at.replace(tzinfo=None),
                actor="live-runner",
                action=LEDGER_RECONCILIATION_AUDIT_ACTION,
                target_type="account_symbol",
                target_id=f"{ACCOUNT}:AAPL",
                succeeded=True,
                detail_json={
                    "account_id": ACCOUNT,
                    "symbol": "AAPL",
                    "cause": "position_orders_unreadable",
                    "deal_id": 424242,
                    "source": "reconcile",
                },
            )
        )
        session.commit()
    # A completed cursor so the only pending ranges are the fresh gap and
    # the flag retry window.
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    floor_ms = now_ms - BROKER_CLOSE_RECONCILE_WINDOW_MS
    set_live_adapter_state(
        ACCOUNT,
        "ctrader_broker_close_scan",
        {"pending": [], "floor_ms": floor_ms, "top_ms": now_ms},
    )
    adapter = _reconcilable_adapter(database, deal_list=[])

    pending = asyncio.run(
        adapter._broker_close_scan_pending_ranges(floor_ms=floor_ms, now_ms=now_ms)
    )

    flag_ms = int(flag_at.timestamp() * 1000)
    assert any(
        start <= flag_ms <= end and end - start <= 700_000
        for start, end in pending
    )


def test_adapter_state_keys_from_two_brokers_coexist_on_one_account(database) -> None:
    """The shared ``live_adapter_state`` table namespaces keys per adapter:
    a cTrader scan cursor and an Alpaca watermark on one account id must not
    collide (#350/#415 reconciliation)."""

    set_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan", {"top_ms": 1})
    set_live_adapter_state(
        ACCOUNT, "alpaca_reprotect_reconcile_after", {"mark": 2}
    )

    assert get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan") == {
        "top_ms": 1
    }
    assert get_live_adapter_state(
        ACCOUNT, "alpaca_reprotect_reconcile_after"
    ) == {"mark": 2}


# ─── #438 × #441 interaction: teardown vs pending close fills ────────────────────────────────


def _teardown_combined_adapter(database, entry_id):
    """An adapter wired for BOTH the #438 teardown path (real
    ``_send_request`` deferred handling) and the #441 pending-close-fill
    bookkeeping, on the isolated DB."""
    adapter = _adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id), _closing_order()]},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
        order_details_deals={CLOSE_ORDER_ID: [_close_deal()]},
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._position_ids_by_symbol["AAPL"] = (POSITION_ID,)
    _m, _mm = _ctrader_messages()
    adapter._ProtoOAClosePositionReq = _m.ProtoOAClosePositionReq
    adapter._ProtoOAExecutionEvent = _m.ProtoOAExecutionEvent
    return adapter


class _TrackedDeferred:
    """Deferred stand-in that records errbacks and resolves a future."""

    def __init__(self, loop):
        self._future = loop.create_future()
        self.called = False

    def asFuture(self, _loop):
        return self._future

    def errback(self, exc):
        self.called = True
        if not self._future.done():
            self._future.set_exception(exc)


def _run_teardown_during_inflight_close(database, *, stream_first: bool):
    """Drive the real path: ``submit_order`` sends the ClosePositionReq, the
    real ``_send_request`` hands out a deferred on a fake client, and
    ``_teardown_client()`` (#438) errbacks it while the submit is in flight.

    The #441 pending mark must survive the teardown; the retained stream
    fill is parked budget-free; after reconnect the reconcile pass recovers
    the close order id and books the deal exactly once on the exit signal.
    """
    from live_runner.base_adapter import is_order_not_submitted
    from live_runner.ctrader_adapter import (
        CTraderConnectionLostError,
        _PendingCloseFillRetentionError,
    )
    from live_runner.ctrader_adapter import (
        CTraderLiveAdapter as _Real,
    )

    entry_id = _persist_entry(database, qty=10.0)
    adapter = _teardown_combined_adapter(database, entry_id)
    fake_send = adapter._send_request_with_refresh_retry
    sent = []
    _m, _mm = _ctrader_messages()

    async def routed(request, *, timeout_seconds=10, _depth=0):
        if isinstance(request, _m.ProtoOAClosePositionReq):
            return await _Real._send_request(
                adapter, request, timeout_seconds=timeout_seconds
            )
        return await fake_send(request, timeout_seconds=timeout_seconds)

    adapter._send_request_with_refresh_retry = routed
    signal = _exit_submit_signal()
    exit_id = str(signal.id)
    event = _event(_sdk_closing_order(), _close_deal())

    async def scenario():
        loop = asyncio.get_running_loop()
        adapter._loop = loop

        def send(request, **_kw):
            deferred = _TrackedDeferred(loop)
            sent.append(deferred)
            return deferred

        adapter._client = SimpleNamespace(send=send, _responseDeferreds={})
        task = asyncio.create_task(adapter.submit_order(signal, qty=10.0))
        # submit_order does several asyncio.to_thread DB round-trips before
        # the broker send; yield until the request lands or the task dies.
        for _ in range(5000):
            await asyncio.sleep(0)
            if sent or task.done():
                break
        if not sent:
            await task  # surfaces the real submit error
        assert sent, "ClosePositionReq never reached the client"
        if stream_first:
            # Fill streamed while the submit is in flight: retained, parked.
            with pytest.raises(_PendingCloseFillRetentionError):
                await adapter._persist_execution_event(event)
            adapter._park_budget_free_fill(event, reason="test")
        adapter._teardown_client()  # #438: errbacks the in-flight close
        try:
            await task
        except CTraderConnectionLostError as exc:
            assert not is_order_not_submitted(exc)
        else:
            raise AssertionError("submit did not fail with connection-lost")
        # Mark survives the teardown; reconciliation is flagged.
        assert adapter._pending_close_position_active(POSITION_ID)
        assert adapter._reconciliation_required
        if not stream_first:
            # The fill arrives after the teardown (e.g. redelivered): still
            # retained.
            with pytest.raises(_PendingCloseFillRetentionError):
                await adapter._persist_execution_event(event)
            adapter._park_budget_free_fill(event, reason="test")
        # Reconnect, then the listener's reconcile pass.
        adapter._client = object()
        adapter._connected = True
        adapter._authenticated = True
        adapter._reconciliation_retry_at = 0.0
        await adapter._run_pending_reconciliation(2)
        assert not adapter._pending_close_position_active(POSITION_ID)
        # Requeued parked event is processed again: attributes, dedupes.
        requeued = adapter._execution_queue.get_nowait()
        while requeued is not event:
            requeued = adapter._execution_queue.get_nowait()
        await adapter._persist_execution_event(requeued)
        # Second reconcile pass must not double-book either.
        adapter._reconciliation_required = True
        adapter._reconciliation_retry_at = 0.0
        await adapter._run_pending_reconciliation(2)

    asyncio.run(scenario())
    with _db_core.get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.dedupe_key == "ctrader:deal:9001"
            )
        ).all()
    assert [r.signal_id for r in rows] == [exit_id]
    assert database.get_live_signal_broker_order_id(exit_id) == str(CLOSE_ORDER_ID)
    assert _signal_execution_rows(database, broker_close_signal_id(entry_id)) == []
    assert _ledger(database) == pytest.approx(0.0)
    assert _reconciliation_flags(database) == []


def test_teardown_during_inflight_close_stream_fill_first(database) -> None:
    """Stream fill arrives while the ClosePositionReq is still in flight."""
    _run_teardown_during_inflight_close(database, stream_first=True)


def test_teardown_during_inflight_close_fill_after_teardown(database) -> None:
    """Stream fill arrives only after the teardown errbacked the submit."""
    _run_teardown_during_inflight_close(database, stream_first=False)


# ─── scan mutation-survivor pins (#544) ───────────────────────────────────────────────────────
#
# Each test below pins one behaviour of ``live_runner/reconciliation/ctrader_scan.py``
# that mutation testing on PR #537 showed nothing asserted. The PR body of
# #544's fix records which mutation each one kills.


def _persist_fill_kwargs(signal_id: str, *, deal: Any, order: Any | None = None) -> dict[str, Any]:
    from live_runner.ledger import writer as ledger_writer

    deal_id = int(deal.dealId)
    return {
        "parent_signal_id": signal_id,
        "order": order,
        "deal": deal,
        "order_id": CLOSE_ORDER_ID,
        "dedupe_key": ledger_writer.ctrader_deal_dedupe_key(deal_id),
    }


def _dedupe_key_exists(deal_id: int) -> bool:
    from live_runner.ledger import writer as ledger_writer
    from live_runner.ledger.store import live_execution_dedupe_key_exists

    key = ledger_writer.ctrader_deal_dedupe_key(deal_id)
    assert key is not None
    return live_execution_dedupe_key_exists(key)


def test_a_zero_volume_close_is_refused_and_does_not_consume_the_dedupe_key(
    database,
) -> None:
    """#544: a close deal that reads zero volume books nothing, is reported as
    ``unusable_volume`` and leaves its dedupe key free - so a later corrected
    redelivery of the same deal can still book."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    deal = _close_deal(volume=0.0)

    persisted, failure = asyncio.run(
        adapter._persist_position_close_fill(**_persist_fill_kwargs(signal_id, deal=deal))
    )

    assert persisted == 0.0
    assert failure is not None and failure.value == "unusable_volume"
    assert _ledger(database) == pytest.approx(10.0)
    assert not _dedupe_key_exists(9001)


def _unparseable_volume_deal(**fields: Any) -> Any:
    """A close deal whose volume fields hold something that is not a number.

    A real ``ProtoOADeal`` cannot carry one (the field is a uint64), so this is the replay /
    wrapper / future-schema case the payload readers must still refuse to read as zero (#721).
    """
    return SimpleNamespace(
        dealId=9001,
        orderId=CLOSE_ORDER_ID,
        positionId=POSITION_ID,
        symbolId=SYMBOL_ID,
        executionPrice=95.0,
        executionTimestamp=T1_MS,
        **fields,
    )


@pytest.mark.parametrize(
    ("deal_fields", "order"),
    [
        pytest.param({"filledVolume": "junk", "volume": "junk"}, None, id="deal-filled-volume"),
        pytest.param({"filledVolume": 0, "volume": "junk"}, None, id="deal-volume"),
        pytest.param({}, SimpleNamespace(executedVolume="junk"), id="order-executed-volume"),
    ],
)
def test_a_close_with_an_unparseable_volume_is_flagged_unusable_not_read_as_nothing(
    database, deal_fields: dict[str, Any], order: Any
) -> None:
    """#721: a close volume the broker sent and we cannot parse used to read as 0.0 - the
    same answer as "nothing filled". It is refused as ``unusable_volume`` (never raised out
    of the scan, never booked) and leaves the dedupe key free for a readable redelivery."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    deal = _unparseable_volume_deal(**deal_fields)

    persisted, failure = asyncio.run(
        adapter._persist_position_close_fill(
            **_persist_fill_kwargs(signal_id, deal=deal, order=order)
        )
    )

    assert persisted == 0.0
    assert failure is not None and failure.value == "unusable_volume"
    assert _ledger(database) == pytest.approx(10.0)
    assert not _dedupe_key_exists(9001)


def test_an_unparseable_cumulative_volume_does_not_lift_the_close_cap(database) -> None:
    """#721: the closing order's cumulative caps the booking. A garbage cumulative used to
    read as 0.0 = "no cap"; a readable deal volume must not book past an unreadable cap."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})

    persisted, failure = asyncio.run(
        adapter._persist_position_close_fill(
            **_persist_fill_kwargs(
                signal_id,
                deal=_close_deal(),
                order=SimpleNamespace(executedVolume="junk"),
            )
        )
    )

    assert persisted == 0.0
    assert failure is not None and failure.value == "unusable_volume"
    assert _ledger(database) == pytest.approx(10.0)
    assert not _dedupe_key_exists(9001)


def test_the_scan_flags_a_close_deal_with_an_unparseable_volume_instead_of_skipping_it(
    database,
) -> None:
    """#721: ``_reconcile_position_close_deal`` skips a zero-volume deal silently (it is no
    fill). A deal whose volume is present but unreadable is a close the broker reported:
    it is flagged once for the operator, books nothing and does not raise out of the pass."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database, position_orders={POSITION_ID: [_entry_order(signal_id)]}
    )
    deal = _unparseable_volume_deal(
        dealStatus=int(adapter._ProtoOADealStatus.FILLED),
        filledVolume="junk",
        volume="junk",
        closePositionDetail=SimpleNamespace(closedVolume=10),
    )

    booked = asyncio.run(
        adapter._reconcile_position_close_deal(
            deal,
            parent_cache={},
            order_cache={},
            own_order_cache={},
            flagged_deal_ids=set(),
            deferred_close_deals=[],
        )
    )

    assert booked == 0
    flags = _reconciliation_flags(database)
    assert [flag["detail"]["cause"] for flag in flags] == ["unusable_volume"]
    assert _ledger(database) == pytest.approx(10.0)


def test_a_close_with_an_unreadable_symbol_is_refused_not_booked_under_a_fake_symbol(
    database,
) -> None:
    """#544: a close deal that names no symbol (and no order or submit-time map
    entry can name it) is reported as ``unusable_symbol`` rather than booked
    against a guessed symbol; its dedupe key stays free."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    deal = _close_deal()
    deal.symbolId = 0
    kwargs = _persist_fill_kwargs(signal_id, deal=deal)
    kwargs["order_id"] = None

    persisted, failure = asyncio.run(adapter._persist_position_close_fill(**kwargs))

    assert persisted == 0.0
    assert failure is not None and failure.value == "unusable_symbol"
    assert _ledger(database) == pytest.approx(10.0)
    assert not _dedupe_key_exists(9001)


def test_a_close_with_an_epoch_zero_timestamp_is_refused_not_booked_at_1970(
    database,
) -> None:
    """#544: a close deal whose execution time reads 0 is reported as
    ``unusable_timestamp`` - the ledger is ordered by fill time, so an invented
    epoch stamp would be uncorrectable - and its dedupe key stays free."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    deal = _close_deal(timestamp_ms=0)
    deal.utcLastUpdateTimestamp = 0

    persisted, failure = asyncio.run(
        adapter._persist_position_close_fill(**_persist_fill_kwargs(signal_id, deal=deal))
    )

    assert persisted == 0.0
    assert failure is not None and failure.value == "unusable_timestamp"
    assert _ledger(database) == pytest.approx(10.0)
    assert not _dedupe_key_exists(9001)
    assert _execution_rows_for_close(signal_id) == []


def _execution_rows_for_close(signal_id: str) -> list[Any]:
    with _db_core.get_session() as session:
        return list(
            session.exec(
                select(LiveExecutionModel).where(
                    LiveExecutionModel.signal_id == broker_close_signal_id(signal_id)
                )
            ).all()
        )


@pytest.mark.parametrize(
    ("what", "expected_cause"),
    [
        ("volume", "unusable_volume"),
        ("timestamp", "unusable_timestamp"),
    ],
)
def test_a_stream_close_with_an_unusable_volume_or_timestamp_is_flagged_with_its_cause(
    database, what: str, expected_cause: str
) -> None:
    """#544: through the stream path an unusable close is retained for
    reconciliation (``ValueError``) and the durable flag names the exact cause
    instead of a generic refusal."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    if what == "volume":
        order = _closing_order(volume=0.0)
        deal = _close_deal(volume=0.0)
    else:
        order = _closing_order()
        order.utcLastUpdateTimestamp = 0
        deal = _close_deal(timestamp_ms=0)
        deal.utcLastUpdateTimestamp = 0

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(_event(order, deal)))

    assert _ledger(database) == pytest.approx(10.0)
    assert [f["detail"]["cause"] for f in _reconciliation_flags(database)] == [expected_cause]
    assert not _dedupe_key_exists(9001)


def _scaled_adapter(database, signal_id: str, *, volume_per_qty: float) -> CTraderLiveAdapter:
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    adapter._symbol_props["AAPL"] = SymbolScale(
        volume_per_qty=volume_per_qty,
        price_digits=2,
        min_volume=1,
        lot_size=100.0,
        source="test",
    )
    return adapter


def test_a_close_volume_is_converted_to_qty_with_the_symbols_volume_per_qty(
    database,
) -> None:
    """#544: the fixtures elsewhere use ``volume_per_qty=1.0``, where a missing
    conversion is invisible. At 100 broker units per qty a 400-unit close is 4
    qty and leaves 6 in the ledger (the parent-remaining cap cannot mask a
    partial close)."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _scaled_adapter(database, signal_id, volume_per_qty=100.0)
    deal = _close_deal(volume=400.0)

    persisted, failure = asyncio.run(
        adapter._persist_position_close_fill(**_persist_fill_kwargs(signal_id, deal=deal))
    )

    assert failure is None
    assert persisted == pytest.approx(4.0)
    assert _ledger(database) == pytest.approx(6.0)


def test_the_closing_orders_cumulative_cap_is_converted_with_the_same_scale(
    database,
) -> None:
    """#544: the per-order cumulative cap is a quantity too. A deal slice of
    600 units (6 qty) on an order that has executed only 400 units (4 qty) at
    100 units per qty books 4; an unconverted cap (400 qty) would book all 6."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _scaled_adapter(database, signal_id, volume_per_qty=100.0)
    deal = _close_deal(volume=600.0)
    order = _closing_order(volume=400.0)

    persisted, failure = asyncio.run(
        adapter._persist_position_close_fill(
            **_persist_fill_kwargs(signal_id, deal=deal, order=order)
        )
    )

    assert failure is None
    assert persisted == pytest.approx(4.0)
    assert _ledger(database) == pytest.approx(6.0)


# ─── flag deduplication ───────────────────────────────────────────────────────


def _count_flagged_deal_id_lookups(monkeypatch: pytest.MonkeyPatch, known: set[int]) -> list[int]:
    from live_runner.reconciliation import ctrader_scan as scan_module

    calls: list[int] = []

    def lookup(_account_id: str) -> set[int]:
        calls.append(1)
        return set(known)

    monkeypatch.setattr(scan_module, "list_live_ledger_reconciliation_deal_ids", lookup)
    return calls


def test_a_deal_flagged_before_this_process_is_remembered_not_requeried(
    database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#544: once the durable flag set says a deal is already flagged, the
    in-memory set remembers it - the next flag attempt for the same deal costs
    no database lookup and writes no second audit row."""
    adapter = _adapter(database)
    lookups = _count_flagged_deal_id_lookups(monkeypatch, {7001})

    for _ in range(3):
        adapter._flag_ledger_reconciliation(
            "AAPL", "no_opening_order", {"deal_id": 7001, "position_id": POSITION_ID}
        )

    assert len(lookups) == 1
    assert 7001 in adapter._flagged_broker_close_deals
    assert _reconciliation_flags(database) == []


def test_a_deal_flagged_by_this_process_is_not_flagged_again_even_if_the_durable_lookup_fails(
    database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#544: when the durable flagged-deal lookup fails, the pass runs with an
    empty set ("flags are not deduplicated this pass"). The in-memory set is
    then the only guard against re-flagging the same transient deal on every
    pass - one audit row, however many passes."""
    from live_runner.reconciliation import ctrader_scan as scan_module

    _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database, position_orders={POSITION_ID: []}, deal_list=[_close_deal(deal_id=9201)]
    )

    def failing_lookup(_account_id: str) -> set[int]:
        raise RuntimeError("flag lookup down")

    monkeypatch.setattr(scan_module, "list_live_ledger_reconciliation_deal_ids", failing_lookup)

    for _ in range(3):
        asyncio.run(adapter.reconcile_executions())

    assert [f["detail"]["deal_id"] for f in _reconciliation_flags(database)] == [9201]
    assert 9201 in adapter._flagged_broker_close_deals


def test_a_close_with_no_deal_id_is_flagged_every_time_it_is_seen(database) -> None:
    """#544: a deal with no id cannot be deduplicated, so every sighting is
    flagged (the in-memory set must not swallow id ``0``)."""
    adapter = _adapter(database)

    for _ in range(2):
        adapter._flag_ledger_reconciliation(
            "AAPL", "no_position_id", {"deal_id": 0, "position_id": 0}
        )
        adapter._flag_ledger_reconciliation(
            "AAPL", "no_position_id", {"deal_id": None, "position_id": 0}
        )

    assert len(_reconciliation_flags(database)) == 4
    assert adapter._flagged_broker_close_deals == set()


def test_a_booked_deal_does_not_resolve_a_flag_that_names_no_deal_id(database) -> None:
    """#544: ``_resolve_booked_ledger_flag`` resolves the account:symbol target
    only when EVERY outstanding flag names a booked deal. A sibling flag with
    no deal id proves nothing, so the target stays unresolved."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _adapter(database, position_orders={POSITION_ID: [_entry_order(signal_id)]})
    asyncio.run(
        adapter._persist_position_close_fill(
            **_persist_fill_kwargs(signal_id, deal=_close_deal(deal_id=9401))
        )
    )
    adapter._flag_ledger_reconciliation(
        "AAPL", "record_refused", {"deal_id": 9401, "position_id": POSITION_ID}
    )
    adapter._flag_ledger_reconciliation(
        "AAPL", "record_refused", {"position_id": POSITION_ID}  # no deal id at all
    )

    asyncio.run(
        adapter._resolve_booked_ledger_flag(
            "AAPL", 9401, parent_signal_id=signal_id, persisted_qty=10.0
        )
    )

    assert _resolved_flag_rows(database) == []
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == [f"{ACCOUNT}:AAPL"]


# ─── the already-booked skip ──────────────────────────────────────────────────


def _reconcile_one_deal(adapter: CTraderLiveAdapter, deal: Any, *, flagged: set[int]) -> int:
    return asyncio.run(
        adapter._reconcile_position_close_deal(
            deal,
            parent_cache={},
            order_cache={},
            own_order_cache={},
            flagged_deal_ids=flagged,
            deferred_close_deals=[],
        )
    )


def test_an_already_booked_deal_is_skipped_before_attribution_and_broker_reads(
    database,
) -> None:
    """#544: the dedupe check in the reconcile pass runs BEFORE parent
    attribution. A deal the ledger already holds must not be re-flagged as an
    unattributable close because its opener can no longer be read, and must
    not cost an order-list read."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database, position_orders={POSITION_ID: [_entry_order(signal_id)]}
    )
    asyncio.run(
        adapter._persist_position_close_fill(
            **_persist_fill_kwargs(signal_id, deal=_close_deal(deal_id=9501))
        )
    )
    assert _dedupe_key_exists(9501)

    second = _reconcilable_adapter(database, position_orders={POSITION_ID: []})
    recovered = _reconcile_one_deal(second, _close_deal(deal_id=9501), flagged=set())

    assert recovered == 0
    assert _order_list_requests(second) == []
    assert _reconciliation_flags(database) == []


def test_an_already_booked_deal_still_flagged_resolves_its_stale_flag(database) -> None:
    """#544: the early already-booked skip is also where a stale flag on that
    deal is superseded as resolved-by-booking (the flag set the pass loaded
    names the deal, and the ledger now holds it)."""
    signal_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database, position_orders={POSITION_ID: [_entry_order(signal_id)]}
    )
    adapter._flag_ledger_reconciliation(
        "AAPL", "record_refused", {"deal_id": 9502, "position_id": POSITION_ID}
    )
    asyncio.run(
        adapter._persist_position_close_fill(
            **_persist_fill_kwargs(signal_id, deal=_close_deal(deal_id=9502))
        )
    )

    recovered = _reconcile_one_deal(adapter, _close_deal(deal_id=9502), flagged={9502})

    assert recovered == 0
    assert len(_resolved_flag_rows(database)) == 1
    assert list_unresolved_ledger_reconciliation_flags(ACCOUNT) == []


# ─── scan ranges and cursor ───────────────────────────────────────────────────

HOUR_MS = 60 * 60 * 1000


def test_scan_ranges_that_share_an_edge_merge_but_a_one_ms_gap_does_not(database) -> None:
    """#544: ``[from, to)`` ranges abutting at a boundary merge into one scan
    request; a 1 ms gap keeps them apart (a deal stamped inside the gap must
    still be covered by exactly one of the two)."""
    adapter = _adapter(database)

    assert adapter._merge_scan_ranges([[0, 10], [10, 20]]) == [[0, 20]]
    assert adapter._merge_scan_ranges([[10, 20], [0, 10]]) == [[0, 20]]
    assert adapter._merge_scan_ranges([[0, 10], [11, 20]]) == [[0, 10], [11, 20]]


def test_abutting_pending_ranges_from_the_cursor_are_scanned_as_one_range(database) -> None:
    """#544: the persisted cursor's pending ranges are merged with the same
    shared-edge rule before scanning, so two abutting leftovers cost one
    deal-list window, not two."""
    adapter = _adapter(database)
    now_ms = int(time.time() * 1000)
    floor_ms = now_ms - 7 * 24 * HOUR_MS
    start = now_ms - 3 * 24 * HOUR_MS
    state = {
        "top_ms": now_ms + 10_000,  # no fresh gap above the cursor
        "floor_ms": 1,  # no reopened band below it
        "pending": [[start, start + 2 * HOUR_MS], [start + 2 * HOUR_MS, start + 5 * HOUR_MS]],
    }
    from live_runner.accounts_store import set_live_adapter_state
    from live_runner.reconciliation.ctrader_scan import BROKER_CLOSE_SCAN_STATE_KEY

    set_live_adapter_state(ACCOUNT, BROKER_CLOSE_SCAN_STATE_KEY, state)

    pending = asyncio.run(
        adapter._broker_close_scan_pending_ranges(floor_ms=floor_ms, now_ms=now_ms)
    )

    assert pending == [[start, start + 5 * HOUR_MS]]


def test_a_flagged_window_with_no_deal_id_is_never_dropped_as_booked() -> None:
    """#544: ``broker_close_scan_pending_ranges`` drops a flagged retry window
    only for a positive deal id the ledger holds; a window whose flag names no
    deal (id 0) is retried even if ``0`` somehow sits in the booked set."""
    from live_runner.reconciliation.ctrader_scan import broker_close_scan_pending_ranges

    state = {"top_ms": 1_000_000, "floor_ms": 1}
    flagged = [(0, [100, 200]), (5, [300, 400])]

    pending = broker_close_scan_pending_ranges(
        state, flagged, {0, 5}, floor_ms=1, now_ms=1_000_000
    )

    assert [100, 200] in pending
    assert [300, 400] not in pending


def test_deal_retry_ranges_use_the_scan_window_for_an_undated_deal_and_the_band_for_an_unknown_one(
    database,
) -> None:
    """#544: a failed deal re-queues the narrow window around its own
    timestamp; one without a readable timestamp falls back to the (copied)
    scan window that returned it, and with no window on record to the whole
    scanned band rather than being lost."""
    adapter = _adapter(database)
    dated = _close_deal(deal_id=1, timestamp_ms=T1_MS)
    undated = _close_deal(deal_id=2, timestamp_ms=0)
    undated.utcLastUpdateTimestamp = 0
    unknown = _close_deal(deal_id=3, timestamp_ms=0)
    unknown.utcLastUpdateTimestamp = 0
    scanned = [T0_MS, T0_MS + 7 * 24 * HOUR_MS]
    margin = 5 * 60 * 1000

    ranges = adapter._broker_close_deal_retry_ranges(
        [dated, undated, unknown],
        {id(dated): [1, 2], id(undated): scanned},
        floor_ms=T0_MS - 1000,
        now_ms=T1_MS + 1000,
    )

    assert ranges[0] == [T1_MS - margin, T1_MS + margin]
    assert ranges[1] == scanned
    assert ranges[1] is not scanned
    assert ranges[2] == [T0_MS - 1000, T1_MS + 1000]


def test_a_late_deal_below_the_previous_covered_top_is_caught_by_the_cursor_overlap(
    database,
) -> None:
    """#544: broker-side visibility lag - a deal stamped 30 minutes BEFORE the
    previous pass's covered top, but only shown by the deal list afterwards -
    is still read on the next pass (overlap is one hour) and booked."""
    signal_id = _persist_entry(database, qty=10.0)
    first = _reconcilable_adapter(
        database, position_orders={POSITION_ID: [_entry_order(signal_id)]}, deal_list=[]
    )
    asyncio.run(first.reconcile_executions())
    covered_top_ms = max(to_ms for _, to_ms in _deal_windows(first))
    assert _ledger(database) == pytest.approx(10.0)

    late = _close_deal(deal_id=9601, timestamp_ms=covered_top_ms - HOUR_MS // 2)
    second = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(signal_id)]},
        deal_list=[late],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    asyncio.run(second.reconcile_executions())

    assert _ledger(database) == pytest.approx(0.0)
    assert min(from_ms for from_ms, _ in _deal_windows(second)) == covered_top_ms - HOUR_MS


def test_the_reconcile_floor_and_order_window_reach_one_day_before_the_oldest_open_lot(
    database,
) -> None:
    """#544: an open lot's opener can predate the lot's own timestamp, so both
    the deal-list floor and the opening-order window start exactly 24 hours
    before the oldest open lot (asserted with literals, so editing the margin
    constant cannot move the expectation with it)."""
    lot_at = datetime.now(timezone.utc) - timedelta(days=10)
    lot_ms = int(lot_at.timestamp() * 1000)
    signal_id = _persist_entry(database, qty=10.0, at=lot_at)
    adapter = _reconcilable_adapter(
        database, position_orders={POSITION_ID: [_entry_order(signal_id)]}, deal_list=[]
    )

    asyncio.run(adapter.reconcile_executions())
    order_from_ms, _order_to_ms = asyncio.run(adapter._broker_close_order_window())

    assert min(from_ms for from_ms, _ in _deal_windows(adapter)) == lot_ms - 24 * HOUR_MS
    assert order_from_ms == lot_ms - 24 * HOUR_MS


def _pending_cursor(ranges: list[list[int]]) -> dict[str, Any]:
    return {"top_ms": int(time.time() * 1000) + 3_600_000, "floor_ms": 1, "pending": ranges}


def _scan_with_cursor(
    database, ranges: list[list[int]], *, fail: Any
) -> tuple[CTraderLiveAdapter, list[list[int]]]:
    """Run one reconcile pass over ``ranges`` pending on the cursor; return the
    adapter and the pending ranges persisted afterwards."""
    from live_runner.accounts_store import get_live_adapter_state, set_live_adapter_state
    from live_runner.reconciliation.ctrader_scan import BROKER_CLOSE_SCAN_STATE_KEY

    _persist_entry(database, qty=10.0)
    set_live_adapter_state(ACCOUNT, BROKER_CLOSE_SCAN_STATE_KEY, _pending_cursor(ranges))
    adapter = _reconcilable_adapter(database, deal_list=[], deal_list_fail_predicate=fail)
    asyncio.run(adapter.reconcile_executions())
    state = get_live_adapter_state(ACCOUNT, BROKER_CLOSE_SCAN_STATE_KEY) or {}
    return adapter, state["pending"]


def _five_disjoint_ranges() -> list[list[int]]:
    now_ms = int(time.time() * 1000)
    base = now_ms - 5 * 24 * HOUR_MS
    return [[base + i * 12 * HOUR_MS, base + i * 12 * HOUR_MS + HOUR_MS] for i in range(5)]


def test_the_scan_stops_after_three_consecutive_failed_ranges(database) -> None:
    """#544: a flapping broker ends the pass at the third consecutive failed
    deal-list range - exactly three requests - and every range stays pending
    for the next pass."""
    ranges = _five_disjoint_ranges()

    adapter, pending = _scan_with_cursor(database, ranges, fail=lambda _f, _t: True)

    assert len(_deal_windows(adapter)) == 3
    assert sorted(pending) == sorted(ranges)


def test_a_success_between_failures_resets_the_consecutive_failure_count(database) -> None:
    """#544: failures only stop the scan when CONSECUTIVE. With the third range
    succeeding, two failures + success + two failures never reaches three in a
    row, so all five ranges are requested (newest range first)."""
    ranges = _five_disjoint_ranges()
    newest_first = sorted(ranges, key=lambda pair: pair[1], reverse=True)
    succeeding = newest_first[2]

    adapter, pending = _scan_with_cursor(
        database,
        ranges,
        fail=lambda from_ms, _to_ms: not (succeeding[0] <= from_ms < succeeding[1]),
    )

    assert len(_deal_windows(adapter)) == 5
    assert sorted(pending) == sorted(r for r in ranges if r != succeeding)


@pytest.mark.parametrize("cached", [0.5, None])
def test_a_reconciled_position_close_carries_the_cached_pip_value(database, cached) -> None:
    """#784: the scan stamps the close with what the cache holds, NULL if cold."""
    entry_id = _persist_entry(database, qty=10.0)
    adapter = _reconcilable_adapter(
        database,
        position_orders={POSITION_ID: [_entry_order(entry_id)]},
        deal_list=[_close_deal()],
        order_details={CLOSE_ORDER_ID: _closing_order()},
    )
    if cached is not None:
        adapter._note_pip_value_for_ledger("AAPL", cached)

    asyncio.run(adapter.reconcile_executions())

    rows = _signal_execution_rows(database, broker_close_signal_id(entry_id))
    assert [row.pip_value for row in rows] == [cached]
