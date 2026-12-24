"""The daemon-start alert for Alpaca pending entries that filled after expiry (#580).

Every test drives ``AlpacaLiveAdapter.connect`` against the broker fake, because
connect is the only place this adapter reconciles.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, OrderType, TimeInForce

import live_runner.daemon as daemon
import live_runner.late_pending_fills as late_pending_fills
from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.ledger import store
from shared.alerts import AlertLogHandler
from tests.fakes.alpaca import FakeAlpacaOrder, FakeAlpacaTradingClient, fake_alpaca_transport
from tests.helpers.live_ledger import persist_pending_entry

ACCOUNT = "alpaca-secret-account-580"
DEPLOYMENT = "dep-late-fill"
EXPIRY = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
SIGNAL_TIME = EXPIRY - timedelta(hours=2)
LATE = EXPIRY + timedelta(hours=1)
EARLY = EXPIRY - timedelta(hours=1)
MARKERS = {
    late_pending_fills.LATE_FILL_ALERT,
    late_pending_fills.FILL_TIME_UNKNOWN_ALERT,
    late_pending_fills.CHECK_FAILED_ALERT,
}


@pytest.fixture
def logs(caplog):
    """The `live-runner` logger does not propagate; attach caplog's handler to it."""
    target = logging.getLogger("trading.live-runner")
    target.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="trading.live-runner")
    yield caplog
    target.removeHandler(caplog.handler)


@pytest.fixture
def ledger(isolated_db, monkeypatch):
    from live_runner import accounts_store

    monkeypatch.setattr(
        accounts_store, "get_live_account", lambda _id: SimpleNamespace(broker="alpaca")
    )
    database, _engine, _data_dir = isolated_db
    return database


def _order_id(label: str) -> str:
    """A UUID, as at the broker: the ledger books no fill under any other id."""
    return str(uuid5(NAMESPACE_URL, f"late-fill-580:{label}"))


ORDER_1, ORDER_2 = _order_id("1"), _order_id("2")


def _entry(database, order_id: str = ORDER_1, **kwargs: Any) -> str:
    kwargs.setdefault("expiry_time", EXPIRY.isoformat())
    return persist_pending_entry(
        database,
        DEPLOYMENT,
        account_id=ACCOUNT,
        action="buy",
        timestamp=SIGNAL_TIME,
        order_type="limit",
        broker_order_id=order_id,
        requested_qty=10.0,
        **kwargs,
    )


def _order(
    signal_id: str,
    *,
    order_id: str = ORDER_1,
    filled_at: Any = LATE,
    updated_at: Any = None,
    filled_qty: Any = 10.0,
    status: Any = OrderStatus.FILLED,
    stop_status: Any = OrderStatus.NEW,
    target_filled: bool = False,
) -> FakeAlpacaOrder:
    def _leg(name: str, kind: Any, leg_status: Any, qty: float = 0.0) -> FakeAlpacaOrder:
        return FakeAlpacaOrder(
            id=_order_id(f"{order_id}-{name}"),
            client_order_id="",
            symbol="AAPL",
            side=OrderSide.SELL,
            qty=10.0,
            order_type=kind,
            status=leg_status,
            filled_qty=qty,
            filled_avg_price=110.0 if qty else None,
            filled_at=LATE + timedelta(hours=1) if qty else None,
            parent_order_id=order_id,
        )

    order = FakeAlpacaOrder(
        id=order_id,
        client_order_id=signal_id,
        symbol="AAPL",
        qty=10.0,
        order_type=OrderType.LIMIT,
        order_class=OrderClass.BRACKET,
        time_in_force=TimeInForce.GTC,
        limit_price=99.0,
        status=status,
        filled_qty=filled_qty,
        filled_avg_price=99.0,
        filled_at=filled_at,
        legs=[
            _leg("stop", OrderType.STOP, stop_status),
            _leg(
                "target",
                OrderType.LIMIT,
                OrderStatus.FILLED if target_filled else OrderStatus.NEW,
                10.0 if target_filled else 0.0,
            ),
        ],
    )
    order.updated_at = updated_at  # type: ignore[attr-defined]
    return order


def _connect(*orders: FakeAlpacaOrder, daemon_start: bool = True) -> FakeAlpacaTradingClient:
    """One process start: a new adapter connects and reconciles."""
    client = FakeAlpacaTradingClient(orders=list(orders))

    async def _run() -> None:
        if daemon_start:
            account = SimpleNamespace(id=ACCOUNT, broker="alpaca")
            adapter = daemon._create_adapter_for_account(account)  # type: ignore[arg-type]
        else:
            adapter = AlpacaLiveAdapter(
                api_key="k", secret_key="s", paper=True, account_id=ACCOUNT
            )
        assert adapter is not None
        await adapter.connect()
        await adapter.disconnect()

    with fake_alpaca_transport(client):
        asyncio.run(_run())
    return client


@pytest.fixture(autouse=True)
def _daemon_factory(monkeypatch):
    """The daemon's own factory path, minus the credential lookup."""
    monkeypatch.setattr(
        daemon,
        "find_broker_spec",
        lambda _broker: lambda account, **_kwargs: AlpacaLiveAdapter(
            api_key="k", secret_key="s", paper=True, account_id=account.id
        ),
    )


def _alerts(logs) -> list[logging.LogRecord]:
    return [
        record
        for record in logs.records
        if getattr(record, "data", {}).get("alert") in MARKERS
    ]


def _markers(logs) -> list[str]:
    return [record.data["alert"] for record in _alerts(logs)]


def test_late_fill_alerts_once_with_the_facts_the_operator_needs(ledger, logs) -> None:
    signal_id = _entry(ledger)
    order = _order(signal_id)

    client = _connect(order)

    assert _markers(logs) == [late_pending_fills.LATE_FILL_ALERT]
    text = _alerts(logs)[0].getMessage()
    for fact in (DEPLOYMENT, "AAPL", EXPIRY.isoformat(), LATE.isoformat()):
        assert fact in text
    assert "kept with its stop" in text
    assert store.get_live_signal_filled_qty(signal_id) == 10.0
    # Alert only: nothing was sent to the broker.
    assert (client.submissions, client.cancels, client.replacements, client.close_calls) == (
        [], [], [], [],
    )

    _connect(order)
    assert len(_alerts(logs)) == 1


def test_alert_carries_no_account_id(ledger, logs) -> None:
    _connect(_order(_entry(ledger)))

    [record] = _alerts(logs)
    assert ACCOUNT not in record.getMessage()
    assert ACCOUNT not in repr(record.data)


def test_fill_exactly_at_the_expiry_is_late(ledger, logs) -> None:
    """The runner's sweep treats the expiry instant itself as expired."""
    _connect(_order(_entry(ledger), filled_at=EXPIRY))

    assert _markers(logs) == [late_pending_fills.LATE_FILL_ALERT]


@pytest.mark.parametrize(
    ("entry", "order"),
    [
        ({}, {"filled_at": EARLY}),
        # Reconciled long after expiry, last touched late: the fill time decides.
        ({}, {"filled_at": EARLY, "updated_at": LATE}),
        # No fill time, but the order's last change already was before expiry.
        ({}, {"filled_at": None, "updated_at": EARLY}),
        ({"expiry_time": None}, {}),
        ({}, {"filled_qty": 0.0, "status": OrderStatus.CANCELED, "filled_at": None}),
    ],
    ids=["early", "early-updated-late", "last-change-early", "no-expiry", "unfilled"],
)
def test_no_alert(ledger, logs, entry: dict[str, Any], order: dict[str, Any]) -> None:
    _connect(_order(_entry(ledger, **entry), **order))

    assert _alerts(logs) == []


def test_late_fill_the_running_daemon_already_booked_does_not_alert(ledger, logs) -> None:
    """Fully booked from the stream: it did not happen while the daemon was down."""
    _connect(_order(_entry(ledger, filled_qty=10.0)))

    assert _alerts(logs) == []


@pytest.mark.parametrize("booked_before", [0.0, 2.0])
def test_partial_late_fill_alerts_without_promising_a_stop(
    ledger, logs, booked_before: float
) -> None:
    signal_id = _entry(ledger, filled_qty=booked_before)

    _connect(
        _order(
            signal_id,
            filled_qty=4.0,
            status=OrderStatus.PARTIALLY_FILLED,
            stop_status=OrderStatus.HELD,
        )
    )

    assert _markers(logs) == [late_pending_fills.LATE_FILL_ALERT]
    text = _alerts(logs)[0].getMessage()
    assert "partly filled" in text
    assert "kept with its stop" not in text


def test_remainder_filling_late_alerts_after_an_on_time_partial(ledger, logs) -> None:
    signal_id = _entry(ledger)
    _connect(
        _order(
            signal_id,
            filled_qty=4.0,
            filled_at=EARLY,
            status=OrderStatus.PARTIALLY_FILLED,
        )
    )
    assert _alerts(logs) == []

    _connect(_order(signal_id))
    assert _markers(logs) == [late_pending_fills.LATE_FILL_ALERT]


@pytest.mark.parametrize("filled_at", [None, "not-a-time", "2026-01-05"])
@pytest.mark.parametrize("updated_at", [None, LATE])
def test_unknown_fill_time_is_reported_as_unknown(
    ledger, logs, filled_at: Any, updated_at: Any
) -> None:
    order = _order(_entry(ledger), filled_at=filled_at, updated_at=updated_at)

    _connect(order)
    _connect(order)

    assert _markers(logs) == [late_pending_fills.FILL_TIME_UNKNOWN_ALERT]
    assert "fill time: unknown" in _alerts(logs)[0].getMessage()


def test_unreadable_expiry_is_reported_as_unknown(ledger, logs) -> None:
    order = _order(_entry(ledger, expiry_time="garbage"))

    _connect(order)
    _connect(order)

    assert _markers(logs) == [late_pending_fills.FILL_TIME_UNKNOWN_ALERT]
    assert "expiry: unknown" in _alerts(logs)[0].getMessage()


def test_fill_booked_by_preflight_still_alerts_at_the_daemon_start(ledger, logs) -> None:
    """Preflight connects, and so books the fill, without an alert channel."""
    signal_id = _entry(ledger)
    order = _order(signal_id)

    _connect(order, daemon_start=False)
    assert _alerts(logs) == []
    assert store.get_live_signal_filled_qty(signal_id) == 10.0

    _connect(order)
    assert _markers(logs) == [late_pending_fills.LATE_FILL_ALERT]


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        ({"target_filled": True}, "may already be closed"),
        ({"stop_status": OrderStatus.CANCELED}, "no working stop"),
    ],
)
def test_text_does_not_claim_a_stop_that_is_gone(
    ledger, logs, order: dict[str, Any], expected: str
) -> None:
    _connect(_order(_entry(ledger), **order))

    text = _alerts(logs)[0].getMessage()
    assert expected in text
    assert "kept with its stop" not in text


@pytest.mark.parametrize(
    "broken", ["get_live_reconciled_entry_fill", "stamp_live_pending_entry_late_fill_alerted"]
)
def test_a_failing_check_never_stops_reconciliation(
    ledger, logs, monkeypatch, broken: str
) -> None:
    first, second = _entry(ledger), _entry(ledger, order_id=ORDER_2)
    orders = (_order(first), _order(second, order_id=ORDER_2))

    def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(late_pending_fills, broken, _raise)
        _connect(*orders)

    assert late_pending_fills.CHECK_FAILED_ALERT in _markers(logs)
    assert store.get_live_signal_filled_qty(first) == 10.0
    assert store.get_live_signal_filled_qty(second) == 10.0

    # Not marked as reported, so the next start repeats the check.
    logs.clear()
    _connect(*orders)
    assert _markers(logs) == [late_pending_fills.LATE_FILL_ALERT] * 2


def test_two_late_fills_of_one_deployment_and_symbol_both_page(ledger, logs) -> None:
    """The ops sink drops a repeated key inside its window: orders need their own."""
    orders = (
        _order(_entry(ledger)),
        _order(_entry(ledger, order_id=ORDER_2), order_id=ORDER_2),
    )
    _connect(*orders)

    keys: list[str] = []
    sink = SimpleNamespace(submit=lambda _payload, *, dedup_key: keys.append(dedup_key))
    handler = AlertLogHandler(sink)  # type: ignore[arg-type]
    for record in _alerts(logs):
        handler.emit(record)

    assert len(keys) == len(set(keys)) == 2
