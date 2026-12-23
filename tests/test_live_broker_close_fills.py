"""Issue #144: a broker-side close must reduce the ledger an exit is sized against.

The ledger behind exit sizing (``get_live_deployment_net_filled_qty``, #142 for #121) sums the
fills recorded against a deployment's own signals. A broker-side close - an Alpaca bracket's
stop/target leg, a cTrader SL/TP close, a flatten, a manual close - is an order this platform
never submitted, so its fill names no signal of ours and stays out of the ledger. The broker
position shrinks while every ledger still counts the shares, and #142's guard then reports a
mismatch on *every* later exit for that account and symbol: the exit is capped at the broker
position, which on a netted account is another deployment's share (``_alert_ledger_mismatch``
says exactly this).

These tests pin the fix for the fill kinds this PR covers: the shared insert path that books a
broker-side close against the parent signal's *deployment* (the ledger signs come from the
parent signal's action, so the close is carried by a signal of the reducing side), and the
Alpaca bracket-leg path - the trade-update stream, a redelivery, and the reconciliation backfill
that runs on connect.

Every test marked SAFE passes on the unmodified code and pins behaviour that must survive the
change; the rest reproduce the defect.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, OrderType

import viewer.http_helpers
from live_runner.alpaca_adapter import AlpacaLiveAdapter
from shared.db import core as _db_core
from shared.models import LiveDeploymentConfig, LiveExecution, LiveSignal
from tests.builders import make_live_deployment, make_live_signal
from tests.conftest import seed_live_deployments
from tests.fakes.alpaca import (
    FakeAlpacaOrder,
    FakeAlpacaPositionRow,
    FakeAlpacaTradeUpdate,
    FakeAlpacaTradingClient,
)

ACCOUNT = "fixture-account"
ACCOUNT_ID = "alpaca-144"
# Deterministic uuids: the close signal's id is derived from the parent signal's id, so a test
# that pins it stays readable.
DEP_ENTRY = "11111111-1111-4111-8111-aaaaaaaaaaaa"
DEP_OTHER = "22222222-2222-4222-8222-bbbbbbbbbbbb"
PARENT_ORDER_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
STOP_LEG_ID = "11111111-2222-4333-8444-555555555555"
T0 = datetime(2026, 7, 15, 10, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 7, 15, 14, 30, 0, tzinfo=timezone.utc)


@pytest.fixture
def database(isolated_db):
    db = isolated_db[0]
    seed_live_deployments(db, [DEP_ENTRY, DEP_OTHER])
    return db


# ─── fixtures / helpers ───────────────────────────────────────────────────────────────────────


def _persist_entry(
    database,
    *,
    deployment_id: str = DEP_ENTRY,
    symbol: str = "AAPL",
    action: str = "buy",
    qty: float = 10.0,
    broker_order_id: str = PARENT_ORDER_ID,
) -> str:
    """One entry signal of one deployment, already filled at the broker and recorded."""
    signal = make_live_signal(
        deployment_id=deployment_id,
        symbol=symbol,
        action=action,
        theoretical_price=100.0,
        timestamp=T0,
        # The broker order id lives in the metadata: `LiveSignalModel` reads it from there.
        metadata={"broker_order_id": broker_order_id},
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
            broker_order_id=broker_order_id,
            dedupe_key=f"alpaca:order:{broker_order_id}:fill:cum:{qty:.8f}",
        )
    )
    return signal_id


_ORDER_SIDES = {"buy": OrderSide.BUY, "sell": OrderSide.SELL}
_ORDER_TYPES = {
    "market": OrderType.MARKET,
    "limit": OrderType.LIMIT,
    "stop": OrderType.STOP,
}
_ORDER_STATUSES = {
    "new": OrderStatus.NEW,
    "held": OrderStatus.HELD,
    "filled": OrderStatus.FILLED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "canceled": OrderStatus.CANCELED,
}


def _leg(
    *,
    order_id: str = STOP_LEG_ID,
    side: str = "sell",
    order_type: str = "stop",
    filled_qty: float = 10.0,
    status: str = "filled",
    client_order_id: str | None = None,
    order_class: Any = OrderClass.SIMPLE,
    stop_price: float | None = None,
    limit_price: float | None = None,
) -> FakeAlpacaOrder:
    """A bracket leg as Alpaca reports it nested in the parent order."""
    return FakeAlpacaOrder(
        id=order_id,
        client_order_id=client_order_id or f"leg-client-{order_id}",
        symbol="AAPL",
        side=_ORDER_SIDES[side],
        order_type=_ORDER_TYPES[order_type],
        order_class=order_class,
        qty=filled_qty,
        status=_ORDER_STATUSES[status],
        stop_price=stop_price,
        limit_price=limit_price,
        filled_qty=filled_qty,
        filled_avg_price=95.0,
        filled_at=T1,
        submitted_at=T0,
        parent_order_id=PARENT_ORDER_ID,
    )


def _parent_order(
    *,
    legs: list[FakeAlpacaOrder] | None = None,
    client_order_id: str = "",
    order_id: str = PARENT_ORDER_ID,
) -> FakeAlpacaOrder:
    return FakeAlpacaOrder(
        id=order_id,
        client_order_id=client_order_id,  # reconciled by client id, so the field is not echoed back
        symbol="AAPL",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        qty=10.0,
        status=OrderStatus.FILLED,
        filled_qty=10.0,
        filled_avg_price=100.0,
        filled_at=T0,
        submitted_at=T0,
        legs=list(legs or []),
    )


def _alpaca_adapter(
    orders: list[FakeAlpacaOrder] | dict[str, FakeAlpacaOrder] | None = None,
    *,
    client: Any | None = None,
) -> AlpacaLiveAdapter:
    """An adapter whose trading client is the shared fake.

    ``orders`` seeds the fake's book; a ``{signal_id: order}`` mapping is
    accepted for the call sites that read as "this signal's order" - only the
    order objects reach the book.
    """
    if isinstance(orders, dict):
        orders = list(orders.values())
    adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True, account_id=ACCOUNT)
    adapter._connected = True
    adapter._trading_client = (
        client if client is not None else FakeAlpacaTradingClient(orders=orders or [])
    )
    return adapter


def _leg_fill_update(
    *,
    leg_id: str = STOP_LEG_ID,
    qty: float = 10.0,
    cumulative: float | None = None,
    event: str = "fill",
    execution_id: str = "exec-leg-1",
    client_order_id: str | None = None,
    side: str = "sell",
    price: float = 95.0,
    order_type: str = "stop",
) -> FakeAlpacaTradeUpdate:
    """A trade update for a bracket leg's fill.

    ``client_order_id`` is what the broker puts on the leg order: Alpaca gives a child order its
    own id, and a leg that inherits the parent's client order id names the parent signal - both
    shapes reach this path, and neither may be booked against the parent signal itself.
    ``cumulative`` is the leg order's ``filled_qty`` at the event - the broker's running total,
    which differs from the event's own ``qty`` on every partial fill.
    """
    cumulative = qty if cumulative is None else cumulative
    return FakeAlpacaTradeUpdate(
        event=event,
        qty=qty,
        price=price,
        timestamp=T1,
        execution_id=execution_id,
        order=FakeAlpacaOrder(
            id=leg_id,
            client_order_id=client_order_id if client_order_id is not None else f"leg-{leg_id}",
            symbol="AAPL",
            side=_ORDER_SIDES[side],
            order_type=_ORDER_TYPES[order_type],
            qty=qty,
            status=OrderStatus.FILLED,
            filled_qty=cumulative,
            filled_avg_price=price,
            filled_at=T1,
            submitted_at=T0,
        ),
    )


def _close_fill_kwargs(
    database,
    parent_signal_id: str,
    *,
    qty: float = 10.0,
    dedupe_key: str = "alpaca:order:fill:1",
    close_side: str = "sell",
    reason: str = "alpaca_bracket_stop",
    broker_order_id: str = STOP_LEG_ID,
    timestamp: datetime | None = T1,
) -> dict[str, Any]:
    return dict(
        parent_signal_id=parent_signal_id,
        close_reason=reason,
        filled_qty=qty,
        actual_price=95.0,
        actual_price_observed="observed",
        commission=0.0,
        timestamp=timestamp,
        broker_order_id=broker_order_id,
        dedupe_key=dedupe_key,
        close_side=close_side,
    )


def _ledger(database, deployment_id: str, symbol: str = "AAPL") -> float:
    return database.get_live_deployment_net_filled_qty(deployment_id, symbol)


def _entry_signal() -> LiveSignal:
    """A bracket entry signal of the kind every Alpaca entry carries."""
    return make_live_signal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="buy",
        theoretical_price=200.0,
        timestamp=T0,
        metadata={"stop_loss": 195.0, "take_profit": 210.0},
    )


def _executions(database) -> list[tuple[str, str | None, float]]:
    import sqlite3

    connection = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        return list(
            connection.execute(
                "SELECT signal_id, dedupe_key, filled_qty FROM live_executions ORDER BY rowid"
            )
        )
    finally:
        connection.close()


# ─── the shared insert path ───────────────────────────────────────────────────────────────────


def test_a_bracket_stop_fill_reduces_the_deployment_ledger_to_zero(database) -> None:
    """The acceptance criterion of #144, at the ledger.

    A bought 10 and Alpaca's stop leg closed them. The deployment's ledger must read 0, not 10,
    and the close must be attributed to the deployment that owned the position."""
    parent = _persist_entry(database)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)

    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent)
    )

    assert persisted == pytest.approx(10.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    account_ledgers = database.get_account_net_filled_qty_by_deployment(ACCOUNT, "AAPL")
    assert account_ledgers == {DEP_ENTRY: pytest.approx(0.0)}


def test_the_close_signal_is_the_parents_own_deployment_and_reducing_side(database) -> None:
    """The close is carried by a signal of the parent's deployment with the reducing action.

    The ledger signs fills by the parent signal's action, so a close booked against the entry
    signal itself would *add* to the long side. It is stored with ``source="broker_close"`` so
    internal-source consumers never see it — a close that already happened cannot be re-acted on.
    """
    parent = _persist_entry(database)
    database.record_live_broker_side_close_fill(**_close_fill_kwargs(database, parent))

    close_signal_id = database.broker_close_signal_id(parent)
    metadata = database.get_live_signal_metadata(close_signal_id)
    assert metadata is not None
    assert metadata["broker_side_close"] is True
    assert metadata["broker_close_reason"] == "alpaca_bracket_stop"
    assert metadata["parent_signal_id"] == parent
    with _db_core.get_session() as session:
        row = session.get(database.LiveSignalModel, close_signal_id)
    assert row is not None
    assert row.deployment_id == DEP_ENTRY
    assert row.action == "sell"
    assert row.symbol == "AAPL"
    assert row.source == "broker_close"
    internal_ids = [
        signal["signal_id"]
        for signal in database.list_live_signals_for_deployments([DEP_ENTRY])
        if signal["source"] == "internal"
    ]
    assert internal_ids == [parent]


def test_a_redelivered_close_fill_is_stored_once(database) -> None:
    """The stream redelivers, and reconciliation re-reads the leg after a reconnect.

    Same broker fill, same broker-native dedupe key: one row, and the ledger must not fall twice.
    """
    parent = _persist_entry(database)
    kwargs = _close_fill_kwargs(database, parent)

    first = database.record_live_broker_side_close_fill(**kwargs)
    second = database.record_live_broker_side_close_fill(**kwargs)

    assert first == pytest.approx(10.0)
    assert second == pytest.approx(0.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert len(_executions(database)) == 2  # the entry fill plus the one close fill


def test_two_partial_closes_of_the_same_leg_both_count(database) -> None:
    """A leg filled in two slices: both slices reduce the ledger, once."""
    parent = _persist_entry(database)
    database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, qty=4.0, dedupe_key="alpaca:order:leg:cum:4")
    )
    database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, qty=6.0, dedupe_key="alpaca:order:leg:cum:10")
    )

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)


def test_a_close_of_a_short_entry_is_a_buy(database) -> None:
    """The reducing side follows the parent's action, not the close's own order."""
    parent = _persist_entry(database, action="sell", qty=8.0, broker_order_id="order-short")
    assert _ledger(database, DEP_ENTRY) == pytest.approx(-8.0)

    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(
            database,
            parent,
            qty=8.0,
            close_side="buy",
            reason="alpaca_bracket_stop",
            broker_order_id="order-short",
        )
    )

    assert persisted == pytest.approx(8.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)


def test_a_close_that_would_extend_the_position_is_refused(database) -> None:
    """A fill on the wrong side of the parent must never be booked as a close.

    Recording it would move the ledger the wrong way and let a later exit size against exposure
    that does not exist."""
    parent = _persist_entry(database)

    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, close_side="buy")
    )

    assert persisted == pytest.approx(0.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)


def test_a_close_of_an_unknown_parent_signal_is_refused(database) -> None:
    """An unattributable fill is never invented an owner: it is logged and dropped."""
    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, str(uuid4()))
    )

    assert persisted == pytest.approx(0.0)
    assert _executions(database) == []


def test_a_close_without_a_timestamp_is_refused(database) -> None:
    """The execution ledger is ordered by time; a fabricated time could not be corrected."""
    parent = _persist_entry(database)

    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, timestamp=None)
    )

    assert persisted == pytest.approx(0.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)


@pytest.mark.parametrize("qty", [0.0, -3.0, float("nan"), float("inf")])
def test_a_close_without_a_usable_quantity_is_refused(database, qty: float) -> None:
    parent = _persist_entry(database)

    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, qty=qty)
    )

    assert persisted == pytest.approx(0.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)


def test_a_close_dedupe_key_owned_by_another_signal_is_never_stolen(database, caplog) -> None:
    """The unique key is the table-wide identity of a fill (#127): a close may not annex it."""
    parent = _persist_entry(database)
    other = _persist_entry(database, deployment_id=DEP_OTHER, broker_order_id="order-other")
    database.save_live_execution(
        LiveExecution(
            signal_id=UUID(other),
            actual_price=95.0,
            actual_price_observed="observed",
            filled_qty=1.0,
            commission=0.0,
            timestamp=T1,
            broker_order_id="order-other",
            dedupe_key="alpaca:order:fill:1",
        )
    )

    with caplog.at_level(logging.ERROR):
        persisted = database.record_live_broker_side_close_fill(
            **_close_fill_kwargs(database, parent)
        )

    assert persisted == pytest.approx(0.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    # The other deployment's own fills are untouched: its entry 10 plus the row that owns the key.
    assert _ledger(database, DEP_OTHER) == pytest.approx(11.0)
    close_signal_id = database.broker_close_signal_id(parent)
    assert [row for row in _executions(database) if row[0] == close_signal_id] == []
    assert any(
        "Dedupe key collision across signals" in record.getMessage() for record in caplog.records
    )


def test_the_entry_fills_own_signal_is_untouched_by_a_close(database) -> None:
    """SAFE: the entry fill and its signal row survive the close booking unchanged."""
    parent = _persist_entry(database)
    database.record_live_broker_side_close_fill(**_close_fill_kwargs(database, parent))

    assert database.get_live_signal_filled_qty(parent) == pytest.approx(10.0)
    entry_rows = [row for row in _executions(database) if row[0] == parent]
    assert entry_rows == [(parent, f"alpaca:order:{PARENT_ORDER_ID}:fill:cum:10.00000000", 10.0)]


# ─── the Alpaca bracket-leg path ──────────────────────────────────────────────────────────────


def test_a_leg_fill_on_the_stream_reduces_the_deployment_ledger(database, monkeypatch) -> None:
    """The bracket's stop leg filled: the fill arrives on the trade-update stream.

    Before #144 the leg's fill named no signal of ours, so it was dropped
    ("Trade update client_order_id is not a UUID") and the ledger kept the shares.
    """
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    asyncio.run(adapter.reconcile_executions())  # learns the leg -> parent mapping on connect

    asyncio.run(adapter._on_trade_update(_leg_fill_update()))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    # Keyed on the leg's own broker order id and its cumulative quantity: the reconciliation
    # pass derives the same key for the same fill, so a redelivery is a skip there too.
    assert [(row[1], row[2]) for row in close_rows] == [
        (f"alpaca:order:{STOP_LEG_ID}:leg:cum:10.00000000", 10.0)
    ]


def test_a_submitted_bracket_teaches_the_adapter_its_legs(database, monkeypatch) -> None:
    """The submit response carries the bracket's legs, so a leg's fill is attributed from then on.

    Without this the mapping exists only after the first reconciliation pass, and a leg that fills
    before then is dropped as unattributable.
    """
    from live_runner import alpaca_adapter as alpaca_module

    canonical_signal_id = str(uuid4())
    monkeypatch.setattr(
        alpaca_module, "save_live_signal", lambda _signal: (canonical_signal_id, True)
    )
    monkeypatch.setattr(
        alpaca_module, "set_live_signal_broker_order_id", lambda *_a, **_k: True
    )
    client = FakeAlpacaTradingClient()
    adapter = _alpaca_adapter(client=client)

    order_id = asyncio.run(adapter.submit_order(_entry_signal(), qty=1.0))

    parent = client.submissions[0]
    assert order_id == parent.id
    assert len(parent.legs) == 2
    assert adapter._bracket_leg_order_id_to_signal_id == {
        leg.id: canonical_signal_id for leg in parent.legs
    }


def test_a_leg_inheriting_the_parents_client_order_id_is_not_a_second_entry_fill(
    database,
) -> None:
    """A leg may carry the parent's client order id.

    Booking that against the parent signal would ADD the leg's quantity to the long side (the
    ledger signs by the parent signal's action) and leave the deployment 20 long.
    """
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    asyncio.run(adapter.reconcile_executions())

    asyncio.run(
        adapter._on_trade_update(_leg_fill_update(client_order_id=parent, execution_id="exec-2"))
    )

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert database.get_live_signal_filled_qty(parent) == pytest.approx(10.0)


def test_a_redelivered_leg_fill_is_stored_once(database) -> None:
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    asyncio.run(adapter.reconcile_executions())
    update = _leg_fill_update()

    asyncio.run(adapter._on_trade_update(update))
    asyncio.run(adapter._on_trade_update(update))
    asyncio.run(adapter.reconcile_executions())  # and again after a reconnect

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert len(close_rows) == 1


def test_reconciliation_backfills_the_leg_fill_the_stream_missed(database) -> None:
    """The daemon was down when the stop filled: the next connect backfills it.

    The leg's broker cumulative is the authority; only the slice still missing is persisted, so a
    second pass adds nothing.
    """
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})

    assert asyncio.run(adapter.reconcile_executions()) >= 1
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)

    assert asyncio.run(adapter.reconcile_executions()) == 0
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert [row[2] for row in close_rows] == [10.0]


def test_a_partial_leg_fill_is_backfilled_up_to_the_leg_cumulative(database) -> None:
    """The stream stored the first slice only; reconciliation adds exactly the rest."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    # Learned at submit (and at every reconcile), so a fill of the leg can reach the stream first.
    adapter._register_bracket_legs(parent, _parent_order(legs=[_leg()]))
    asyncio.run(adapter._on_trade_update(_leg_fill_update(qty=4.0, execution_id="exec-partial")))
    assert _ledger(database, DEP_ENTRY) == pytest.approx(6.0)

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert sorted(row[2] for row in close_rows) == [4.0, 6.0]


def test_a_leg_on_the_extending_side_is_not_booked_as_a_close(database, caplog) -> None:
    """A leg that would extend the position is refused, never recorded."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg(side="buy")])})
    asyncio.run(adapter.reconcile_executions())

    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter._on_trade_update(_leg_fill_update(side="buy")))
        asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    assert [
        record for record in caplog.records if "reduces it" in record.getMessage()
    ]


def test_a_leg_of_an_order_that_is_not_ours_is_dropped(database, caplog) -> None:
    """SAFE: a fill for an order this deployment never submitted still changes nothing."""
    parent = _persist_entry(database)
    # The parent's stop leg is still working: nothing of this signal has closed yet.
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg(filled_qty=0.0, status="held")])})
    asyncio.run(adapter.reconcile_executions())
    # Another account's order fills: its client order id is not a signal and its order id was
    # never registered as a leg of one of ours.
    foreign = _leg_fill_update(leg_id=str(uuid4()), client_order_id="someone-elses-order")

    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter._on_trade_update(foreign))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    assert any("not a UUID" in record.getMessage() for record in caplog.records)
    close_signal_id = database.broker_close_signal_id(parent)
    assert [row for row in _executions(database) if row[0] == close_signal_id] == []


def test_a_still_open_leg_is_not_backfilled(database) -> None:
    """SAFE: a leg that has not filled closes nothing yet."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter(
        {parent: _parent_order(legs=[_leg(filled_qty=0.0, status="held")])}
    )

    assert asyncio.run(adapter.reconcile_executions()) == 0
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)


# ─── what the exit does afterwards (the issue's acceptance criterion) ─────────────────────────


def _deployment(deployment_id: str) -> LiveDeploymentConfig:
    return make_live_deployment(
        id=UUID(deployment_id),
        broker="alpaca",
        strategy_name="fixture",
        account_id=ACCOUNT,
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
    )


class _ExitAdapter:
    """The minimum the exit sizing reads from a broker adapter."""

    def __init__(self, positions: list[dict[str, float]]) -> None:
        self.positions = positions

    async def get_positions(self) -> list[dict[str, float]]:
        return list(self.positions)

    def position_qty_tolerance(self, symbol: str) -> float:
        return 0.0

    def exit_qty_step(self, symbol: str) -> float:
        return 1e-9


def _exit_signal() -> LiveSignal:
    from live_runner.exit_signals import ExitInstruction, exit_intent_metadata

    instruction = ExitInstruction(fraction=1.0, position_side="long")
    return make_live_signal(
        deployment_id=DEP_OTHER,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=T1,
        metadata=exit_intent_metadata(instruction),
    )


def _prepare_exit(adapter: _ExitAdapter, deployment_id: str) -> tuple[LiveSignal, float]:
    import live_runner.daemon as daemon

    prepared, qty = asyncio.run(
        daemon.prepare_exit_intent_order(
            adapter, _deployment(deployment_id), _exit_signal()
        )
    )
    return prepared, qty


def test_after_a_bracket_stop_fill_no_exit_is_mis_sized_and_none_alerts(
    database, caplog
) -> None:
    """The acceptance criterion of #144, end to end.

    A and B each hold 10 shares of one netted broker position (20). A's bracket stop closed
    A's 10, so the broker holds only B's 10. An exit message fans out to both deployments:

    * for A there is nothing of its own to close - ignored, and B's shares stay open. On the
      unfixed code A's ledger still says 10, so the exit is capped at the broker position and
      closes 10 shares that belong to B;
    * for B the ledgers add up to the broker position again, so its exit is sized to its own 10
      with no `exit_ledger_mismatch` alert.
    """
    parent_a = _persist_entry(database, deployment_id=DEP_ENTRY, qty=10.0)
    _persist_entry(
        database, deployment_id=DEP_OTHER, qty=10.0, broker_order_id="order-b"
    )
    adapter = _alpaca_adapter({parent_a: _parent_order(legs=[_leg()])})
    assert asyncio.run(adapter.reconcile_executions()) >= 1
    assert database.get_account_net_filled_qty_by_deployment(ACCOUNT, "AAPL") == {
        DEP_ENTRY: pytest.approx(0.0),
        DEP_OTHER: pytest.approx(10.0),
    }

    exit_adapter = _ExitAdapter([{"symbol": "AAPL", "qty": 10.0}])
    with caplog.at_level(logging.ERROR):
        with pytest.raises(Exception) as own_exit:
            _prepare_exit(exit_adapter, DEP_ENTRY)
        prepared, qty = _prepare_exit(exit_adapter, DEP_OTHER)

    assert type(own_exit.value).__name__ == "NothingToExitError"
    assert "no own quantity" in str(own_exit.value)
    assert prepared.action == "sell"
    assert qty == pytest.approx(10.0)
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert prepared.metadata["exit_ledger_qty"] == pytest.approx(10.0)


def test_without_the_close_booking_the_same_exit_alerts_and_takes_the_other_share(
    database, caplog
) -> None:
    """SAFE on the unfixed code: pins the defect the fix removes (stale ledger, netted account).

    Same book, but the stop leg's fill was never recorded: the ledgers add up to 20 while the
    broker holds 10, so the alert fires and A's exit closes B's shares.
    """
    _persist_entry(database, deployment_id=DEP_ENTRY, qty=10.0)
    _persist_entry(
        database, deployment_id=DEP_OTHER, qty=10.0, broker_order_id="order-b"
    )

    exit_adapter = _ExitAdapter([{"symbol": "AAPL", "qty": 10.0}])
    with caplog.at_level(logging.ERROR):
        prepared, qty = _prepare_exit(exit_adapter, DEP_ENTRY)

    assert qty == pytest.approx(10.0)
    assert prepared.metadata["exit_ledger_qty"] == pytest.approx(10.0)
    alerts = [
        record
        for record in caplog.records
        if "exit_ledger_mismatch" in str(getattr(record, "data", {}))
    ]
    assert len(alerts) == 1


def test_a_ledger_that_matches_the_broker_again_raises_no_alert(database, caplog) -> None:
    """SAFE: with the close booked the guard sees ledgers == broker position."""
    parent_a = _persist_entry(database, deployment_id=DEP_ENTRY, qty=10.0)
    _persist_entry(
        database, deployment_id=DEP_OTHER, qty=10.0, broker_order_id="order-b"
    )
    asyncio.run(
        _alpaca_adapter({parent_a: _parent_order(legs=[_leg()])}).reconcile_executions()
    )

    exit_adapter = _ExitAdapter([{"symbol": "AAPL", "qty": 10.0}])
    with caplog.at_level(logging.ERROR):
        _prepared, qty = _prepare_exit(exit_adapter, DEP_OTHER)

    assert qty == pytest.approx(10.0)
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


# ─── review round: restart, trailing, caps and prices ─────────────────────────────────────────

TRAIL_LEG_ID = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
TARGET_LEG_ID = "88888888-9999-4aaa-8bbb-cccccccccccc"


def _close_execution_rows(database, parent_signal_id: str) -> list[tuple]:
    """``(filled_qty, actual_price, actual_price_observed)`` of the close signal's fills."""
    import sqlite3

    connection = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        return list(
            connection.execute(
                "SELECT filled_qty, actual_price, actual_price_observed "
                "FROM live_executions WHERE signal_id = ? ORDER BY rowid",
                (database.broker_close_signal_id(parent_signal_id),),
            )
        )
    finally:
        connection.close()


def test_reconcile_fetches_the_parent_with_nested_legs(database) -> None:
    """The restart path must ask for the legs: by-client-id returns none (#144 review).

    alpaca-py 0.44.0's ``get_order_by_client_id`` takes no ``nested`` option and the runbook
    records that a bracket's legs are only reported nested in the parent - so without the
    by-id nested fetch the leg -> signal map is never re-learned after a restart and leg
    fills are dropped again.
    """
    parent = _persist_entry(database)
    client = FakeAlpacaTradingClient(orders=[_parent_order(legs=[_leg()])])
    adapter = _alpaca_adapter(client=client)

    assert asyncio.run(adapter.reconcile_executions()) >= 1

    (order_id, request), = client.order_by_id_calls
    assert order_id == PARENT_ORDER_ID
    assert request.nested is True
    assert client.order_by_client_id_calls == []
    assert adapter._bracket_leg_order_id_to_signal_id[STOP_LEG_ID] == parent
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)


def test_reconcile_falls_back_to_the_client_id_fetch_without_a_stored_order_id(
    database,
) -> None:
    """A signal persisted before its broker order id was stored still reconciles."""
    signal = make_live_signal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=T0,
        metadata={},
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    client = FakeAlpacaTradingClient(
        orders=[_parent_order(client_order_id=signal_id)]
    )
    adapter = _alpaca_adapter(client=client)

    assert asyncio.run(adapter.reconcile_executions()) >= 1

    assert client.order_by_id_calls == []
    assert client.order_by_client_id_calls == [signal_id]


def test_a_trailed_stop_fill_reduces_the_ledger(database) -> None:
    """A trailed stop's replacement is a NEW leg order id; its fill must still book (#144).

    ``amend_protective_stop`` replaces the order, so the leg id learned at submit is stale
    from that moment. The adapter re-learns the new id against the same parent signal at
    once rather than waiting for the next connect.
    """
    from live_runner.base_adapter import ProtectiveStop

    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    asyncio.run(adapter.reconcile_executions())
    assert adapter._bracket_leg_order_id_to_signal_id[STOP_LEG_ID] == parent

    replaced = FakeAlpacaOrder(
        id=TRAIL_LEG_ID,
        client_order_id="",
        symbol="AAPL",
        side=OrderSide.SELL,
        order_type=OrderType.STOP,
        stop_price=96.5,
        submitted_at=T1,
    )
    adapter._trading_client.replace_order_by_id = (
        lambda order_id, order_data: replaced
    )
    stop = ProtectiveStop(
        order_id=STOP_LEG_ID, symbol="AAPL", side="sell", stop_price=95.0, qty=10.0
    )
    amended = asyncio.run(adapter.amend_protective_stop(stop, 96.5))

    assert amended.order_id == TRAIL_LEG_ID
    assert STOP_LEG_ID not in adapter._bracket_leg_order_id_to_signal_id
    assert adapter._bracket_leg_order_id_to_signal_id[TRAIL_LEG_ID] == parent

    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(leg_id=TRAIL_LEG_ID, execution_id="exec-trailed")
        )
    )

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)


def test_a_leg_still_open_at_connect_is_learned_and_its_later_fill_books(database) -> None:
    """The restart case: the leg was working when the adapter connected, fills later."""
    parent = _persist_entry(database)
    client = FakeAlpacaTradingClient(
        orders=[_parent_order(legs=[_leg(filled_qty=0.0, status="held")])]
    )
    adapter = _alpaca_adapter(client=client)

    assert asyncio.run(adapter.reconcile_executions()) == 0
    assert adapter._bracket_leg_order_id_to_signal_id[STOP_LEG_ID] == parent

    asyncio.run(adapter._on_trade_update(_leg_fill_update()))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)


def test_sibling_legs_book_against_their_own_cumulative(database) -> None:
    """Stop and target legs share one close signal; each leg's cumulative is its own (#144)."""
    parent = _persist_entry(database)
    legs = [
        _leg(filled_qty=4.0),
        _leg(order_id=TARGET_LEG_ID, order_type="limit", filled_qty=6.0),
    ]
    adapter = _alpaca_adapter({parent: _parent_order(legs=legs)})

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert sorted(row[0] for row in _close_execution_rows(database, parent)) == [4.0, 6.0]


def test_a_second_partial_leg_event_books_only_its_own_slice(database) -> None:
    """Two partial fills of one leg: the event quantity, never the cumulative, is booked."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    adapter._register_bracket_legs(parent, _parent_order(legs=[_leg()]))

    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(
                qty=4.0, cumulative=4.0, event="partial_fill", execution_id=""
            )
        )
    )
    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(qty=6.0, cumulative=10.0, event="fill", execution_id="")
        )
    )
    # A redelivery of the first slice is a skip, not a third row.
    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(
                qty=4.0, cumulative=4.0, event="partial_fill", execution_id=""
            )
        )
    )

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert [row[0] for row in _close_execution_rows(database, parent)] == [4.0, 6.0]


def test_a_partially_filled_leg_is_backfilled_up_to_its_cumulative(database) -> None:
    """A leg caught mid-fill reconciles its slice, then the rest once it completes."""
    parent = _persist_entry(database)
    partial = _alpaca_adapter(
        {parent: _parent_order(legs=[_leg(filled_qty=4.0, status="partially_filled")])}
    )
    assert asyncio.run(partial.reconcile_executions()) >= 1
    assert _ledger(database, DEP_ENTRY) == pytest.approx(6.0)

    complete = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    assert asyncio.run(complete.reconcile_executions()) >= 1

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert [row[0] for row in _close_execution_rows(database, parent)] == [4.0, 6.0]


def test_a_reconciled_leg_close_records_a_usable_price(database) -> None:
    """The fill price of a reconciled close is derived, never stored as 0.0 (#144)."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})

    asyncio.run(adapter.reconcile_executions())

    (qty, price, observed), = _close_execution_rows(database, parent)
    assert qty == pytest.approx(10.0)
    assert price == pytest.approx(95.0)
    assert observed == "derived"


def test_a_partial_leg_backfill_derives_the_remainder_price(database) -> None:
    """A backfill covering only part of the leg prices the missing slice, not 0.0.

    The leg's ``filled_avg_price`` is the average over its whole cumulative: the first
    slice was already recorded at 90, the leg's average is 95 over 10, so the missing 6
    derive to (95*10 - 90*4) / 6.
    """
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    adapter._register_bracket_legs(parent, _parent_order(legs=[_leg()]))
    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(
                qty=4.0, cumulative=4.0, event="partial_fill", price=90.0,
                execution_id="",
            )
        )
    )
    assert _ledger(database, DEP_ENTRY) == pytest.approx(6.0)

    asyncio.run(adapter.reconcile_executions())

    rows = _close_execution_rows(database, parent)
    assert [row[0] for row in rows] == [4.0, pytest.approx(6.0)]
    assert rows[0][1:] == (90.0, "observed")
    assert rows[1][1] == pytest.approx((95.0 * 10.0 - 90.0 * 4.0) / 6.0)
    assert rows[1][2] == "derived"


def test_a_delayed_leg_event_after_reconcile_is_not_double_counted(database) -> None:
    """A stale stream event whose slice reconcile already covered is skipped by the cap."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[_leg()])})
    asyncio.run(adapter.reconcile_executions())
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)

    # The event snapshot predates the reconcile: its cumulative (4) is below what is
    # already recorded for the leg (10), so nothing may be booked.
    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(
                qty=4.0, cumulative=4.0, event="partial_fill", execution_id=""
            )
        )
    )

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert [row[0] for row in _close_execution_rows(database, parent)] == [10.0]


def test_reconcile_books_no_leg_while_the_parent_fill_is_unrecoverable(database) -> None:
    """A leg closes the position the parent's fill opened: with the parent's own
    fill unbookable (no usable ``filled_avg_price``), no leg close may be booked
    on that pass - the ledger would go below zero (#144 review survivor)."""
    parent = _persist_entry(database, qty=5.0)  # only half the fill is recorded
    order = _parent_order(legs=[_leg(filled_qty=10.0)])
    order.filled_qty = 10.0
    order.filled_avg_price = None
    adapter = _alpaca_adapter({parent: order})

    assert asyncio.run(adapter.reconcile_executions()) == 0

    assert _close_execution_rows(database, parent) == []
    assert _ledger(database, DEP_ENTRY) == pytest.approx(5.0)


def test_a_leg_stream_event_is_capped_at_the_leg_cumulative(database) -> None:
    """The event's own quantity is not the leg's remaining quantity (#144 review
    survivor): 4 of the leg's 6 already recorded, an event claiming 6 books 2."""
    parent = _persist_entry(database)
    leg_order = _leg(filled_qty=6.0)
    adapter = _alpaca_adapter({parent: _parent_order(legs=[leg_order])})
    adapter._register_bracket_legs(parent, _parent_order(legs=[leg_order]))

    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(
                qty=4.0, cumulative=4.0, event="partial_fill", execution_id=""
            )
        )
    )
    asyncio.run(
        adapter._on_trade_update(
            _leg_fill_update(qty=6.0, cumulative=6.0, event="fill", execution_id="")
        )
    )

    # The leg filled 6 in total: 4 + the capped 2, never 4 + 6.
    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    assert [row[0] for row in _close_execution_rows(database, parent)] == [4.0, 2.0]


def test_a_close_is_capped_at_the_parent_signal_s_unclosed_quantity(database) -> None:
    """No double-booked fill may drive the ledger below zero (#144 review).

    Two distinct dedupe keys for closes of one 10-share parent: the second is capped at
    what remains unclosed, so the ledger ends at exactly 0 rather than -3.
    """
    parent = _persist_entry(database)

    first = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, qty=7.0, dedupe_key="k:leg-a:7")
    )
    second = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, qty=5.0, dedupe_key="k:leg-b:5")
    )
    third = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent, qty=1.0, dedupe_key="k:leg-c:1")
    )

    assert first == pytest.approx(7.0)
    assert second == pytest.approx(3.0)
    assert third == pytest.approx(0.0)
    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)
    assert [row[0] for row in _close_execution_rows(database, parent)] == [7.0, 3.0]


def test_a_close_of_a_parent_with_no_position_sign_is_refused(database) -> None:
    """A parent whose action is neither buy nor sell cannot be closed against.

    ``LiveSignal`` validates action to buy/sell, so the row is written directly - the
    refusal exists for rows that predate or bypass that validation.
    """
    parent = str(uuid4())
    with _db_core.get_session() as session:
        session.add(
            database.LiveSignalModel(
                id=parent,
                deployment_id=DEP_ENTRY,
                symbol="AAPL",
                action="hold",
                theoretical_price=100.0,
                timestamp=T0,
                source="internal",
            )
        )
        session.commit()

    persisted = database.record_live_broker_side_close_fill(
        **_close_fill_kwargs(database, parent)
    )

    assert persisted == pytest.approx(0.0)
    assert database.get_live_signal_metadata(database.broker_close_signal_id(parent)) is None


def test_a_broker_close_signal_does_not_displace_the_entry_for_trailing(database) -> None:
    """The close row is bookkeeping, not an entry: trailing must still find the entry (#144)."""
    parent = _persist_entry(database)
    database.record_live_broker_side_close_fill(**_close_fill_kwargs(database, parent))

    entries = database.find_latest_filled_live_entry_signals([DEP_ENTRY], ["AAPL"])

    assert entries["AAPL"]["signal_id"] == parent


def test_broker_close_fills_are_closing_rows_in_the_trades_payload(database, monkeypatch) -> None:
    """#799: a broker close is a closing row with realized PnL, never a slippage fill.

    A 10-share stop at 95 must not read as slippage against the 0.0 theoretical
    price, but its realized PnL (-50 against the 100 entry) belongs on the Live
    pages like any other closing fill.
    """

    parent = _persist_entry(database)
    database.record_live_broker_side_close_fill(**_close_fill_kwargs(database, parent))
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments_for_account",
        lambda _a: [SimpleNamespace(id=DEP_ENTRY, strategy_name="", account_id=ACCOUNT)],
    )
    monkeypatch.setattr(
        viewer.live_stats, "get_live_account_broker", lambda _a: "alpaca"
    )

    payload = asyncio.run(viewer.http_helpers._live_trades_payload(ACCOUNT))

    assert len(payload["trades"]) == 2
    by_id = {row["signal_id"]: row for row in payload["trades"]}
    assert set(by_id) == {parent, database.broker_close_signal_id(parent)}
    assert by_id[parent]["realized_pnl"] is None
    close = by_id[database.broker_close_signal_id(parent)]
    assert close["realized_pnl"] == pytest.approx(-50.0)
    assert close["realized_pnl_missing_reason"] is None
    assert close["slippage"] is None
    assert close["slippage_bps"] is None
    # The serializer still serves the close row (stats price it from actual prices) but
    # never a slippage against a theoretical price the close does not have.
    rows = database.list_live_signal_executions_for_deployments([DEP_ENTRY])
    close_rows = [row for row in rows if row["source"] == "broker_close"]
    assert len(close_rows) == 1
    assert close_rows[0]["slippage"] is None
    assert close_rows[0]["slippage_bps"] is None


def test_broker_close_rows_carry_their_own_source_and_fill_price(
    database, monkeypatch
) -> None:
    """The signals payload must not pass a broker close off as an internal
    signal at price 0.0: it gets its own source label and keeps the fill's
    ``actual_price`` for the chart marker (#144 review)."""

    parent = _persist_entry(database)
    database.record_live_broker_side_close_fill(**_close_fill_kwargs(database, parent))
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments_for_account",
        lambda _a: [SimpleNamespace(id=DEP_ENTRY, strategy_name="", account_id=ACCOUNT)],
    )

    payload = asyncio.run(viewer.http_helpers._live_signals_payload(ACCOUNT))

    by_id = {row["signal_id"]: row for row in payload["signals"]}
    close = by_id[database.broker_close_signal_id(parent)]
    assert close["source"] == "broker_close"
    assert close["theoretical_price"] == pytest.approx(0.0)
    assert close["actual_price"] == pytest.approx(95.0)
    assert by_id[parent]["source"] == "internal"


# ─── the re-placed exit protection of a partial exit (#350 on #277) ─────────
#
# A partial exit releases the bracket protection, submits the exit and re-places
# the remainder's SL/TP as a standalone OCO (or a lone stop/take-profit) whose
# ``client_order_id`` is ``{entry_signal_id}-reprotect-{exit_signal_id}`` -
# deliberately not a signal UUID. Its fills are broker-side closes of the
# remainder: they must reduce the entry's deployment ledger exactly like a
# bracket leg fill, or every later exit re-reads a stale ledger (#144 again,
# for every partially exited position).

REPROTECT_EXIT_ID = "33333333-3333-4333-8333-cccccccccccc"
REPROTECT_PARENT_ID = "44444444-5555-4444-8444-444444444444"
REPROTECT_TP_LEG_ID = "55555555-5555-4555-8555-555555555555"
REPROTECT_SL_LEG_ID = "66666666-6666-4666-8666-666666666666"
REPROTECT_LONE_ID = "77777777-7777-4777-8777-777777777777"


def _persist_exit_signal(database, *, deployment_id: str = DEP_ENTRY) -> str:
    """One persisted exit-only signal (the ``{exit}`` half of a reprotect id)."""
    signal = make_live_signal(
        deployment_id=deployment_id,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=T1,
        metadata={
            "exit_only": True,
            "risk_sizing_mode": "exit_only",
        },
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    return signal_id


def _reprotect_leg(
    *,
    order_id: str,
    order_type: str = "stop",
    side: str = "sell",
    filled_qty: float = 0.0,
    status: str = "new",
    stop_price: float = 190.0,
    limit_price: float | None = None,
    client_order_id: str | None = None,
) -> FakeAlpacaOrder:
    """The stop leg of a re-placed OCO, as Alpaca nests it.

    Alpaca gives each leg its own UUID-shaped ``client_order_id`` - it does
    NOT inherit the parent's ``-reprotect`` id, which is why leg fills rely
    on the broker-order-id map.
    """
    return FakeAlpacaOrder(
        id=order_id,
        client_order_id=client_order_id or str(uuid4()),
        symbol="AAPL",
        side=_ORDER_SIDES[side],
        order_type=_ORDER_TYPES[order_type],
        order_class=OrderClass.SIMPLE,
        qty=6.0,
        status=_ORDER_STATUSES[status],
        stop_price=stop_price,
        limit_price=limit_price,
        filled_qty=filled_qty,
        filled_avg_price=95.0 if filled_qty else None,
        filled_at=T1 if filled_qty else None,
        submitted_at=T0,
        parent_order_id=REPROTECT_PARENT_ID,
    )


def _reprotect_order(
    *,
    client_order_id: str,
    legs: list[FakeAlpacaOrder] | None = None,
    order_id: str = REPROTECT_PARENT_ID,
    status: str = "new",
    filled_qty: float = 0.0,
    order_class: Any = None,
) -> FakeAlpacaOrder:
    """A re-placed protection order in Alpaca's real shape.

    An ``oco`` parent IS the take-profit: a ``limit`` order carrying
    ``limit_price`` whose only leg is the stop. A lone order (``legs=None``)
    is a plain stop or take-profit with ``order_class="simple"``.
    """
    is_oco = legs is not None
    return FakeAlpacaOrder(
        id=order_id,
        client_order_id=client_order_id,
        symbol="AAPL",
        side=OrderSide.SELL,
        order_type=OrderType.LIMIT,
        order_class=(
            order_class
            if order_class is not None
            else (OrderClass.OCO if is_oco else OrderClass.SIMPLE)
        ),
        qty=6.0,
        status=_ORDER_STATUSES[status],
        limit_price=210.0 if is_oco else None,
        legs=list(legs or []),
        filled_qty=filled_qty,
        filled_avg_price=95.0 if filled_qty else None,
        filled_at=T1 if filled_qty else None,
        submitted_at=T0,
    )


def _reprotect_fill_update(
    *,
    order_id: str,
    client_order_id: str,
    qty: float = 6.0,
    order_type: str = "stop",
    side: str = "sell",
) -> FakeAlpacaTradeUpdate:
    """A trade update for a fill of re-placed exit protection."""
    return FakeAlpacaTradeUpdate(
        event="fill",
        qty=qty,
        price=95.0,
        timestamp=T1,
        execution_id="exec-reprotect-1",
        order=FakeAlpacaOrder(
            id=order_id,
            client_order_id=client_order_id,
            symbol="AAPL",
            side=_ORDER_SIDES[side],
            order_type=_ORDER_TYPES[order_type],
            qty=qty,
            status=OrderStatus.FILLED,
            filled_qty=qty,
            filled_avg_price=95.0,
            filled_at=T1,
            submitted_at=T0,
        ),
    )


def _reconciliation_flags(database) -> list[dict[str, Any]]:
    return [
        row
        for row in database.list_live_control_audit(limit=200)
        if row["action"] == database.LEDGER_RECONCILIATION_AUDIT_ACTION
    ]


def test_a_reprotect_leg_fill_on_the_stream_reduces_the_entry_ledger(database) -> None:
    """The OCO leg's fill arrives before any registration reached it.

    Its ``client_order_id`` is ``{entry}-reprotect-{exit}``: not a signal UUID,
    so the fill must be attributed through the embedded entry id and booked
    against that signal's deployment - once.
    """
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    adapter = _alpaca_adapter()

    coid = f"{parent}-reprotect-{exit_id}"
    update = _reprotect_fill_update(
        order_id=REPROTECT_SL_LEG_ID, client_order_id=coid
    )
    asyncio.run(adapter._on_trade_update(update))
    asyncio.run(adapter._on_trade_update(update))  # redelivery

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert [row[2] for row in close_rows] == [6.0]


def test_a_reconciled_reprotect_leg_fill_reduces_the_entry_ledger_once(database) -> None:
    """After a restart the in-memory leg map is empty; the connect pass must
    find the re-placed OCO by its ``-reprotect`` client order id, learn its
    legs and backfill the filled one - and a second pass must add nothing."""
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    coid = f"{parent}-reprotect-{exit_id}"
    oco = _reprotect_order(
        client_order_id=coid,
        legs=[
            _reprotect_leg(
                order_id=REPROTECT_SL_LEG_ID,
                status="canceled",
            ),
        ],
        # The OCO parent IS the take-profit: it filled while the stream was
        # down, and its fill is a separate fill from the (cancelled) stop's.
        status="filled",
        filled_qty=6.0,
    )
    client = FakeAlpacaTradingClient(orders=[oco])
    adapter = _alpaca_adapter(client=client)

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    assert adapter._bracket_leg_order_id_to_signal_id[REPROTECT_PARENT_ID] == parent
    assert adapter._bracket_leg_order_id_to_signal_id[REPROTECT_SL_LEG_ID] == parent

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert [row[2] for row in close_rows] == [6.0]


def test_a_reconciled_reprotect_stop_leg_fill_reduces_the_entry_ledger_once(database) -> None:
    """The other half of the real OCO shape: the stop leg filled while the
    take-profit parent was cancelled - booked once over two passes."""
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    coid = f"{parent}-reprotect-{exit_id}"
    oco = _reprotect_order(
        client_order_id=coid,
        status="canceled",
        legs=[
            _reprotect_leg(
                order_id=REPROTECT_SL_LEG_ID,
                filled_qty=6.0,
                status="filled",
            ),
        ],
    )
    client = FakeAlpacaTradingClient(orders=[oco])
    adapter = _alpaca_adapter(client=client)

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    assert adapter._bracket_leg_order_id_to_signal_id[REPROTECT_SL_LEG_ID] == parent

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert [row[2] for row in close_rows] == [6.0]


def test_a_lone_reprotect_order_fill_is_booked_and_reconciled(database) -> None:
    """A re-placed lone stop/take-profit has no legs: the order id itself is
    the fill's identity, on the stream and in the reconcile scan."""
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    coid = f"{parent}-reprotect-{exit_id}"
    lone = _reprotect_order(
        client_order_id=coid, order_id=REPROTECT_LONE_ID, legs=None
    )
    # The order itself filled: mark it filled for the reconcile leg.
    lone.status = OrderStatus.FILLED
    lone.filled_qty = 6.0
    lone.filled_avg_price = 95.0
    lone.filled_at = T1
    adapter = _alpaca_adapter(client=FakeAlpacaTradingClient(orders=[lone]))

    asyncio.run(adapter.reconcile_executions())

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    assert adapter._bracket_leg_order_id_to_signal_id[REPROTECT_LONE_ID] == parent

    asyncio.run(adapter.reconcile_executions())
    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)


def test_placing_reprotect_protection_registers_its_legs(database) -> None:
    """``_place_exit_protection`` must teach the leg map at submit time, so a
    leg fill arriving before the next connect is attributed immediately.

    The OCO parent's own id is registered too: it IS the take-profit, and
    its fill is a separate fill from the stop leg's.
    """
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    adapter = _alpaca_adapter()
    # Re-protection sells against the remainder's position: the fake refuses
    # a sell the book cannot cover, so seed the position it protects.
    client = FakeAlpacaTradingClient(
        positions=[
            FakeAlpacaPositionRow(symbol="AAPL", qty=10.0, avg_entry_price=95.0)
        ],
        # Between the stop (190) and the take profit (210): both legs rest.
        mark_prices={"AAPL": 200.0},
    )
    plan = {
        "symbol": "AAPL",
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": 210.0,
        "stop_limit_price": None,
        "entry_signal_id": parent,
    }

    placed = asyncio.run(
        adapter._place_exit_protection(
            client, plan, qty=6.0, signal_id=exit_id, reason="test"
        )
    )

    assert placed is True
    oco = client.submissions[0]
    assert len(oco.legs) == 1, "an OCO nests only its stop leg; the parent IS the TP"
    assert adapter._bracket_leg_order_id_to_signal_id == {
        oco.id: parent,
        oco.legs[0].id: parent,
    }


def test_placing_a_lone_reprotect_stop_registers_the_order_id(database) -> None:
    """A lone re-placed stop has no legs: its own order id is registered so
    its fill routes to the entry's ledger."""
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    adapter = _alpaca_adapter()
    client = FakeAlpacaTradingClient(
        positions=[
            FakeAlpacaPositionRow(symbol="AAPL", qty=10.0, avg_entry_price=95.0)
        ],
        # Between the stop (190) and the take profit (210): both legs rest.
        mark_prices={"AAPL": 200.0},
    )
    plan = {
        "symbol": "AAPL",
        "side": "sell",
        "stop_price": 190.0,
        "take_profit_price": None,
        "stop_limit_price": None,
        "entry_signal_id": parent,
    }

    asyncio.run(
        adapter._place_exit_protection(
            client, plan, qty=6.0, signal_id=exit_id, reason="test"
        )
    )

    assert adapter._bracket_leg_order_id_to_signal_id == {
        client.submissions[0].id: parent
    }


def test_a_reprotect_fill_without_an_entry_id_is_flagged_not_dropped(database) -> None:
    """``{exit}-reprotect`` names no entry: the fill must surface as
    ``ledger_reconciliation_required`` instead of vanishing."""
    _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    adapter = _alpaca_adapter()

    update = _reprotect_fill_update(
        order_id=REPROTECT_SL_LEG_ID,
        client_order_id=f"{exit_id}-reprotect",
    )
    asyncio.run(adapter._on_trade_update(update))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["target_id"] == f"{ACCOUNT}:AAPL"
    assert flags[0]["detail"]["cause"] == "alpaca_reprotect_fill_unattributed"


def test_a_reprotect_fill_with_an_unknown_entry_id_is_flagged(database) -> None:
    """A ``-reprotect`` id whose leading UUID is no known entry signal is
    unattributable too - flagged, never guessed into a ledger."""
    _persist_entry(database)
    adapter = _alpaca_adapter()

    update = _reprotect_fill_update(
        order_id=REPROTECT_SL_LEG_ID,
        client_order_id=f"{str(uuid4())}-reprotect-{REPROTECT_EXIT_ID}",
    )
    asyncio.run(adapter._on_trade_update(update))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "alpaca_reprotect_fill_unattributed"


def test_a_reprotect_take_profit_fill_on_the_parent_is_booked_once(database) -> None:
    """The OCO parent IS the take-profit: its fill arrives on the stream with
    the ``-reprotect`` client order id and must reduce the ledger exactly
    once across a redelivery."""
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    adapter = _alpaca_adapter()

    update = _reprotect_fill_update(
        order_id=REPROTECT_PARENT_ID,
        client_order_id=f"{parent}-reprotect-{exit_id}",
        order_type="limit",
    )
    asyncio.run(adapter._on_trade_update(update))
    asyncio.run(adapter._on_trade_update(update))  # redelivery

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)
    close_rows = [
        row for row in _executions(database) if row[0] == database.broker_close_signal_id(parent)
    ]
    assert [row[2] for row in close_rows] == [6.0]


def test_a_registered_reprotect_leg_fill_with_a_uuid_client_order_id_is_booked(
    database,
) -> None:
    """Alpaca gives the OCO stop leg its own UUID-shaped client order id: the
    fill is attributed through the learned broker-order-id map, not the
    client order id."""
    parent = _persist_entry(database)
    exit_id = _persist_exit_signal(database)
    adapter = _alpaca_adapter()
    asyncio.run(
        adapter._register_reprotect_attribution(
            FakeAlpacaTradingClient(),
            {"entry_signal_id": parent},
            _reprotect_order(
                client_order_id=f"{parent}-reprotect-{exit_id}",
                legs=[_reprotect_leg(order_id=REPROTECT_SL_LEG_ID)],
            ),
            nested_lookup=False,
        )
    )

    update = _reprotect_fill_update(
        order_id=REPROTECT_SL_LEG_ID,
        client_order_id=str(uuid4()),  # the leg's own broker-assigned id
        order_type="stop",
    )
    asyncio.run(adapter._on_trade_update(update))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(4.0)


def test_an_unregistered_reprotect_leg_fill_with_a_uuid_client_order_id_is_flagged(
    database,
) -> None:
    """When the nested re-read at placement failed, the stop leg's fill
    arrives with a UUID client order id that names no signal on this account:
    it must be flagged for reconciliation as an unattributed-or-foreign fill
    (#429/#350 S1), never booked against a phantom signal."""
    _persist_entry(database)
    adapter = _alpaca_adapter()

    update = _reprotect_fill_update(
        order_id=REPROTECT_SL_LEG_ID,
        client_order_id=str(uuid4()),
        order_type="stop",
    )
    asyncio.run(adapter._on_trade_update(update))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    flags = _reconciliation_flags(database)
    assert len(flags) == 1
    assert flags[0]["detail"]["cause"] == "alpaca_foreign_order_fill"


def test_the_reprotect_client_order_id_fits_alpacas_limit() -> None:
    """``{entry}-reprotect-{exit}`` with two real UUIDs is 83 chars; Alpaca's
    ``client_order_id`` schema allows 128."""
    coid = f"{uuid4()}-reprotect-{uuid4()}"
    assert len(coid) == 83
    assert len(coid) <= 128


# ─── unreadable money fields fail closed (#280) ────────────────────────────────────────────────

ORDER_B_ID = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
LEG_B_ID = "cccccccc-dddd-4eee-8fff-000000000000"
LEG_BAD_ID = "dddddddd-eeee-4fff-8aaa-111111111111"


def test_an_unreadable_leg_quantity_skips_only_that_signal(database, caplog) -> None:
    """A leg ``filled_qty`` nobody can read is skipped per signal, nothing more.

    The parent fill booked earlier in the same reconcile call is kept, no leg
    row is written for it, a WARNING is logged, and the next signal in the page
    still reconciles (#280).
    """
    parent_bad = _persist_entry(database)
    parent_good = _persist_entry(
        database, deployment_id=DEP_OTHER, broker_order_id=ORDER_B_ID
    )
    bad_order = _parent_order(legs=[_leg(order_id=LEG_BAD_ID, filled_qty="junk")])
    bad_order.filled_qty = 12.0  # two shares of the parent's own fill still unbooked
    good_order = _parent_order(legs=[_leg(order_id=LEG_B_ID)])
    good_order.id = ORDER_B_ID
    adapter = _alpaca_adapter(
        client=FakeAlpacaTradingClient(orders=[bad_order, good_order])
    )

    with caplog.at_level(logging.WARNING):
        recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 1
    # The unreadable leg raised MoneyParseError inside the pass: the signal was
    # skipped with a warning, its already-booked parent fill kept, and its leg
    # wrote no row.
    assert database.get_live_signal_filled_qty(parent_bad) == pytest.approx(12.0)
    assert _close_execution_rows(database, parent_bad) == []
    assert _ledger(database, DEP_ENTRY) == pytest.approx(12.0)
    assert any(
        "unreadable order data" in record.getMessage() for record in caplog.records
    )
    # The next signal in the page reconciled normally.
    assert _ledger(database, DEP_OTHER) == pytest.approx(0.0)
    assert [row[0] for row in _close_execution_rows(database, parent_good)] == [10.0]


def test_a_leg_fill_with_an_unreadable_cumulative_persists_nothing(
    database, caplog
) -> None:
    """The stream path fails closed too: an unreadable ``order.filled_qty`` on a
    leg trade update writes no row, and ``_on_trade_update`` survives to
    process the next update (#280)."""
    parent = _persist_entry(database)
    adapter = _alpaca_adapter()
    adapter._register_bracket_legs(parent, _parent_order(legs=[_leg()]))

    with caplog.at_level(logging.WARNING):
        asyncio.run(adapter._on_trade_update(_leg_fill_update(cumulative="junk")))

    assert _close_execution_rows(database, parent) == []
    assert _ledger(database, DEP_ENTRY) == pytest.approx(10.0)
    assert any(
        "Failed to process trade update" in record.getMessage()
        for record in caplog.records
    )

    # The handler did not die: the next, readable update books normally.
    asyncio.run(adapter._on_trade_update(_leg_fill_update(execution_id="exec-after")))

    assert _ledger(database, DEP_ENTRY) == pytest.approx(0.0)


# ─── foreign fills (#429) ──────────────────────────────────────────────────────────────
#
# A second process trading the same broker account produces fills whose
# client order ids are UUIDs this daemon's database does not know - or knows
# only under another account's deployment. Booking either would write an
# execution against a signal that is not this account's (the foreign-key
# violation used to be the only thing stopping the unknown case). The fill is
# not booked; an ERROR with a stable alert key is the surface.

FOREIGN_DEPLOYMENT = "99999999-9999-4999-8999-999999999999"


def _signal_fill_update(
    *,
    client_order_id: str,
    order_id: str,
    side: str = "buy",
    order_type: str = "market",
) -> FakeAlpacaTradeUpdate:
    """A plain order fill trade update, as the stream delivers it."""
    return FakeAlpacaTradeUpdate(
        event="fill",
        qty=1.0,
        price=100.0,
        timestamp=T1,
        execution_id="exec-foreign-1",
        order=FakeAlpacaOrder(
            id=order_id,
            client_order_id=client_order_id,
            symbol="AAPL",
            side=_ORDER_SIDES[side],
            order_type=_ORDER_TYPES[order_type],
            qty=1.0,
            status=OrderStatus.FILLED,
            filled_qty=1.0,
            filled_avg_price=100.0,
            filled_at=T1,
            submitted_at=T0,
        ),
    )


def _foreign_fill_errors(caplog) -> list:
    return [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and "fill for a signal not owned by this account" in record.getMessage()
    ]


def test_a_fill_for_a_uuid_unknown_to_the_db_is_not_booked(database, caplog) -> None:
    """#429: a well-formed UUID client order id naming no signal is foreign or
    unattributed - alerted once with an alert key, never inserted, never the
    generic processing failure."""
    adapter = _alpaca_adapter()
    order_id = str(uuid4())
    update = _signal_fill_update(
        client_order_id=str(uuid4()), order_id=order_id
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._on_trade_update(update))
        # A redelivery of the same order alerts once, not per event.
        asyncio.run(adapter._on_trade_update(update))

    assert _executions(database) == []
    assert not any(
        "Failed to process trade update" in record.getMessage()
        for record in caplog.records
    )
    errors = _foreign_fill_errors(caplog)
    assert len(errors) == 1
    data = errors[0].data
    assert data["broker_order_id"] == order_id
    assert data["client_order_id"] == update.order.client_order_id
    assert data["alert"] == "foreign_order_fill_not_booked"
    assert data["alert_key"]


def test_a_fill_for_another_accounts_signal_is_not_booked(database, caplog) -> None:
    """#429: the signal exists, but its deployment lives on another account -
    booking it would corrupt that account's ledger, so it is not booked here
    either."""
    seed_live_deployments(database, [FOREIGN_DEPLOYMENT], account_id="other-account")
    foreign_signal = make_live_signal(
        deployment_id=FOREIGN_DEPLOYMENT,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=T0,
        metadata={},
    )
    foreign_signal_id, created = database.save_live_signal(foreign_signal)
    assert created
    adapter = _alpaca_adapter()
    order_id = str(uuid4())
    update = _signal_fill_update(
        client_order_id=foreign_signal_id, order_id=order_id
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._on_trade_update(update))

    assert _executions(database) == []
    errors = _foreign_fill_errors(caplog)
    assert len(errors) == 1
    assert errors[0].data["client_order_id"] == foreign_signal_id


def test_a_fill_for_this_accounts_signal_still_books(database, caplog) -> None:
    """The guard must not eat real fills: a signal on THIS account's
    deployment books exactly as before."""
    _persist_entry(database)
    adapter = _alpaca_adapter()
    # An exit-side fill of the same deployment's signal is the shape that
    # reaches the booking path with a UUID client order id.
    exit_signal = make_live_signal(
        deployment_id=DEP_ENTRY,
        symbol="AAPL",
        action="sell",
        theoretical_price=95.0,
        timestamp=T1,
        metadata={"exit_only": True, "risk_sizing_mode": "exit_only"},
    )
    exit_signal_id, created = database.save_live_signal(exit_signal)
    assert created
    update = _signal_fill_update(
        client_order_id=exit_signal_id,
        order_id=str(uuid4()),
        side="sell",
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._on_trade_update(update))

    assert _foreign_fill_errors(caplog) == []
    booked = [
        row for row in _executions(database) if row[0] == exit_signal_id
    ]
    assert len(booked) == 1
    assert _ledger(database, DEP_ENTRY) == pytest.approx(9.0)
