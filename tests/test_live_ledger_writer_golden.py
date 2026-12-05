"""Golden tests for the shared live-ledger writer move (improvement-run G02).

Both live adapters persist fills, book broker-side closes, set
``ledger_reconciliation_required`` flags and derive dedupe keys. G02 moves
those writes into ``live_runner/ledger/writer.py`` as a pure move: every row
this file pins must be byte-identical before and after the refactor.

The tests drive the adapters' real seams - Alpaca's ``_on_trade_update`` and
cTrader's ``_persist_execution_event`` - against the isolated tmp DB, never the
live one. Each case pins the exact ``live_executions`` rows (dedupe key,
quantity, price verdict, commission, order context) and the exact audit
``cause`` strings, because a changed dedupe key silently detaches new fills
from the rows already stored.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlmodel import select

from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.control_state import list_live_control_audit
from live_runner.ctrader_adapter import (
    CTraderApiError,
    CTraderLiveAdapter,
    SymbolScale,
    _PositionOrdersUnreadableRetentionError,
)
from live_runner.ledger import writer as ledger_writer
from live_runner.ledger.store import (
    LEDGER_RECONCILIATION_AUDIT_ACTION,
    broker_close_signal_id,
)
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveExecutionModel,
    LiveSignalModel,
)
from shared.fill_keys import canonical_utc_timestamp
from shared.models import LiveExecution, LiveSignal
from tests.builders import make_live_signal
from tests.conftest import seed_live_deployments

# ─── shared fixtures ─────────────────────────────────────────────────────────

T0 = datetime(2026, 7, 15, 10, 0, 0, tzinfo=timezone.utc)
T0_ISO = "2026-07-15T10:00:00Z"
T0_MS = int(T0.timestamp() * 1000)
T1 = datetime(2026, 7, 15, 14, 30, 0, tzinfo=timezone.utc)
T1_MS = int(T1.timestamp() * 1000)

ALPACA_ACCOUNT = "alpaca-ledger-golden"
ALPACA_DEP = "aaaa0000-0000-4000-8000-aaaaaaaaaaaa"
CTRADER_ACCOUNT = "ctrader-ledger-golden"
CTRADER_DEP = "bbbb0000-0000-4000-8000-bbbbbbbbbbbb"


def _execution_rows(database) -> list[dict[str, Any]]:
    """Every ``live_executions`` row as a plain dict, in insertion order."""

    with _db_core.get_session() as session:
        rows = session.exec(select(LiveExecutionModel)).all()
        return [
            {
                "signal_id": str(row.signal_id),
                "actual_price": row.actual_price,
                "actual_price_observed": row.actual_price_observed,
                "filled_qty": row.filled_qty,
                "commission": row.commission,
                "timestamp": row.timestamp,
                "broker_order_id": row.broker_order_id,
                "dedupe_key": row.dedupe_key,
                "broker_fill_id": row.broker_fill_id,
                "broker_position_id": getattr(row, "broker_position_id", None),
                "order_type": row.order_type,
                "requested_qty": row.requested_qty,
            }
            for row in rows
        ]


def _audit_flags(database, account_id: str) -> list[dict[str, Any]]:
    """``ledger_reconciliation_required`` audit rows for one account."""

    return [
        row
        for row in list_live_control_audit(limit=500)
        if row["action"] == LEDGER_RECONCILIATION_AUDIT_ACTION
        and str((row["detail"] or {}).get("account_id") or "") == account_id
    ]


# ─── Alpaca harness ──────────────────────────────────────────────────────────


@pytest.fixture
def alpaca_db(isolated_db):
    db = isolated_db[0]
    seed_live_deployments(db, [ALPACA_DEP], account_id=ALPACA_ACCOUNT)
    return db


def _alpaca_signal_only(database, *, action: str = "buy") -> str:
    """A persisted entry signal with no recorded fill yet."""
    signal = make_live_signal(
        deployment_id=ALPACA_DEP,
        symbol="AAPL",
        action=action,
        theoretical_price=100.0,
        timestamp=T0,
        metadata={"broker_order_id": "order-parent-1"},
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    return signal_id


def _alpaca_signal(database, *, action: str = "buy", qty: float = 10.0) -> str:
    """A persisted entry signal, filled at the broker and recorded."""
    signal = make_live_signal(
        deployment_id=ALPACA_DEP,
        symbol="AAPL",
        action=action,
        theoretical_price=100.0,
        timestamp=T0,
        metadata={"broker_order_id": "order-parent-1"},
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
            timestamp=T0,
            broker_order_id="order-parent-1",
            dedupe_key="alpaca:test:entry",
        )
    )
    return signal_id


def _alpaca_adapter() -> AlpacaLiveAdapter:
    adapter = AlpacaLiveAdapter(
        api_key="key",
        secret_key="secret",
        paper=True,
        account_id=ALPACA_ACCOUNT,
    )
    adapter._connected = True
    adapter._trading_client = SimpleNamespace()
    return adapter


def _alpaca_order(
    *,
    order_id: str,
    client_order_id: str,
    status: str = "filled",
    order_type: str = "market",
    side: str = "buy",
    filled_qty: float = 10.0,
    qty: float = 10.0,
    avg_price: float = 100.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=order_id,
        client_order_id=client_order_id,
        status=status,
        symbol="AAPL",
        order_type=order_type,
        side=side,
        qty=qty,
        filled_qty=filled_qty,
        filled_avg_price=avg_price,
        filled_at=T0_ISO,
        updated_at=T0_ISO,
        asset_class="us_equity",
    )


def _alpaca_update(
    order: SimpleNamespace,
    *,
    event: str = "fill",
    qty: float = 10.0,
    fill_price: float = 100.0,
    execution_id: str = "",
    timestamp: str = T0_ISO,
) -> SimpleNamespace:
    return SimpleNamespace(
        event=event,
        order=order,
        qty=qty,
        fill_price=fill_price,
        execution_id=execution_id,
        timestamp=timestamp,
    )


# ─── Alpaca: fills ───────────────────────────────────────────────────────────


def test_alpaca_fill_persists_the_exact_execution_row(alpaca_db) -> None:
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    order_id = "11111111-aaaa-4bbb-8ccc-000000000001"
    update = _alpaca_update(
        _alpaca_order(order_id=order_id, client_order_id=signal_id),
        execution_id="exec-golden-1",
    )

    asyncio.run(adapter._on_trade_update(update))

    rows = _execution_rows(alpaca_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["signal_id"] == signal_id
    assert row["dedupe_key"] == "alpaca:exec:exec-golden-1"
    assert row["broker_order_id"] == order_id
    assert row["filled_qty"] == pytest.approx(10.0)
    assert row["actual_price"] == pytest.approx(100.0)
    assert row["actual_price_observed"] == "observed"
    assert row["commission"] == pytest.approx(0.0)
    assert row["order_type"] == "market"
    assert row["requested_qty"] == pytest.approx(10.0)
    assert row["broker_fill_id"] is None


def test_alpaca_partial_fill_persists_the_event_slice(alpaca_db) -> None:
    """A ``partial_fill`` stores the event's own qty under the cumulative key."""
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    order_id = "11111111-aaaa-4bbb-8ccc-000000000002"
    update = _alpaca_update(
        _alpaca_order(order_id=order_id, client_order_id=signal_id, filled_qty=4.0, qty=10.0),
        event="partial_fill",
        qty=4.0,
        execution_id="",
    )

    asyncio.run(adapter._on_trade_update(update))

    rows = _execution_rows(alpaca_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["dedupe_key"] == f"alpaca:order:{order_id}:partial_fill:cum:4.00000000"
    assert row["filled_qty"] == pytest.approx(4.0)


def test_alpaca_two_distinct_fills_same_price_qty_time_stay_two_rows(alpaca_db) -> None:
    """Two fills agreeing on price, qty and timestamp differ only by execution id."""
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    order_id = "11111111-aaaa-4bbb-8ccc-000000000003"
    order = _alpaca_order(order_id=order_id, client_order_id=signal_id, filled_qty=10.0)

    for exec_id in ("exec-same-a", "exec-same-b"):
        asyncio.run(
            adapter._on_trade_update(
                _alpaca_update(order, qty=5.0, fill_price=100.0, execution_id=exec_id)
            )
        )

    rows = _execution_rows(alpaca_db)
    assert sorted(row["dedupe_key"] for row in rows) == [
        "alpaca:exec:exec-same-a",
        "alpaca:exec:exec-same-b",
    ]
    assert sorted(row["filled_qty"] for row in rows) == [
        pytest.approx(5.0),
        pytest.approx(5.0),
    ]


def test_alpaca_replayed_fill_dedupes_to_one_row(alpaca_db) -> None:
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    order_id = "11111111-aaaa-4bbb-8ccc-000000000004"
    update = _alpaca_update(
        _alpaca_order(order_id=order_id, client_order_id=signal_id),
        execution_id="exec-replay",
    )

    asyncio.run(adapter._on_trade_update(update))
    asyncio.run(adapter._on_trade_update(update))

    rows = _execution_rows(alpaca_db)
    assert len(rows) == 1
    assert rows[0]["dedupe_key"] == "alpaca:exec:exec-replay"


# ─── Alpaca: broker-side close (bracket leg) ─────────────────────────────────


def test_alpaca_leg_close_books_the_exact_close_row(alpaca_db) -> None:
    signal_id = _alpaca_signal(alpaca_db)
    adapter = _alpaca_adapter()
    leg_order_id = "11111111-aaaa-4bbb-8ccc-000000000005"
    adapter._bracket_leg_order_id_to_signal_id[leg_order_id] = signal_id
    update = _alpaca_update(
        _alpaca_order(
            order_id=leg_order_id,
            client_order_id=signal_id,
            order_type="stop",
            side="sell",
            filled_qty=6.0,
            qty=10.0,
            avg_price=95.0,
        ),
        qty=6.0,
        fill_price=95.0,
    )

    asyncio.run(adapter._on_trade_update(update))


    with _db_core.get_session() as session:
        close_signal = session.get(LiveSignalModel, broker_close_signal_id(signal_id))
    assert close_signal is not None
    rows = _execution_rows(alpaca_db)
    leg_rows = [row for row in rows if row["signal_id"] == broker_close_signal_id(signal_id)]
    assert len(leg_rows) == 1
    row = leg_rows[0]
    assert row["dedupe_key"] == f"alpaca:order:{leg_order_id}:leg:cum:6.00000000"
    assert row["broker_order_id"] == leg_order_id
    assert row["filled_qty"] == pytest.approx(6.0)
    assert row["actual_price"] == pytest.approx(95.0)
    assert row["order_type"] == "stop"


# ─── Alpaca: reconciliation flag causes ──────────────────────────────────────


def test_alpaca_foreign_order_fill_flags_with_its_cause(alpaca_db) -> None:
    """A UUID client order id naming no signal on this account flags, never books."""
    _alpaca_signal(alpaca_db)
    adapter = _alpaca_adapter()
    unknown_signal = "99999999-9999-4999-8999-999999999999"
    update = _alpaca_update(
        _alpaca_order(
            order_id="11111111-aaaa-4bbb-8ccc-000000000006",
            client_order_id=unknown_signal,
        )
    )

    asyncio.run(adapter._on_trade_update(update))

    flags = _audit_flags(alpaca_db, ALPACA_ACCOUNT)
    assert len(flags) == 1
    detail = flags[0]["detail"]
    assert detail["cause"] == "alpaca_foreign_order_fill"
    assert detail["symbol"] == "AAPL"
    # Only the seeded entry row exists - the foreign fill wrote nothing.
    assert len(_execution_rows(alpaca_db)) == 1


def test_alpaca_reprotect_fill_flags_with_its_cause(alpaca_db) -> None:
    """A ``-reprotect`` client order id that verifies to no entry flags."""
    _alpaca_signal(alpaca_db)
    adapter = _alpaca_adapter()
    update = _alpaca_update(
        _alpaca_order(
            order_id="11111111-aaaa-4bbb-8ccc-000000000007",
            client_order_id="not-a-uuid-reprotect-marker",
        )
    )

    asyncio.run(adapter._on_trade_update(update))

    flags = _audit_flags(alpaca_db, ALPACA_ACCOUNT)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "alpaca_reprotect_fill_unattributed"
    assert len(_execution_rows(alpaca_db)) == 1


def test_alpaca_flatten_fill_flags_with_its_cause(alpaca_db) -> None:
    """A fill of a remembered flatten order flags at WARNING's audit row."""
    _alpaca_signal(alpaca_db)
    adapter = _alpaca_adapter()
    flatten_order_id = "11111111-aaaa-4bbb-8ccc-000000000008"
    adapter._flatten_order_ids[flatten_order_id] = None
    update = _alpaca_update(
        _alpaca_order(
            order_id=flatten_order_id,
            client_order_id="broker-generated-flatten-id",
            order_type="market",
            side="sell",
        )
    )

    asyncio.run(adapter._on_trade_update(update))

    flags = _audit_flags(alpaca_db, ALPACA_ACCOUNT)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "alpaca_flatten_fill"
    assert len(_execution_rows(alpaca_db)) == 1


# ─── Alpaca: order reconcile ─────────────────────────────────────────────────


def test_alpaca_reconciled_fill_persists_the_exact_execution_row(alpaca_db) -> None:
    """The missed-fill backfill books ``alpaca:order:{id}:reconciled:{qty}``."""
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    broker_order_id = "9e107d9d-372b-4c81-9d9f-9e107d9d372b"
    order = SimpleNamespace(
        id=broker_order_id,
        client_order_id=signal_id,
        status="filled",
        symbol="AAPL",
        order_type="market",
        side="buy",
        qty="25",
        filled_qty="25",
        filled_avg_price="101.5",
        filled_at=T0_ISO,
        updated_at=T0_ISO,
        asset_class="us_equity",
    )
    adapter._trading_client = SimpleNamespace(
        get_order_by_id=lambda *a, **k: order,
        get_order_by_client_id=lambda _cid: order,
    )

    recovered = asyncio.run(adapter._reconcile_signal_fill(signal_id))

    assert recovered == 1
    rows = _execution_rows(alpaca_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["signal_id"] == signal_id
    assert row["dedupe_key"] == f"alpaca:order:{broker_order_id}:reconciled:25.0"
    assert row["broker_order_id"] == broker_order_id
    assert row["broker_fill_id"] is None
    assert row["filled_qty"] == pytest.approx(25.0)
    assert row["actual_price"] == pytest.approx(101.5)
    assert row["actual_price_observed"] == "derived"
    assert row["commission"] == 0.0
    # SQLite stores the instant naive; the wall time is still T0 UTC.
    assert row["timestamp"] == T0.replace(tzinfo=None)
    assert row["order_type"] == "market"
    assert row["requested_qty"] == pytest.approx(25.0)


def test_alpaca_reconcile_writes_nothing_when_the_broker_cumulative_does_not_grow(
    alpaca_db,
) -> None:
    """A broker cumulative at or below the local fill persists no row: the
    reconcile path can only ever reach ``record_fill`` with a positive
    cumulative, so the plain insert is unreachable there."""
    signal_id = _alpaca_signal(alpaca_db, qty=10.0)
    adapter = _alpaca_adapter()
    order = SimpleNamespace(
        id="9e107d9d-372b-4c81-9d9f-9e107d9d372b",
        client_order_id=signal_id,
        status="filled",
        symbol="AAPL",
        order_type="market",
        side="buy",
        qty="10",
        filled_qty="10",
        filled_avg_price="101.5",
        filled_at=T0_ISO,
        updated_at=T0_ISO,
        asset_class="us_equity",
    )
    adapter._trading_client = SimpleNamespace(
        get_order_by_id=lambda *a, **k: order,
        get_order_by_client_id=lambda _cid: order,
    )

    recovered = asyncio.run(adapter._reconcile_signal_fill(signal_id))

    assert recovered == 0
    rows = _execution_rows(alpaca_db)
    assert len(rows) == 1
    assert rows[0]["dedupe_key"] == "alpaca:test:entry"


def test_alpaca_reconcile_with_nonpositive_cumulative_stores_nothing(
    alpaca_db, monkeypatch
) -> None:
    """The reconcile site's ``require_cumulative`` wiring, pinned end to end.

    A negative local fill is impossible in production, but it forces the
    state the flag exists for: ``missing_filled_qty`` is positive while the
    broker cumulative is ``0``, so the write is reached with a non-positive
    cumulative. Without ``require_cumulative=True`` at the call site the
    plain ``save_live_execution`` stores a phantom row; with it the
    cumulative save refuses and nothing is written.
    """
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    broker_order_id = "9e107d9d-372b-4c81-9d9f-9e107d9d372b"
    order = SimpleNamespace(
        id=broker_order_id,
        client_order_id=signal_id,
        status="filled",
        symbol="AAPL",
        order_type="market",
        side="buy",
        qty="0",
        filled_qty="0",
        filled_avg_price="101.5",
        filled_at=T0_ISO,
        updated_at=T0_ISO,
        asset_class="us_equity",
    )
    adapter._trading_client = SimpleNamespace(
        get_order_by_id=lambda *a, **k: order,
        get_order_by_client_id=lambda _cid: order,
    )
    monkeypatch.setattr(
        "live_runner.alpaca_adapter.get_live_signal_filled_qty",
        lambda _signal_id: -5.0,
    )
    record_fill_calls: list[dict[str, Any]] = []
    real_record_fill = ledger_writer.record_fill

    async def spy_record_fill(execution: LiveExecution, **kwargs: Any) -> Any:
        record_fill_calls.append(kwargs)
        return await real_record_fill(execution, **kwargs)

    monkeypatch.setattr(ledger_writer, "record_fill", spy_record_fill)

    recovered = asyncio.run(adapter._reconcile_signal_fill(signal_id))

    assert recovered == 0
    assert _execution_rows(alpaca_db) == []
    # The write was really reached with a non-positive cumulative AND the
    # site passed the flag: without the spy a future clamp of the local fill
    # (or a stale monkeypatch target) could leave this test green while the
    # ``require_cumulative`` wiring is never exercised.
    assert len(record_fill_calls) == 1
    assert record_fill_calls[0]["require_cumulative"] is True
    assert record_fill_calls[0]["cumulative_filled_qty"] == 0.0


# ─── cTrader harness ─────────────────────────────────────────────────────────

CTRADER_SYMBOL_ID = 101
CTRADER_POSITION_ID = 4242
CTRADER_ENTRY_ORDER_ID = 555
CTRADER_CLOSE_ORDER_ID = 777


@pytest.fixture
def ctrader_db(isolated_db):
    db = isolated_db[0]
    seed_live_deployments(db, [CTRADER_DEP], account_id=CTRADER_ACCOUNT)
    return db


def _ctrader_signal_only(database) -> str:
    """A persisted entry signal whose fill the stream never delivered."""
    signal = LiveSignal(
        deployment_id=CTRADER_DEP,
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.2345,
        timestamp=T0,
        metadata={"broker_order_id": str(CTRADER_ENTRY_ORDER_ID)},
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    return signal_id


def _ctrader_entry(database, *, qty: float = 10.0) -> str:
    """One persisted entry signal of the golden deployment, filled and recorded."""
    signal_id = _ctrader_signal_only(database)
    assert database.save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=1.2345,
            actual_price_observed="observed",
            filled_qty=qty,
            commission=0.0,
            timestamp=T0,
            broker_order_id=str(CTRADER_ENTRY_ORDER_ID),
            dedupe_key=f"ctrader:test:entry:{signal_id}",
        )
    )
    return signal_id


class _OrderListReq:
    pass


class _OrderListRes:
    def __init__(self, orders: list[Any]) -> None:
        self.order = list(orders)


class _DealListReq:
    pass


class _DealListRes:
    def __init__(self, deals: list[Any]) -> None:
        self.deal = list(deals)
        self.hasMore = False


class _OrderDetailsReq:
    pass


class _OrderDetailsRes:
    def __init__(self, order: Any = None, deals: list[Any] | None = None) -> None:
        self.order = order
        self.deal = list(deals or [])


def _ctrader_adapter(
    database,
    *,
    position_orders: dict[int, list[Any]] | None = None,
) -> CTraderLiveAdapter:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="12345",
        account_config_id=CTRADER_ACCOUNT,
        demo=True,
    )
    adapter._symbol_name_to_id = {"EURUSD": CTRADER_SYMBOL_ID}
    adapter._order_id_to_symbol[45678] = "EURUSD"
    adapter._symbol_props["EURUSD"] = SymbolScale(
        volume_per_qty=1.0, price_digits=2, min_volume=1, lot_size=100.0, source="test"
    )
    adapter._ProtoOAExecutionType = SimpleNamespace(ORDER_FILLED=1, ORDER_PARTIAL_FILL=2)
    adapter._ProtoOADealStatus = SimpleNamespace(FILLED=2, PARTIALLY_FILLED=3)
    adapter._ProtoOATradeSide = SimpleNamespace(BUY=1, SELL=2)
    adapter._ProtoOAOrderListByPositionIdReq = _OrderListReq
    adapter._ProtoOAOrderListByPositionIdRes = _OrderListRes
    adapter._ProtoOADealListReq = _DealListReq
    adapter._ProtoOADealListRes = _DealListRes
    adapter._ProtoOAOrderDetailsReq = _OrderDetailsReq
    adapter._ProtoOAOrderDetailsRes = _OrderDetailsRes
    orders_by_position = dict(position_orders or {})

    async def fake_send(request: Any, *, timeout_seconds: int = 10, _depth: int = 0) -> Any:
        if isinstance(request, _OrderListReq):
            return _OrderListRes(orders_by_position.get(int(request.positionId), []))
        if isinstance(request, _OrderDetailsReq):
            return _OrderDetailsRes(order=None, deals=[])
        raise AssertionError(f"unexpected broker request {type(request).__name__}")

    adapter._send_request_with_refresh_retry = fake_send  # type: ignore[assignment]
    adapter._broker_close_deal_list_min_interval_seconds = 0.0
    return adapter


def _fill_event(
    *,
    signal_id: str,
    deal_id: int,
    volume: float = 500.0,
    timestamp_ms: int = T0_MS,
    execution_type: int = 1,
    price: float = 1.2345,
    position_id: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        executionType=execution_type,
        order=None,
        deal=SimpleNamespace(
            dealId=deal_id,
            orderId=45678,
            positionId=position_id or 0,
            symbolId=CTRADER_SYMBOL_ID,
            filledVolume=volume,
            volume=volume,
            executionPrice=price,
            executionTimestamp=timestamp_ms,
            utcLastUpdateTimestamp=0,
            commission=0,
        ),
        HasField=lambda field: field == "deal",
    )


def _order_fill_event(
    *, signal_id: str, executed_volume: float, timestamp_ms: int = T0_MS
) -> SimpleNamespace:
    """An order-level fill: no deal, cumulative volume on the order."""
    return SimpleNamespace(
        executionType=2,
        order=SimpleNamespace(
            orderId=45678,
            clientOrderId=signal_id,
            executedVolume=executed_volume,
            utcLastUpdateTimestamp=timestamp_ms,
        ),
        deal=None,
        HasField=lambda field: field == "order",
    )


def _position_order(signal_id: str, *, order_id: int = CTRADER_ENTRY_ORDER_ID) -> SimpleNamespace:
    return SimpleNamespace(
        orderId=order_id,
        clientOrderId=str(signal_id),
        positionId=CTRADER_POSITION_ID,
        closingOrder=False,
        tradeSide=1,
        orderType=1,
        orderStatus=2,
        symbolId=CTRADER_SYMBOL_ID,
        executedVolume=10.0,
        executionPrice=1.2345,
        utcLastUpdateTimestamp=T0_MS,
    )


def _closing_order(
    *, order_id: int = CTRADER_CLOSE_ORDER_ID, volume: float = 10.0
) -> SimpleNamespace:
    return SimpleNamespace(
        orderId=order_id,
        clientOrderId="",
        positionId=CTRADER_POSITION_ID,
        closingOrder=True,
        tradeSide=2,
        orderType=1,
        orderStatus=2,
        symbolId=CTRADER_SYMBOL_ID,
        executedVolume=volume,
        executionPrice=0.95,
        utcLastUpdateTimestamp=T1_MS,
    )


def _close_deal(
    *,
    deal_id: int = 9001,
    order_id: int = CTRADER_CLOSE_ORDER_ID,
    volume: float = 10.0,
    timestamp_ms: int = T1_MS,
    position_id: int | None = CTRADER_POSITION_ID,
    deal_status: int = 2,
) -> SimpleNamespace:
    return SimpleNamespace(
        dealId=deal_id,
        orderId=order_id,
        positionId=position_id,
        symbolId=CTRADER_SYMBOL_ID,
        volume=volume,
        filledVolume=volume,
        dealStatus=deal_status,
        tradeSide=2,
        executionPrice=0.95,
        executionTimestamp=timestamp_ms,
        utcLastUpdateTimestamp=0,
        commission=0,
        closePositionDetail=SimpleNamespace(),
    )


def _close_event(order: Any, deal: Any) -> SimpleNamespace:
    return SimpleNamespace(executionType=1, order=order, deal=deal)


# ─── cTrader: fills ──────────────────────────────────────────────────────────


def test_ctrader_fill_persists_the_exact_execution_row(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    adapter._order_id_to_signal_id[45678] = signal_id

    asyncio.run(adapter._persist_execution_event(_fill_event(signal_id=signal_id, deal_id=1001)))

    rows = _execution_rows(ctrader_db)
    assert len(rows) == 2  # seeded entry + the stream fill
    row = next(r for r in rows if r["dedupe_key"] == "ctrader:deal:1001")
    assert row["signal_id"] == signal_id
    assert row["broker_fill_id"] == 1001
    assert row["broker_order_id"] == "45678"
    assert row["filled_qty"] == pytest.approx(500.0)
    assert row["actual_price"] == pytest.approx(1.2345)
    assert row["actual_price_observed"] == "observed"


def test_ctrader_fill_persists_the_deal_position_id(ctrader_db) -> None:
    """#422: ``deal.positionId`` lands on ``live_executions.broker_position_id``
    so a later exit can pin to the position this entry opened without an
    order-list read."""
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    adapter._order_id_to_signal_id[45678] = signal_id

    asyncio.run(
        adapter._persist_execution_event(
            _fill_event(signal_id=signal_id, deal_id=1001, position_id=42)
        )
    )

    rows = _execution_rows(ctrader_db)
    row = next(r for r in rows if r["dedupe_key"] == "ctrader:deal:1001")
    assert row["broker_position_id"] == 42


def test_ctrader_partial_fill_persists_the_event_slice(ctrader_db) -> None:
    """ORDER_PARTIAL_FILL stores the deal's own slice under the deal key."""
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    adapter._order_id_to_signal_id[45678] = signal_id

    asyncio.run(
        adapter._persist_execution_event(
            _fill_event(signal_id=signal_id, deal_id=1002, volume=200.0, execution_type=2)
        )
    )

    rows = _execution_rows(ctrader_db)
    assert len(rows) == 2
    row = next(r for r in rows if r["dedupe_key"] == "ctrader:deal:1002")
    assert row["filled_qty"] == pytest.approx(200.0)


def test_ctrader_order_level_fill_uses_the_cumulative_key(ctrader_db) -> None:
    """No deal id: the key is the order's cumulative executed volume."""
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)

    asyncio.run(
        adapter._persist_execution_event(
            _order_fill_event(signal_id=signal_id, executed_volume=400.0)
        )
    )

    rows = _execution_rows(ctrader_db)
    assert len(rows) == 2
    row = next(r for r in rows if r["dedupe_key"] == "ctrader:order:45678:cum:400")
    assert row["broker_fill_id"] is None
    # The seeded entry fill already counts 10 toward the order's cumulative
    # volume, so only the missing 390 is stored.
    assert row["filled_qty"] == pytest.approx(390.0)


def test_ctrader_two_distinct_fills_same_price_qty_time_stay_two_rows(ctrader_db) -> None:
    """Equal size, same millisecond, one order: only the deal id separates them."""
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    adapter._order_id_to_signal_id[45678] = signal_id

    for deal_id in (1101, 1102):
        asyncio.run(
            adapter._persist_execution_event(
                _fill_event(signal_id=signal_id, deal_id=deal_id, volume=100.0)
            )
        )

    rows = _execution_rows(ctrader_db)
    new_rows = [r for r in rows if r["dedupe_key"].startswith("ctrader:deal:11")]
    assert sorted(row["dedupe_key"] for row in new_rows) == [
        "ctrader:deal:1101",
        "ctrader:deal:1102",
    ]
    assert sorted(row["filled_qty"] for row in new_rows) == [
        pytest.approx(100.0),
        pytest.approx(100.0),
    ]


def test_ctrader_replayed_fill_dedupes_to_one_row(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    adapter._order_id_to_signal_id[45678] = signal_id
    event = _fill_event(signal_id=signal_id, deal_id=1201)

    asyncio.run(adapter._persist_execution_event(event))
    asyncio.run(adapter._persist_execution_event(event))

    rows = _execution_rows(ctrader_db)
    assert len(rows) == 2
    assert any(row["dedupe_key"] == "ctrader:deal:1201" for row in rows)


def test_ctrader_recovered_deal_persists_the_exact_execution_row(ctrader_db) -> None:
    """The reconcile backfill books the missed deal under ``ctrader:deal:{id}``."""
    signal_id = _ctrader_signal_only(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    deal = SimpleNamespace(
        dealId=8801,
        orderId=45678,
        positionId=None,
        symbolId=CTRADER_SYMBOL_ID,
        volume=500.0,
        filledVolume=500.0,
        dealStatus=2,
        tradeSide=1,
        executionPrice=1.2345,
        executionTimestamp=T0_MS,
        utcLastUpdateTimestamp=0,
        commission=0,
    )
    order = SimpleNamespace(
        orderId=45678,
        executedVolume=500.0,
        utcLastUpdateTimestamp=T0_MS,
    )
    details_res = _OrderDetailsRes(order=order, deals=[deal])

    recovered = asyncio.run(
        adapter._persist_recovered_deals(
            signal_id=signal_id,
            signal_uuid=UUID(signal_id),
            broker_order_id=str(CTRADER_ENTRY_ORDER_ID),
            details_res=details_res,
        )
    )

    assert recovered == 1
    rows = _execution_rows(ctrader_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["signal_id"] == signal_id
    assert row["dedupe_key"] == "ctrader:deal:8801"
    assert row["broker_fill_id"] == 8801
    assert row["broker_order_id"] == str(CTRADER_ENTRY_ORDER_ID)
    assert row["filled_qty"] == pytest.approx(500.0)
    assert row["actual_price"] == pytest.approx(1.2345)
    assert row["actual_price_observed"] == "observed"
    assert row["timestamp"] == T0.replace(tzinfo=None)


# ─── cTrader: broker-side close ──────────────────────────────────────────────


def test_ctrader_position_close_books_the_exact_close_row(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db, qty=10.0)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )

    asyncio.run(adapter._persist_execution_event(_close_event(_closing_order(), _close_deal())))


    close_signal_id = broker_close_signal_id(signal_id)
    rows = _execution_rows(ctrader_db)
    close_rows = [row for row in rows if row["signal_id"] == close_signal_id]
    assert len(close_rows) == 1
    row = close_rows[0]
    assert row["dedupe_key"] == "ctrader:deal:9001"
    assert row["broker_fill_id"] == 9001
    assert row["broker_order_id"] == str(CTRADER_CLOSE_ORDER_ID)
    assert row["filled_qty"] == pytest.approx(10.0)
    assert row["actual_price"] == pytest.approx(0.95)


def test_ctrader_redelivered_close_is_a_skip_not_a_second_row(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db, qty=10.0)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )
    event = _close_event(_closing_order(), _close_deal())

    asyncio.run(adapter._persist_execution_event(event))
    asyncio.run(adapter._persist_execution_event(event))


    close_signal_id = broker_close_signal_id(signal_id)
    close_rows = [row for row in _execution_rows(ctrader_db) if row["signal_id"] == close_signal_id]
    assert len(close_rows) == 1


# ─── cTrader: reconciliation flag causes ─────────────────────────────────────


def _assert_flag(ctrader_db, cause: str) -> None:
    flags = _audit_flags(ctrader_db, CTRADER_ACCOUNT)
    assert len(flags) == 1, flags
    assert flags[0]["detail"]["cause"] == cause


def test_ctrader_foreign_order_fill_flags_with_its_cause(ctrader_db) -> None:
    """A clientOrderId naming no signal on this account flags, never books."""
    adapter = _ctrader_adapter(ctrader_db)
    unknown_signal = "99999999-9999-4999-8999-999999999999"

    asyncio.run(
        adapter._persist_execution_event(
            _order_fill_event(signal_id=unknown_signal, executed_volume=500_000)
        )
    )

    _assert_flag(ctrader_db, "ctrader_foreign_order_fill")
    assert _execution_rows(ctrader_db) == []


def test_ctrader_close_without_position_id_flags_no_position_id(ctrader_db) -> None:
    _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    deal = _close_deal(position_id=None)
    deal.positionId = 0
    order = _closing_order()
    order.positionId = 0

    pending = adapter._persist_execution_event(_close_event(order, deal))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "no_position_id")


def test_ctrader_close_with_unreadable_order_list_flags_position_orders_unreadable(
    ctrader_db,
) -> None:
    _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    original_send = adapter._send_request_with_refresh_retry

    async def flaky_send(request: Any, **kwargs: Any) -> Any:
        if isinstance(request, _OrderListReq):
            raise CTraderApiError("TIMEOUT", "order list unreadable")
        return await original_send(request, **kwargs)

    adapter._send_request_with_refresh_retry = flaky_send  # type: ignore[assignment]

    pending = adapter._persist_execution_event(_close_event(_closing_order(), _close_deal()))
    with pytest.raises(_PositionOrdersUnreadableRetentionError):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "position_orders_unreadable")


def test_ctrader_close_with_no_opening_order_flags_no_opening_order(ctrader_db) -> None:
    _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db, position_orders={CTRADER_POSITION_ID: []})

    pending = adapter._persist_execution_event(_close_event(_closing_order(), _close_deal()))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "no_opening_order")


def test_ctrader_close_with_two_parents_flags_ambiguous_parent(ctrader_db) -> None:
    first = _ctrader_entry(ctrader_db)
    second = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={
            CTRADER_POSITION_ID: [
                _position_order(first, order_id=CTRADER_ENTRY_ORDER_ID),
                _position_order(second, order_id=CTRADER_ENTRY_ORDER_ID + 1),
            ]
        },
    )

    pending = adapter._persist_execution_event(_close_event(_closing_order(), _close_deal()))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "ambiguous_parent")


def test_ctrader_close_without_deal_id_flags_unusable_fill(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )
    deal = _close_deal()
    deal.dealId = 0

    pending = adapter._persist_execution_event(_close_event(_closing_order(), deal))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "unusable_fill")


def test_ctrader_close_without_volume_flags_unusable_volume(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )
    order = _closing_order(volume=0.0)
    order.executedVolume = 0.0
    deal = _close_deal(volume=0.0)
    deal.filledVolume = 0.0
    deal.volume = 0.0

    pending = adapter._persist_execution_event(_close_event(order, deal))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "unusable_volume")


def test_ctrader_close_with_unmapped_symbol_flags_unusable_symbol(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )
    adapter._symbol_name_to_id = {}  # nothing resolves; order map has no entry either
    adapter._order_id_to_symbol.clear()
    deal = _close_deal()
    deal.symbolId = 999
    order = _closing_order()
    order.symbolId = 999

    pending = adapter._persist_execution_event(_close_event(order, deal))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "unusable_symbol")


def test_ctrader_close_without_timestamp_flags_unusable_timestamp(ctrader_db) -> None:
    signal_id = _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )
    order = _closing_order()
    order.utcLastUpdateTimestamp = 0
    deal = _close_deal()
    deal.executionTimestamp = 0
    deal.utcLastUpdateTimestamp = 0

    pending = adapter._persist_execution_event(_close_event(order, deal))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    _assert_flag(ctrader_db, "unusable_timestamp")


def test_ctrader_close_past_the_parent_fill_flags_record_refused(ctrader_db) -> None:
    """A close with nothing left to book is refused, and the cause says so.

    The first close books the parent's whole 10; a second, different deal then
    finds the parent fully closed, the insert refuses it, and because its
    dedupe key is absent the flag cause is ``record_refused`` - not a
    deterministic ``unusable_*``.
    """
    signal_id = _ctrader_entry(ctrader_db, qty=10.0)
    adapter = _ctrader_adapter(
        ctrader_db,
        position_orders={CTRADER_POSITION_ID: [_position_order(signal_id)]},
    )
    asyncio.run(adapter._persist_execution_event(_close_event(_closing_order(), _close_deal())))
    second = _close_deal(deal_id=9100, order_id=CTRADER_CLOSE_ORDER_ID + 1, volume=5.0)
    second_order = _closing_order(order_id=CTRADER_CLOSE_ORDER_ID + 1, volume=5.0)

    pending = adapter._persist_execution_event(_close_event(second_order, second))
    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(pending)

    flags = _audit_flags(ctrader_db, CTRADER_ACCOUNT)
    assert [flag["detail"]["cause"] for flag in flags] == ["record_refused"]


def test_ctrader_close_with_ambiguous_order_ownership_flags(ctrader_db, monkeypatch) -> None:
    """A close deal whose order id two signals claim flags, never guesses."""
    _ctrader_entry(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    monkeypatch.setattr(
        "live_runner.ctrader_adapter.find_live_signal_ids_by_broker_order_id",
        lambda *_args: ["signal-a", "signal-b"],
    )
    deal = _close_deal(order_id=CTRADER_CLOSE_ORDER_ID + 2)

    recovered = asyncio.run(
        adapter._reconcile_position_close_deal(
            deal,
            parent_cache={},
            order_cache={},
            own_order_cache={},
            flagged_deal_ids=set(),
            deferred_close_deals=[],
        )
    )

    assert recovered == 0
    _assert_flag(ctrader_db, "ambiguous_broker_order_id")


# ─── old-vs-new dedupe-key parity ────────────────────────────────────────────
#
# Frozen copies of the pre-G02 key builders, kept deliberately small: the
# end-to-end golden tests above already pin the stored rows, and these copies
# exist only to prove the moved implementations derive byte-identical keys
# over the whole input matrix, not just the cases the stream tests happen to
# exercise. If the writer's formats ever drift, this section is what fails.


def _old_alpaca_fill_dedupe_key(
    *,
    execution_id: str,
    broker_order_id: str,
    event: str,
    cumulative_filled_qty: float,
    raw_timestamp: Any,
    filled_qty: float,
) -> str | None:
    if execution_id:
        return f"alpaca:exec:{execution_id}"
    if cumulative_filled_qty > 0.0:
        return f"alpaca:order:{broker_order_id}:{event}:cum:{cumulative_filled_qty:.8f}"
    stamp = canonical_utc_timestamp(raw_timestamp)
    if stamp is None:
        return None
    return f"alpaca:order:{broker_order_id}:{event}:{stamp}:{filled_qty}"


def _old_format_key_quantity(value: float) -> str:
    numeric = float(value)
    if numeric.is_integer():
        return str(int(numeric))
    return repr(numeric)


def _old_deal_id_or_none(deal: Any | None) -> int | None:
    if deal is None:
        return None
    deal_id = int(getattr(deal, "dealId", 0) or 0)
    return deal_id if deal_id > 0 else None


def _old_ctrader_fill_dedupe_key(
    deal: Any | None,
    *,
    order_id: int | None,
    timestamp_ms: int,
    filled_volume: float,
    order_cumulative_volume: float = 0.0,
) -> str:
    deal_id = int(getattr(deal, "dealId", 0) or 0) if deal is not None else 0
    if deal_id > 0:
        return f"ctrader:deal:{deal_id}"
    if order_cumulative_volume > 0:
        cumulative_text = _old_format_key_quantity(order_cumulative_volume)
        return f"ctrader:order:{order_id or ''}:cum:{cumulative_text}"
    if timestamp_ms > 0:
        return (
            f"ctrader:order:{order_id or ''}:{timestamp_ms}:"
            f"{_old_format_key_quantity(filled_volume)}"
        )
    raise ValueError(
        "cTrader fill carries no deal id, no cumulative order volume and no timestamp, so "
        "two distinct fills on this order would be indistinguishable; retaining the event "
        "for reconciliation rather than storing it under a key that may collide."
    )


def _old_ctrader_broker_close_dedupe_key(deal: Any | None) -> str | None:
    deal_id = _old_deal_id_or_none(deal)
    if deal_id is None:
        return None
    return f"ctrader:deal:{deal_id}"


_ALPACA_KEY_CASES = [
    # execution id wins whenever present
    dict(
        execution_id="exec-1",
        broker_order_id="o1",
        event="fill",
        cumulative_filled_qty=10.0,
        raw_timestamp=T0_ISO,
        filled_qty=10.0,
    ),
    dict(
        execution_id="",
        broker_order_id="o1",
        event="partial_fill",
        cumulative_filled_qty=10.0,
        raw_timestamp=None,
        filled_qty=4.0,
    ),
    dict(
        execution_id=None,
        broker_order_id="o2",
        event="fill",
        cumulative_filled_qty=0.000000001,
        raw_timestamp=None,
        filled_qty=0.001,
    ),
    dict(
        execution_id=None,
        broker_order_id="o2",
        event="fill",
        cumulative_filled_qty=0.0,
        raw_timestamp=T0_ISO,
        filled_qty=2.5,
    ),
    dict(
        execution_id=None,
        broker_order_id="o2",
        event="fill",
        cumulative_filled_qty=-1.0,
        raw_timestamp="2026-07-15T10:00:00+02:00",
        filled_qty=1.0,
    ),
    dict(
        execution_id=None,
        broker_order_id="o3",
        event="leg",
        cumulative_filled_qty=0.0,
        raw_timestamp=None,
        filled_qty=1.0,
    ),
]


@pytest.mark.parametrize("case", _ALPACA_KEY_CASES)
def test_alpaca_dedupe_key_matches_the_frozen_old_builder(case: dict[str, Any]) -> None:
    assert ledger_writer.alpaca_fill_dedupe_key(**case) == _old_alpaca_fill_dedupe_key(**case)


_CTRADER_KEY_CASES = [
    dict(
        deal=SimpleNamespace(dealId=42),
        order_id=7,
        timestamp_ms=T0_MS,
        filled_volume=500.0,
        order_cumulative_volume=900.0,
    ),
    dict(
        deal=SimpleNamespace(dealId=0),
        order_id=7,
        timestamp_ms=T0_MS,
        filled_volume=500.0,
        order_cumulative_volume=900.0,
    ),
    dict(
        deal=None, order_id=None, timestamp_ms=T0_MS, filled_volume=0.5, order_cumulative_volume=0.0
    ),
    dict(
        deal=SimpleNamespace(dealId=0),
        order_id=12,
        timestamp_ms=T1_MS,
        filled_volume=1000000.5,
        order_cumulative_volume=0.0,
    ),
]


@pytest.mark.parametrize("case", _CTRADER_KEY_CASES)
def test_ctrader_fill_dedupe_key_matches_the_frozen_old_builder(case: dict[str, Any]) -> None:
    deal = case.pop("deal")
    assert ledger_writer.ctrader_fill_dedupe_key(deal, **case) == _old_ctrader_fill_dedupe_key(
        deal, **case
    )


def test_ctrader_fill_dedupe_key_still_refuses_a_keyless_fill() -> None:
    kwargs = dict(order_id=1, timestamp_ms=0, filled_volume=1.0, order_cumulative_volume=0.0)
    with pytest.raises(ValueError, match="no deal id"):
        ledger_writer.ctrader_fill_dedupe_key(None, **kwargs)
    with pytest.raises(ValueError, match="no deal id"):
        _old_ctrader_fill_dedupe_key(None, **kwargs)


_CTRADER_CLOSE_DEALS = [
    None,
    SimpleNamespace(dealId=0),
    SimpleNamespace(dealId=-1),
    SimpleNamespace(dealId=26533115),
    SimpleNamespace(),
]


@pytest.mark.parametrize("deal", _CTRADER_CLOSE_DEALS)
def test_ctrader_deal_dedupe_key_matches_the_frozen_old_builder(deal: Any) -> None:
    old = _old_ctrader_broker_close_dedupe_key(deal)
    assert ledger_writer.ctrader_deal_dedupe_key(_old_deal_id_or_none(deal)) == old


# ─── N09: a stated-but-unusable cumulative fails closed at every site ────────
#
# A broker cumulative filled quantity that is NaN, infinite, zero or negative
# is data we do not understand: the fill must NOT fall through to the plain
# ``save_live_execution`` insert. The writer refuses it, logs ERROR, and the
# stream/reconcile keep running for the other fills.


def _assert_writer_error(caplog: pytest.LogCaptureFixture) -> None:
    errors = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and "cumulative filled quantity" in r.getMessage()
    ]
    assert errors, "the refused fill must be logged at ERROR by the ledger writer"


def _alpaca_fill_execution(signal_id: str, broker_order_id: str) -> LiveExecution:
    return LiveExecution(
        signal_id=UUID(signal_id),
        actual_price=100.0,
        actual_price_observed="observed",
        filled_qty=10.0,
        commission=0.0,
        timestamp=T0,
        broker_order_id=broker_order_id,
        dedupe_key=f"alpaca:test:{broker_order_id}",
    )


@pytest.mark.parametrize("bad_cumulative", [0.0, -5.0])
def test_alpaca_stream_fill_with_nonpositive_cumulative_stores_nothing(
    alpaca_db, caplog: pytest.LogCaptureFixture, bad_cumulative: float
) -> None:
    """``_on_trade_update`` -> ``_persist_execution_fill``: order.filled_qty of
    0 or negative is a stated cumulative the ledger must refuse, not insert."""
    signal_id = _alpaca_signal_only(alpaca_db)
    adapter = _alpaca_adapter()
    order_id = "11111111-aaaa-4bbb-8ccc-0000000000d1"
    update = _alpaca_update(
        _alpaca_order(
            order_id=order_id,
            client_order_id=signal_id,
            filled_qty=bad_cumulative,
        ),
        execution_id="exec-bad-cumulative",
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._on_trade_update(update))

    assert _execution_rows(alpaca_db) == []
    _assert_writer_error(caplog)


def test_alpaca_persist_execution_fill_with_nan_cumulative_stores_nothing(
    alpaca_db, caplog: pytest.LogCaptureFixture
) -> None:
    """NaN cannot survive ``parse_optional`` on the stream path, so the writer's
    own guard is exercised through the adapter's persist seam directly."""
    adapter = _alpaca_adapter()
    execution = _alpaca_fill_execution(
        "00000000-0000-4000-8000-0000000000d2", "order-nan-cumulative"
    )

    with caplog.at_level(logging.ERROR):
        persisted_qty = asyncio.run(
            adapter._persist_execution_fill(execution, float("nan"))
        )

    assert persisted_qty == 0.0
    assert _execution_rows(alpaca_db) == []
    _assert_writer_error(caplog)


def _ctrader_fill_event_with_order_cumulative(
    *, signal_id: str, executed_volume: float, deal_id: int = 6001
) -> SimpleNamespace:
    event = _fill_event(signal_id=signal_id, deal_id=deal_id)
    event.order = SimpleNamespace(
        orderId=45678,
        clientOrderId=signal_id,
        executedVolume=executed_volume,
        utcLastUpdateTimestamp=T0_MS,
    )
    return event


@pytest.mark.parametrize("bad_cumulative", [float("nan"), 0.0, -5000.0])
def test_ctrader_stream_fill_with_unusable_cumulative_stores_nothing(
    ctrader_db, caplog: pytest.LogCaptureFixture, bad_cumulative: float
) -> None:
    """``_persist_execution_event``: a stated executedVolume that is NaN, zero
    or negative must not be stored; the event is skipped, not raised."""
    signal_id = _ctrader_signal_only(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    adapter._order_id_to_signal_id[45678] = signal_id
    event = _ctrader_fill_event_with_order_cumulative(
        signal_id=signal_id, executed_volume=bad_cumulative
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._persist_execution_event(event))

    assert _execution_rows(ctrader_db) == []
    _assert_writer_error(caplog)


@pytest.mark.parametrize("bad_cumulative", [float("nan"), 0.0, -5000.0])
def test_ctrader_recovered_deal_with_unusable_cumulative_stores_nothing(
    ctrader_db, caplog: pytest.LogCaptureFixture, bad_cumulative: float
) -> None:
    """``_persist_recovered_deals``: the order-details cumulative is just as
    untrusted as the stream's; a bad one refuses every recovered deal."""
    signal_id = _ctrader_signal_only(ctrader_db)
    adapter = _ctrader_adapter(ctrader_db)
    deal = SimpleNamespace(
        dealId=8802,
        orderId=45678,
        positionId=None,
        symbolId=CTRADER_SYMBOL_ID,
        volume=500.0,
        filledVolume=500.0,
        dealStatus=2,
        tradeSide=1,
        executionPrice=1.2345,
        executionTimestamp=T0_MS,
        utcLastUpdateTimestamp=0,
        commission=0,
    )
    order = SimpleNamespace(
        orderId=45678,
        executedVolume=bad_cumulative,
        utcLastUpdateTimestamp=T0_MS,
    )
    details_res = _OrderDetailsRes(order=order, deals=[deal])

    with caplog.at_level(logging.ERROR):
        recovered = asyncio.run(
            adapter._persist_recovered_deals(
                signal_id=signal_id,
                signal_uuid=UUID(signal_id),
                broker_order_id=str(CTRADER_ENTRY_ORDER_ID),
                details_res=details_res,
            )
        )

    assert recovered == 0
    assert _execution_rows(ctrader_db) == []
    _assert_writer_error(caplog)


# ─── writer unit: require_cumulative (G02 review S1) ─────────────────────────


def test_record_fill_require_cumulative_never_calls_the_plain_save() -> None:
    """The Alpaca order-reconcile site called the cumulative save unconditionally
    on main; ``require_cumulative`` keeps that fail-closed contract: a missing or
    non-finite cumulative must never fall through to a plain insert."""
    execution = LiveExecution(
        signal_id=UUID("00000000-0000-4000-8000-0000000000aa"),
        actual_price=100.0,
        actual_price_observed="observed",
        filled_qty=25.0,
        commission=0.0,
        timestamp=T0,
        broker_order_id="order-reconcile",
    )
    calls: list[str] = []

    def plain_save(_: LiveExecution) -> bool:
        calls.append("plain")
        return True

    def cumulative_save(_: LiveExecution, _qty: float, **_kwargs: Any) -> float:
        calls.append("cumulative")
        return 0.0

    for cumulative in (0.0, float("nan"), -1.0):
        result = asyncio.run(
            ledger_writer.record_fill(
                execution,
                cumulative_filled_qty=cumulative,
                save_live_execution=plain_save,
                save_live_execution_up_to_cumulative=cumulative_save,
                require_cumulative=True,
            )
        )
        assert result.persisted_qty == 0.0
        assert result.stored is False
    assert calls == ["cumulative"] * 3


def test_record_fill_without_require_cumulative_keeps_the_branch() -> None:
    """Default ``require_cumulative=False`` is the stream-path rule: an absent
    cumulative (``None``) takes the plain save, a positive finite one the cap,
    and a present but non-finite or non-positive one is refused outright."""
    execution = LiveExecution(
        signal_id=UUID("00000000-0000-4000-8000-0000000000bb"),
        actual_price=100.0,
        actual_price_observed="observed",
        filled_qty=1.0,
        commission=0.0,
        timestamp=T0,
        broker_order_id="order-stream",
    )
    calls: list[str] = []

    def plain_save(ex: LiveExecution) -> bool:
        calls.append("plain")
        return True

    def cumulative_save(_: LiveExecution, _qty: float, **_kwargs: Any) -> float:
        calls.append("cumulative")
        return 0.5

    result = asyncio.run(
        ledger_writer.record_fill(
            execution,
            cumulative_filled_qty=None,
            save_live_execution=plain_save,
            save_live_execution_up_to_cumulative=cumulative_save,
        )
    )
    assert calls == ["plain"]
    assert result.stored is True

    calls.clear()
    result = asyncio.run(
        ledger_writer.record_fill(
            execution,
            cumulative_filled_qty=2.0,
            save_live_execution=plain_save,
            save_live_execution_up_to_cumulative=cumulative_save,
        )
    )
    assert calls == ["cumulative"]
    assert result.persisted_qty == 0.5


@pytest.mark.parametrize("bad_cumulative", [0.0, -1.0, float("nan"), float("inf")])
def test_record_fill_refuses_a_present_but_unusable_cumulative(
    bad_cumulative: float, caplog: pytest.LogCaptureFixture
) -> None:
    """A cumulative the broker stated but that is non-finite or non-positive is
    broker data we do not understand: nothing is stored and the refusal is an
    ERROR, never a silent plain insert."""
    execution = LiveExecution(
        signal_id=UUID("00000000-0000-4000-8000-0000000000cc"),
        actual_price=100.0,
        actual_price_observed="observed",
        filled_qty=1.0,
        commission=0.0,
        timestamp=T0,
        broker_order_id="order-bad-cumulative",
        dedupe_key="test:bad-cumulative",
        broker_fill_id=77,
    )
    calls: list[str] = []

    def plain_save(ex: LiveExecution) -> bool:
        calls.append("plain")
        return True

    def cumulative_save(_: LiveExecution, _qty: float, **_kwargs: Any) -> float:
        calls.append("cumulative")
        return 1.0

    with caplog.at_level(logging.ERROR):
        result = asyncio.run(
            ledger_writer.record_fill(
                execution,
                cumulative_filled_qty=bad_cumulative,
                save_live_execution=plain_save,
                save_live_execution_up_to_cumulative=cumulative_save,
                account_id="acct-under-test",
            )
        )

    assert calls == []
    assert result.persisted_qty == 0.0
    assert result.stored is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "the refusal must be logged at ERROR"
    message = " ".join(str(r.__dict__.get("data") or "") + r.getMessage() for r in errors)
    assert "acct-under-test" in message
    assert "order-bad-cumulative" in message
    assert "77" in message
