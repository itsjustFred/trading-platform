"""#134: every live trade must carry the data a slippage model needs.

The #125 entry-deviation gate already fetches a broker quote for entries, but
until this change the quote, the timing chain and the order context lived only
in signal metadata (or nowhere): rejected signals were logged and dropped, and
a fill could not say which quote it was judged against or when the order left
the process.

Pinned here:

* ``live_signals`` projects the quote snapshot and the timing chain
  (``producer_at`` / ``message_received_at`` / ``order_submitted_at`` /
  ``broker_ack_at``) into real columns; ``live_executions`` carries the
  broker's ``order_type`` and ``requested_qty``.
* Refusals before the broker request land in ``live_signal_rejections`` -
  never in ``live_signals``, which asserts an order may exist - with the
  gate's quote record attached, deduped like signal rows, and persisted
  best-effort so bookkeeping can never reach the order path.
* ``list_live_signal_executions_for_deployments`` splits the legacy
  ``actual - theoretical`` slippage into ``signal_delay_bps`` (quote at
  submit vs signal price), ``execution_slippage_bps`` (fill vs that quote)
  and ``spread_bps``, all adverse-positive; a fill whose signal has no usable
  snapshot is flagged ``quote_snapshot_missing``, never silently zero.
* Both broker paths stamp submit/ack around the broker call and record the
  order context on stream and reconciliation fills.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlmodel import select

import live_runner.daemon as daemon
from live_runner.base_adapter import LiveQuote
from live_runner.ledger.store import list_live_signal_executions_for_deployments
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveAccountModel,
    LiveDeploymentModel,
    LiveExecutionModel,
    LiveSignalModel,
    LiveSignalRejectionModel,
)
from shared.models import (
    LiveDeploymentConfig,
    LiveExecution,
    LiveSignal,
)

DEPLOYMENT = "12345678-1234-4234-8234-123456789012"
ACCOUNT = "acct-quote-snapshot"

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)

_QUOTE_METADATA = {
    "entry_quote_bid": 99.9,
    "entry_quote_ask": 100.1,
    "entry_quote_side": "ask",
    "entry_quote_price": 100.1,
    "entry_quote_time": "2026-11-10T11:59:59+00:00",
    "entry_quote_source": "AlpacaLiveAdapter",
    "entry_quote_time_source": "broker",
    "entry_quote_age_seconds": 1.0,
    "received_at": "2026-11-10T11:59:58+00:00",
    "received_at_local": "2026-11-10T11:59:58.500+00:00",
}


@pytest.fixture
def db(isolated_db):
    database, _engine, _data_dir = isolated_db
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(LiveAccountModel(id=ACCOUNT, broker="fixture", name=ACCOUNT))
        session.flush()
        session.add(
            LiveDeploymentModel(
                id=DEPLOYMENT,
                strategy_name="quote-snapshot",
                account_id=ACCOUNT,
                symbols_json=["AAPL"],
                timeframe="1h",
                status="ACTIVE",
            )
        )
        session.commit()
    return database


def _signal(
    *,
    action: str = "buy",
    metadata: dict[str, Any] | None = None,
    theoretical_price: float = 100.0,
) -> LiveSignal:
    return LiveSignal(
        deployment_id=DEPLOYMENT,
        symbol="AAPL",
        action=action,
        theoretical_price=theoretical_price,
        timestamp=NOW,
        metadata=dict(metadata if metadata is not None else _QUOTE_METADATA),
    )


def _execution(
    signal: LiveSignal,
    *,
    price: float = 100.2,
    qty: float = 1.0,
    order_type: str | None = "market",
    requested_qty: float | None = 1.0,
    key: str | None = None,
) -> LiveExecution:
    return LiveExecution(
        signal_id=signal.id,
        actual_price=price,
        actual_price_observed="observed",
        filled_qty=qty,
        commission=0.0,
        timestamp=NOW + timedelta(seconds=30),
        broker_order_id="order-1",
        dedupe_key=key or f"test:{uuid4()}",
        order_type=order_type,
        requested_qty=requested_qty,
    )


def _signal_row(database, signal: LiveSignal):
    with _db_core.get_session() as session:
        return session.get(LiveSignalModel, str(signal.id))


def _execution_rows(database, signal: LiveSignal):
    with _db_core.get_session() as session:
        return list(
            session.exec(
                select(LiveExecutionModel).where(
                    LiveExecutionModel.signal_id == str(signal.id)
                )
            ).all()
        )


def _serialized(database, signal: LiveSignal) -> dict[str, Any]:
    rows = list_live_signal_executions_for_deployments([DEPLOYMENT])
    return next(row for row in rows if row["signal_id"] == str(signal.id))


# ── schema + projection ───────────────────────────────────────────────────────


def test_live_signal_projects_quote_snapshot_and_timing(db) -> None:
    signal = _signal()
    db.save_live_signal(signal)

    row = _signal_row(db, signal)
    assert row.entry_quote_bid == pytest.approx(99.9)
    assert row.entry_quote_ask == pytest.approx(100.1)
    assert row.entry_quote_side == "ask"
    assert row.entry_quote_price == pytest.approx(100.1)
    assert row.entry_quote_time.replace(tzinfo=timezone.utc) == datetime(
        2026, 11, 10, 11, 59, 59, tzinfo=timezone.utc
    )
    assert row.entry_quote_source == "AlpacaLiveAdapter"
    assert row.entry_quote_time_source == "broker"
    # producer_at prefers the producer stamp; message_received_at is the local receipt.
    assert row.producer_at.replace(tzinfo=timezone.utc) == datetime(
        2026, 11, 10, 11, 59, 58, tzinfo=timezone.utc
    )
    assert row.message_received_at.replace(tzinfo=timezone.utc) == datetime(
        2026, 11, 10, 11, 59, 58, 500000, tzinfo=timezone.utc
    )
    # Nothing was submitted yet: the stamps stay NULL, not fabricated.
    assert row.order_submitted_at is None
    assert row.broker_ack_at is None


def test_live_signal_without_quote_metadata_keeps_columns_null(db) -> None:
    signal = _signal(metadata={})
    db.save_live_signal(signal)

    row = _signal_row(db, signal)
    assert row.entry_quote_bid is None
    assert row.entry_quote_ask is None
    assert row.entry_quote_price is None
    assert row.entry_quote_time is None
    assert row.producer_at is None
    assert row.message_received_at is None


def test_producer_at_falls_back_to_signal_timestamp(db) -> None:
    signal = _signal(metadata={"signal_timestamp": "2026-11-10T11:59:57+00:00"})
    db.save_live_signal(signal)

    row = _signal_row(db, signal)
    assert row.producer_at.replace(tzinfo=timezone.utc) == datetime(
        2026, 11, 10, 11, 59, 57, tzinfo=timezone.utc
    )


def test_malformed_quote_metadata_degrades_to_null_not_a_number(db) -> None:
    signal = _signal(
        metadata={
            "entry_quote_bid": "not-a-price",
            "entry_quote_ask": None,
            "entry_quote_price": float("nan"),
            "entry_quote_time": "garbage",
            "received_at": "also-garbage",
        }
    )
    db.save_live_signal(signal)

    row = _signal_row(db, signal)
    assert row.entry_quote_bid is None
    assert row.entry_quote_ask is None
    assert row.entry_quote_price is None
    assert row.entry_quote_time is None
    assert row.producer_at is None
    # The raw values still live in metadata_json for audit.
    assert row.metadata_json["entry_quote_bid"] == "not-a-price"


def test_set_broker_order_id_stamps_submit_and_ack(db) -> None:
    signal = _signal()
    db.save_live_signal(signal)
    submitted = NOW + timedelta(seconds=5)
    acked = NOW + timedelta(seconds=5, milliseconds=180)

    assert db.set_live_signal_broker_order_id(
        str(signal.id), "broker-1", submitted_at=submitted, acknowledged_at=acked
    )

    row = _signal_row(db, signal)
    assert row.broker_order_id == "broker-1"
    assert row.order_submitted_at.replace(tzinfo=timezone.utc) == submitted
    assert row.broker_ack_at.replace(tzinfo=timezone.utc) == acked
    assert row.metadata_json["order_submitted_at"] == submitted.isoformat()
    assert row.metadata_json["broker_ack_at"] == acked.isoformat()

    # A re-persist without times must not erase what is known.
    assert db.set_live_signal_broker_order_id(str(signal.id), "broker-1")
    row = _signal_row(db, signal)
    assert row.order_submitted_at.replace(tzinfo=timezone.utc) == submitted
    assert row.broker_ack_at.replace(tzinfo=timezone.utc) == acked


def test_execution_order_context_round_trips(db) -> None:
    signal = _signal()
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, order_type="limit", requested_qty=2.5))

    row = _execution_rows(db, signal)[0]
    assert row.order_type == "limit"
    assert row.requested_qty == pytest.approx(2.5)
    restored = row.to_live_execution()
    assert restored.order_type == "limit"
    assert restored.requested_qty == pytest.approx(2.5)


def test_execution_without_order_context_stays_null(db) -> None:
    signal = _signal()
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, order_type=None, requested_qty=None))

    row = _execution_rows(db, signal)[0]
    assert row.order_type is None
    assert row.requested_qty is None


# ── migration ─────────────────────────────────────────────────────────────────


def test_migration_adds_quote_snapshot_columns_to_legacy_signals(isolated_db_no_schema) -> None:
    _database, engine, _data_dir = isolated_db_no_schema
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE live_accounts (id TEXT PRIMARY KEY, broker TEXT, name TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE live_deployments (id TEXT PRIMARY KEY, strategy_name TEXT, "
                "account_id TEXT, symbols TEXT, timeframe TEXT, status TEXT, "
                "created_at TEXT, updated_at TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO live_accounts (id, broker, name) "
                "VALUES ('acct-legacy', 'fixture', 'a')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO live_deployments (id, strategy_name, account_id, symbols, "
                "timeframe, status, created_at, updated_at) VALUES "
                "('dep-legacy', 'legacy', 'acct-legacy', '[]', '1m', 'PAUSED', '', '')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE live_signals ("
                "id TEXT PRIMARY KEY, deployment_id TEXT, symbol TEXT, action TEXT, "
                "theoretical_price FLOAT, timestamp TEXT, source TEXT DEFAULT 'internal', "
                "broker_order_id TEXT DEFAULT '', metadata TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO live_signals (id, deployment_id, symbol, action, "
                "theoretical_price, timestamp, source, broker_order_id, metadata) VALUES "
                "('s-legacy', 'dep-legacy', 'AAPL', 'buy', 1.0, '2024-01-01T00:00:00', "
                "'internal', '', '{}')"
            )
        )

    _db_core.init_db()

    with engine.connect() as conn:
        columns = {
            str(row[1])
            for row in conn.execute(text("PRAGMA table_info('live_signals')")).fetchall()
        }
        rejections = conn.execute(
            text(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='live_signal_rejections'"
            )
        ).first()
        execution_columns = {
            str(row[1])
            for row in conn.execute(text("PRAGMA table_info('live_executions')")).fetchall()
        }
    for name in (
        "entry_quote_bid",
        "entry_quote_ask",
        "entry_quote_side",
        "entry_quote_price",
        "entry_quote_time",
        "entry_quote_source",
        "entry_quote_time_source",
        "producer_at",
        "message_received_at",
        "order_submitted_at",
        "broker_ack_at",
    ):
        assert name in columns, f"missing live_signals.{name} after migration"
    assert rejections is not None, "live_signal_rejections table was not created"
    assert "order_type" in execution_columns
    assert "requested_qty" in execution_columns


# ── rejected signals ──────────────────────────────────────────────────────────


def _rejection_rows(database) -> list[Any]:
    with _db_core.get_session() as session:
        return list(session.exec(select(LiveSignalRejectionModel)).all())


def test_gate_rejection_is_persisted_with_its_quote_snapshot(db) -> None:
    """The refusal carries the quote it was judged against into the table."""
    signal = _signal(metadata={"discord_message_id": "msg-1"})
    gate_record = {
        "entry_quote_bid": 99.9,
        "entry_quote_ask": 100.1,
        "entry_quote_side": "ask",
        "entry_quote_price": 100.1,
        "entry_quote_time": "2026-11-10T11:59:59+00:00",
        "entry_quote_source": "AlpacaLiveAdapter",
        "entry_quote_time_source": "broker",
        "entry_quote_age_seconds": 1.0,
        "entry_deviation_sl_fraction": 0.5,
        "entry_gate_rejection_rule": "deviation_toward_stop_loss",
    }

    written = db.save_live_signal_rejection(
        signal,
        stage="prepare",
        reason="entry deviation gate rejected (deviation_toward_stop_loss)",
        extra_metadata=gate_record,
    )

    assert written is True
    rows = _rejection_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.signal_id == str(signal.id)
    assert row.deployment_id == DEPLOYMENT
    assert row.stage == "prepare"
    assert row.gate_rejection_rule == "deviation_toward_stop_loss"
    assert row.discord_message_id == "msg-1"
    assert row.entry_quote_bid == pytest.approx(99.9)
    assert row.entry_quote_ask == pytest.approx(100.1)
    assert row.entry_quote_price == pytest.approx(100.1)
    assert row.entry_quote_time.replace(tzinfo=timezone.utc) == datetime(
        2026, 11, 10, 11, 59, 59, tzinfo=timezone.utc
    )
    # A refusal is not a live_signals row: no order may exist for it.
    assert _signal_row(db, signal) is None


def test_rejection_dedupe_skips_a_redelivery(db) -> None:
    signal = _signal(metadata={"discord_message_id": "msg-dup"})
    kwargs = dict(stage="prepare", reason="refused")

    assert db.save_live_signal_rejection(signal, **kwargs) is True
    assert db.save_live_signal_rejection(signal, **kwargs) is False
    assert len(_rejection_rows(db)) == 1


def test_rejection_without_stable_identity_records_every_refusal(db) -> None:
    """No Discord id, no idempotency key, no producer stamp: nothing can tell
    a redelivery apart, so each refusal is recorded honestly (NULL dedupe)."""
    signal = _signal(metadata={})
    kwargs = dict(stage="prepare", reason="refused")

    assert db.save_live_signal_rejection(signal, **kwargs) is True
    assert db.save_live_signal_rejection(signal, **kwargs) is True
    assert len(_rejection_rows(db)) == 2


def test_rejection_dedupe_separates_stages_and_rules(db) -> None:
    """The same signal refused for two different reasons is two data points."""
    signal = _signal(metadata={"discord_message_id": "msg-rules"})

    assert (
        db.save_live_signal_rejection(
            signal, stage="prepare", reason="r1",
            extra_metadata={"entry_gate_rejection_rule": "quote_stale"},
        )
        is True
    )
    assert (
        db.save_live_signal_rejection(
            signal, stage="prepare", reason="r2",
            extra_metadata={"entry_gate_rejection_rule": "quote_at_or_beyond_stop_loss"},
        )
        is True
    )
    assert len(_rejection_rows(db)) == 2


# ── daemon: best-effort rejection persistence ─────────────────────────────────


def _deployment_config() -> LiveDeploymentConfig:
    return LiveDeploymentConfig(
        id=DEPLOYMENT,
        strategy_name="quote-snapshot",
        account_id=ACCOUNT,
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
        signal_source="internal",
        signal_config={},
        settings={"max_notional_per_trade": 1.0},
    )


def test_persist_submission_rejection_records_the_gate_quote(db) -> None:
    """End-to-end: the gate's own rejection record lands on the rejection row."""

    class _StaleQuoteAdapter:
        async def get_quote(self, symbol: str):
            return LiveQuote(
                bid=99.9,
                ask=100.1,
                timestamp=datetime.now(timezone.utc) - timedelta(hours=1),
                source="test",
                timestamp_source="broker",
            )

    deployment = _deployment_config()
    signal = _signal(metadata={"discord_message_id": "msg-gate"})

    with pytest.raises(ValueError, match="entry deviation gate") as raised:
        asyncio.run(
            daemon._check_entry_deviation(
                _StaleQuoteAdapter(),
                deployment,
                signal,
                entry_price=100.0,
                stop_loss=96.0,
                take_profit=112.0,
            )
        )

    asyncio.run(
        daemon._persist_submission_rejection(
            deployment, signal, stage="prepare", exc=raised.value
        )
    )

    rows = _rejection_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.stage == "prepare"
    assert row.gate_rejection_rule == "quote_stale"
    assert row.entry_quote_bid == pytest.approx(99.9)
    assert row.entry_quote_ask == pytest.approx(100.1)
    assert row.entry_quote_price == pytest.approx(100.1)
    assert row.entry_quote_time is not None
    assert row.discord_message_id == "msg-gate"


def test_persist_submission_rejection_never_raises(db, monkeypatch) -> None:
    """Bookkeeping failure is logged and swallowed: the refusal stands."""
    monkeypatch.setattr(
        daemon,
        "save_live_signal_rejection",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db gone")),
    )
    deployment = _deployment_config()
    signal = _signal(metadata={})

    asyncio.run(
        daemon._persist_submission_rejection(
            deployment, signal, stage="prepare", exc=ValueError("refused")
        )
    )
    assert _rejection_rows(db) == []


def test_persist_submission_rejection_skips_an_already_persisted_signal(db) -> None:
    """A refusal after the adapter persisted the signal row must not double-write:
    the live_signals row IS the record, its NULL submit/ack stamps the flag."""
    deployment = _deployment_config()
    signal = _signal(metadata={})
    db.save_live_signal(signal)

    asyncio.run(
        daemon._persist_submission_rejection(
            deployment, signal, stage="submit", exc=ValueError("refused")
        )
    )

    assert _rejection_rows(db) == []
    row = _signal_row(db, signal)
    assert row.order_submitted_at is None
    assert row.broker_ack_at is None


# ── slippage decomposition ────────────────────────────────────────────────────


def test_buy_decomposition_splits_delay_execution_and_spread(db) -> None:
    """Buy @ theoretical 100, quote ask 100.1 (bid 99.9), fill 100.2:

    delay = (100.1 - 100) / 100 = 10 bps adverse; exec = (100.2 - 100.1) / 100
    = 10 bps; spread = (100.1 - 99.9) / 100 = 20 bps.
    """
    signal = _signal(action="buy")
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=100.2))

    row = _serialized(db, signal)
    assert row["signal_delay_bps"] == pytest.approx(10.0)
    assert row["execution_slippage_bps"] == pytest.approx(10.0)
    assert row["spread_bps"] == pytest.approx(20.0)
    assert row["quote_snapshot_missing"] is False
    assert row["quote_bid"] == pytest.approx(99.9)
    assert row["quote_ask"] == pytest.approx(100.1)
    assert row["quote_price"] == pytest.approx(100.1)
    assert row["order_type"] == "market"
    assert row["requested_qty"] == pytest.approx(1.0)
    assert row["producer_at"] is not None
    assert row["message_received_at"] is not None


def test_sell_decomposition_is_adverse_positive(db) -> None:
    """Sell @ theoretical 100, quote bid 99.9 (ask 100.1), fill 99.8:

    delay = -(99.9 - 100) / 100 = 10 bps; exec = -(99.8 - 99.9) / 100 = 10 bps.
    """
    metadata = dict(_QUOTE_METADATA)
    metadata.update(
        {
            "entry_quote_side": "bid",
            "entry_quote_price": 99.9,
        }
    )
    signal = _signal(action="sell", metadata=metadata)
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=99.8))

    row = _serialized(db, signal)
    assert row["signal_delay_bps"] == pytest.approx(10.0)
    assert row["execution_slippage_bps"] == pytest.approx(10.0)
    assert row["spread_bps"] == pytest.approx(20.0)


def test_delay_plus_execution_reconciles_with_legacy_slippage(db) -> None:
    """delay + exec is the adverse-positive total: ``slippage_bps`` for a buy
    (the legacy field is signed ``actual - theoretical``)."""
    signal = _signal(action="buy")
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=100.25))

    row = _serialized(db, signal)
    assert row["signal_delay_bps"] + row["execution_slippage_bps"] == pytest.approx(
        row["slippage_bps"]
    )


def test_fill_without_quote_snapshot_is_flagged_not_zeroed(db) -> None:
    """An exit fill (no gate, no snapshot) must be visibly incomplete."""
    signal = _signal(metadata={}, action="sell")
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=99.8))

    row = _serialized(db, signal)
    assert row["quote_snapshot_missing"] is True
    assert row["signal_delay_bps"] is None
    assert row["execution_slippage_bps"] is None
    assert row["spread_bps"] is None
    # Legacy fields still report what they always did.
    assert row["slippage_bps"] is not None


def test_crossed_quote_is_flagged_as_no_snapshot(db) -> None:
    metadata = dict(_QUOTE_METADATA)
    metadata.update({"entry_quote_bid": 100.2, "entry_quote_ask": 100.1})
    signal = _signal(metadata=metadata)
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal))

    row = _serialized(db, signal)
    assert row["quote_snapshot_missing"] is True
    assert row["signal_delay_bps"] is None
    assert row["spread_bps"] is None


def test_partial_quote_snapshot_is_flagged_as_missing(db) -> None:
    """A snapshot missing any one of bid/ask/price is no snapshot at all."""
    metadata = {
        key: value for key, value in _QUOTE_METADATA.items() if key != "entry_quote_price"
    }
    signal = _signal(metadata=metadata)
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal))

    row = _serialized(db, signal)
    assert row["quote_snapshot_missing"] is True
    assert row["signal_delay_bps"] is None
    assert row["execution_slippage_bps"] is None
    assert row["spread_bps"] is None


def test_unusable_fill_price_hides_only_execution_slippage(db) -> None:
    signal = _signal()
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=0.0))
    # Mark the stored price unusable the way the adapters do.
    with _db_core.get_session() as session:
        model = session.exec(
            db.select(db.LiveExecutionModel).where(
                db.LiveExecutionModel.signal_id == str(signal.id)
            )
        ).one()
        model.actual_price_observed = "sent_bad"
        session.add(model)
        session.commit()

    row = _serialized(db, signal)
    assert row["quote_snapshot_missing"] is False
    assert row["signal_delay_bps"] is not None
    assert row["spread_bps"] is not None
    assert row["execution_slippage_bps"] is None


# ── broker paths ──────────────────────────────────────────────────────────────


def _ctrader_adapter_with_proto_types(
    adapter: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Populate ``adapter._Proto*`` with the real OpenAPI message types.

    ``CTraderLiveAdapter._load_openapi_types`` also installs the asyncio
    Twisted reactor process-wide - correct on the production connect path,
    and the reason the reconcile scenarios run in a subprocess. These tests
    never connect, so the install is skipped and the imports run under the
    same reactor-suppressing context ``tests.fakes.ctrader`` uses.
    """
    from live_runner import ctrader_adapter as ctrader_module
    from live_runner.account_discovery import _without_installed_reactor

    monkeypatch.setattr(
        ctrader_module, "_ensure_asyncio_twisted_reactor", lambda _loop: None
    )
    loop = asyncio.new_event_loop()
    try:
        adapter._loop = loop
        with _without_installed_reactor():
            adapter._load_openapi_types()
    finally:
        adapter._loop = None
        loop.close()


def _ctrader_broker() -> Any:
    from tests.fakes.ctrader import FakeCTraderBroker, FakeCTraderSymbol

    return FakeCTraderBroker(
        account_id=46736452,
        symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
        mark_prices={"EURUSD": 1.2345},
    )


def _ctrader_entry_order(broker: Any, signal_id: str) -> int:
    """Place and fill a market buy through the fake broker; return its order id."""
    from live_runner.account_discovery import _without_installed_reactor

    with _without_installed_reactor():
        from ctrader_open_api.messages import OpenApiMessages_pb2 as messages
        from ctrader_open_api.messages import OpenApiModelMessages_pb2 as model

    request = messages.ProtoOANewOrderReq()
    request.ctidTraderAccountId = broker.account_id
    request.symbolId = 1
    request.orderType = model.ProtoOAOrderType.MARKET
    request.tradeSide = model.ProtoOATradeSide.BUY
    request.volume = 500_000
    request.timeInForce = model.ProtoOATimeInForce.IMMEDIATE_OR_CANCEL
    request.clientOrderId = signal_id
    broker.handle(request)
    broker.advance(1.0)
    return next(iter(broker.orders))


def test_alpaca_submit_stamps_order_timing(db) -> None:
    """The stamps bracket the broker call and persist with the order id."""
    from live_runner import alpaca_adapter as alpaca_module
    from live_runner.alpaca_adapter import AlpacaLiveAdapter
    from tests.fakes.alpaca import FakeAlpacaTradingClient

    client = FakeAlpacaTradingClient(mark_prices={"AAPL": 100.0})

    adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    adapter._trading_client = client

    signal = _signal(metadata={**_QUOTE_METADATA, "stop_loss": 95.0, "take_profit": 110.0})
    result = asyncio.run(adapter.submit_order(signal, qty=1.0))

    order_id = client.submissions[0].id
    assert result == order_id
    row = _signal_row(db, signal)
    assert row.broker_order_id == order_id
    assert row.order_submitted_at is not None
    assert row.broker_ack_at is not None
    assert row.order_submitted_at <= row.broker_ack_at
    assert row.entry_quote_bid == pytest.approx(99.9)
    # Sanity: the module under test is the real one (no persistence monkeypatch).
    assert alpaca_module.set_live_signal_broker_order_id is db.set_live_signal_broker_order_id


def test_alpaca_stream_fill_records_order_context(monkeypatch, db) -> None:
    """A stream fill stores the order's own type and requested quantity."""
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import LimitOrderRequest

    from live_runner import alpaca_adapter as module
    from live_runner.alpaca_adapter import AlpacaLiveAdapter
    from tests.fakes.alpaca import FakeAlpacaTradingClient

    saved: list[LiveExecution] = []
    monkeypatch.setattr(
        module,
        "save_live_execution_up_to_cumulative",
        lambda execution, _cumulative, **_kwargs: saved.append(execution) or execution.filled_qty,
    )
    monkeypatch.setattr(
        module, "save_live_execution", lambda execution: saved.append(execution) or True
    )

    # #429: the fill books only against a signal on THIS account's
    # deployment, so the adapter must claim the fixture's account.
    adapter = AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id=ACCOUNT
    )
    adapter._connected = True
    # #350: a UUID client_order_id naming no persisted signal is flagged
    # unattributed rather than booked, so the fill's signal must exist.
    signal = _signal(metadata={})
    db.save_live_signal(signal)
    signal_id = str(signal.id)

    client = FakeAlpacaTradingClient(mark_prices={"AAPL": 100.5})
    request = LimitOrderRequest(
        symbol="AAPL",
        qty=1.0,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTC,
        limit_price=101.0,
        client_order_id=signal_id,
    )
    order = client.submit_order(request)
    client.advance(2.0)
    update = next(u for u in client.trade_updates if u.event == "fill")
    assert order.id == update.order.id

    asyncio.run(adapter._on_trade_update(update))

    assert len(saved) == 1
    assert saved[0].order_type == "limit"
    assert saved[0].requested_qty == pytest.approx(1.0)


def test_alpaca_reconciled_fill_records_order_context(db) -> None:
    """The reconciliation path reads the same fields off the order payload."""
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import MarketOrderRequest

    from live_runner.alpaca_adapter import AlpacaLiveAdapter
    from tests.fakes.alpaca import FakeAlpacaTradingClient

    signal = _signal(metadata={})
    db.save_live_signal(signal)

    client = FakeAlpacaTradingClient(mark_prices={"AAPL": 100.2})
    request = MarketOrderRequest(
        symbol="AAPL",
        qty=1.0,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTC,
        client_order_id=str(signal.id),
    )
    order = client.submit_order(request)
    client.advance(2.0)
    assert order.status == "filled"
    order_id = order.id
    db.set_live_signal_broker_order_id(str(signal.id), order_id)

    adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True, account_id=ACCOUNT)
    adapter._connected = True
    adapter._trading_client = client

    assert asyncio.run(adapter.reconcile_executions()) >= 0
    rows = _execution_rows(db, signal)
    assert len(rows) == 1
    assert rows[0].order_type == "market"
    assert rows[0].requested_qty == pytest.approx(1.0)


def test_ctrader_stream_fill_records_order_context(isolated_db, monkeypatch) -> None:
    _database = isolated_db[0]
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(LiveAccountModel(id="acc-1", broker="ctrader", name="acc-1"))
        session.flush()
        session.add(
            LiveDeploymentModel(
                id="acc-1",
                strategy_name="quote-snapshot",
                account_id="acc-1",
                symbols_json=["EURUSD"],
                timeframe="1m",
            )
        )
        session.commit()
    signal_id = "99999999-9999-4999-8999-999999999999"
    broker = _ctrader_broker()
    broker_order_id = _ctrader_entry_order(broker, signal_id)
    with _db_core.get_session() as session:
        session.add(
            LiveSignalModel(
                id=signal_id,
                deployment_id="acc-1",
                symbol="EURUSD",
                action="BUY",
                theoretical_price=1.2345,
                source="internal",
                broker_order_id=str(broker_order_id),
                timestamp=NOW,
            )
        )
        session.commit()

    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter.account_config_id = "acc-1"
    _ctrader_adapter_with_proto_types(adapter, monkeypatch)
    adapter._symbol_name_to_id = {"EURUSD": 1}

    event = next(
        ev
        for ev in broker.events
        if int(ev.executionType) == adapter._ProtoOAExecutionType.ORDER_FILLED
    )

    asyncio.run(adapter._persist_execution_event(event))

    with _db_core.get_session() as session:
        row = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == signal_id
            )
        ).one()
    assert row.order_type == "MARKET"
    # EURUSD fallback scale: volume_per_qty = 100000/100 = 1000.
    assert row.requested_qty == pytest.approx(500.0)


def test_ctrader_reconciled_fill_records_order_context(isolated_db, monkeypatch) -> None:
    _database = isolated_db[0]
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(LiveAccountModel(id="acc-1", broker="ctrader", name="acc-1"))
        session.flush()
        session.add(
            LiveDeploymentModel(
                id="acc-1",
                strategy_name="quote-snapshot",
                account_id="acc-1",
                symbols_json=["EURUSD"],
                timeframe="1m",
            )
        )
        session.commit()
    signal_id = "88888888-8888-4888-8888-888888888888"
    broker = _ctrader_broker()
    broker_order_id = _ctrader_entry_order(broker, signal_id)
    with _db_core.get_session() as session:
        session.add(
            LiveSignalModel(
                id=signal_id,
                deployment_id="acc-1",
                symbol="EURUSD",
                action="BUY",
                theoretical_price=1.2345,
                source="internal",
                broker_order_id=str(broker_order_id),
                timestamp=NOW,
            )
        )
        session.commit()

    from live_runner.account_discovery import _without_installed_reactor
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter.account_config_id = "acc-1"
    _ctrader_adapter_with_proto_types(adapter, monkeypatch)
    adapter._symbol_name_to_id = {"EURUSD": 1}

    with _without_installed_reactor():
        from ctrader_open_api.messages import OpenApiMessages_pb2 as messages

        details_req = messages.ProtoOAOrderDetailsReq()
        details_req.ctidTraderAccountId = broker.account_id
        details_req.orderId = broker_order_id
        details_res = broker.handle(details_req)

    from uuid import UUID

    recovered = asyncio.run(
        adapter._persist_recovered_deals(
            signal_id=signal_id,
            signal_uuid=UUID(signal_id),
            broker_order_id=str(broker_order_id),
            details_res=details_res,
        )
    )

    assert recovered == 1
    with _db_core.get_session() as session:
        row = session.exec(
            select(LiveExecutionModel).where(
                LiveExecutionModel.signal_id == signal_id
            )
        ).one()
    assert row.order_type == "MARKET"
    assert row.requested_qty == pytest.approx(500.0)


def test_ctrader_submit_stamps_order_timing(db, monkeypatch) -> None:
    """The stamps bracket the broker call and persist with the order id."""
    from live_runner import ctrader_adapter as ctrader_module
    from live_runner.ctrader_adapter import CTraderLiveAdapter
    from tests.fakes.ctrader import fake_ctrader_transport

    monkeypatch.setattr(
        ctrader_module, "_ensure_asyncio_twisted_reactor", lambda _loop: None
    )
    broker = _ctrader_broker()
    with fake_ctrader_transport(broker) as (_b, client):
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="46736452"
        )

        async def _run() -> tuple[str, LiveSignal]:
            adapter._loop = asyncio.get_running_loop()
            from live_runner.account_discovery import _without_installed_reactor

            with _without_installed_reactor():
                adapter._load_openapi_types()
            adapter._client = client
            adapter._connected = True
            adapter._authenticated = True
            await adapter._load_symbols_into_cache()

            signal = LiveSignal(
                deployment_id=DEPLOYMENT,
                symbol="EURUSD",
                action="buy",
                theoretical_price=1.2345,
                timestamp=NOW,
                metadata={"stop_loss": 1.23, "take_profit": 1.24},
            )
            return await adapter.submit_order(signal, qty=1.0), signal

        result, signal = asyncio.run(_run())

    order_id = str(next(iter(broker.orders)))
    assert result == order_id
    row = _signal_row(db, signal)
    assert row.broker_order_id == order_id
    assert row.order_submitted_at is not None
    assert row.broker_ack_at is not None
    assert row.order_submitted_at <= row.broker_ack_at


def test_ctrader_submit_puts_the_order_label_on_the_wire(db, monkeypatch) -> None:
    """#422: ``submit_order`` must hand ``_build_order_label``'s result to the
    request - dropping ``label=`` at the call site would silently remove the
    feature while every builder-level test still passed."""
    from live_runner import ctrader_adapter as ctrader_module
    from live_runner.ctrader_adapter import CTraderLiveAdapter
    from tests.fakes.ctrader import fake_ctrader_transport

    monkeypatch.setattr(
        ctrader_module, "_ensure_asyncio_twisted_reactor", lambda _loop: None
    )
    broker = _ctrader_broker()
    with fake_ctrader_transport(broker) as (_b, client):
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="46736452"
        )

        async def _run() -> str:
            adapter._loop = asyncio.get_running_loop()
            from live_runner.account_discovery import _without_installed_reactor

            with _without_installed_reactor():
                adapter._load_openapi_types()
            adapter._client = client
            adapter._connected = True
            adapter._authenticated = True
            await adapter._load_symbols_into_cache()

            signal = LiveSignal(
                deployment_id=DEPLOYMENT,
                symbol="EURUSD",
                action="buy",
                theoretical_price=1.2345,
                timestamp=NOW,
                metadata={"stop_loss": 1.23, "take_profit": 1.24},
            )
            return await adapter.submit_order(signal, qty=1.0)

        result = asyncio.run(_run())

    assert result == str(next(iter(broker.orders)))
    # DEPLOYMENT's seeded strategy is "quote-snapshot" on account
    # 'acct-quote-snapshot'; the adapter's account has no sibling deployments,
    # so the prefix stays at the 8-char minimum.
    request = next(
        req for req in broker.requests if type(req).__name__ == "ProtoOANewOrderReq"
    )
    assert request.label == "12345678-quote-snapshot"


def test_ctrader_requested_qty_reads_trade_data_volume_real_proto(tmp_path) -> None:
    """``ProtoOAOrder`` has no root ``volume``: the requested volume lives in
    ``tradeData.volume``. A fake shaped like the old (wrong) field hid the
    NULL-in-production bug, so this test uses the real protobuf message."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAOrder

    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452",
        accounts_env_path=tmp_path / ".accounts.env",
    )

    order = ProtoOAOrder()
    order.orderId = 45678
    order.orderType = 1
    order.tradeData.volume = 500_000
    assert adapter._requested_order_qty(order, "EURUSD") == pytest.approx(500.0)

    empty = ProtoOAOrder()
    empty.orderId = 45679
    empty.orderType = 1
    assert adapter._requested_order_qty(empty, "EURUSD") is None
    assert adapter._requested_order_qty(None, "EURUSD") is None


def test_extreme_producer_timestamps_degrade_to_null_never_raise(db) -> None:
    """#337 blocker: producer-controlled stamps run through
    ``_lift_optional_datetime`` inside ``save_live_signal``, which the
    adapters call from ``order_not_submitted`` - a raise there refuses the
    order, exits included. Entries and exits must persist with NULL stamps."""
    bad_values = [
        "0001-01-01T00:00:00+05:00",  # parses, then OverflowError in astimezone
        12345,                        # non-string, non-datetime
        {"not": "a date"},
        "not-a-date-at-all",
    ]
    for action in ("buy", "sell"):
        for bad in bad_values:
            signal = _signal(
                action=action,
                metadata={
                    "signal_timestamp": bad,
                    "received_at": bad,
                    "received_at_local": bad,
                    "entry_quote_time": bad,
                },
            )
            db.save_live_signal(signal)  # must not raise
            row = _signal_row(db, signal)
            assert row.producer_at is None
            assert row.message_received_at is None
            assert row.entry_quote_time is None


def test_conversion_overwrites_payload_received_at_local() -> None:
    """``received_at_local`` is a local receipt stamp: a payload value must
    never reach persistence (``setdefault`` used to let it win)."""
    from live_runner.daemon import trade_signal_to_live_signal
    from risk.models import TradeSignal
    from tests.test_live_execution_safety import _deployment

    deployment = _deployment()
    for action in ("buy", "sell"):
        signal = TradeSignal(
            action=action,
            symbol="AAPL",
            entry_price=100.0,
            stop_loss=98.0 if action == "buy" else None,
            take_profit=104.0 if action == "buy" else None,
            timeframe="1h",
            metadata={
                "received_at_local": "1999-01-01T00:00:00+00:00",
                "signal_timestamp": "0001-01-01T00:00:00+05:00",
            },
        )
        converted = trade_signal_to_live_signal(signal, deployment)
        stamped = datetime.fromisoformat(converted.metadata["received_at_local"])
        assert stamped.year >= 2026
        # The hostile producer stamp is preserved as raw metadata for audit but
        # must not break the projection: it lifts to NULL, never raises.
        fields = db_live_signal_quote_snapshot_fields_for_test(converted)
        assert fields["producer_at"] is None
        assert fields["message_received_at"] is not None


def db_live_signal_quote_snapshot_fields_for_test(signal):
    from shared.db.live_models import _live_signal_quote_snapshot_fields

    return _live_signal_quote_snapshot_fields(signal.metadata)


def test_projection_exception_stores_nulls_and_warns(db, monkeypatch) -> None:
    """#337 should-fix: the safety net must degrade to all-NULL columns, keep
    ``save_live_signal`` succeeding, and log the exception - not just a bare
    ``projection_failed`` marker."""
    import logging


    def _boom(*_args, **_kwargs):
        raise RuntimeError("projection exploded")

    import shared.db.live_models as _live_models

    monkeypatch.setattr(_live_models, "_lift_optional_float", _boom)

    records: list[logging.LogRecord] = []

    class _Probe(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("trading.database")
    probe = _Probe()
    logger.addHandler(probe)
    try:
        signal = _signal()
        db.save_live_signal(signal)  # must not raise
    finally:
        logger.removeHandler(probe)

    row = _signal_row(db, signal)
    assert row.entry_quote_bid is None
    assert row.entry_quote_ask is None
    assert row.entry_quote_price is None
    assert row.entry_quote_time is None
    assert row.producer_at is None
    assert row.message_received_at is None

    warnings = [r for r in records if "projection failed" in r.getMessage()]
    assert warnings, "projection failure was not logged"
    assert any(r.exc_info and r.exc_info[0] is not None for r in warnings), (
        "projection failure warning dropped the exception"
    )


def test_exit_fill_without_snapshot_is_not_flagged_missing(db) -> None:
    """#337 nit: exits never pass the entry quote gate, so a missing snapshot
    is expected - ``quote_snapshot_missing`` must be NULL, not True."""
    signal = _signal(
        metadata={"exit_only": True, "signal_intent": "exit"}, action="sell"
    )
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=99.8))

    row = _serialized(db, signal)
    assert row["quote_snapshot_missing"] is None
    assert row["signal_delay_bps"] is None
    assert row["execution_slippage_bps"] is None
    assert row["spread_bps"] is None


def test_exit_only_risk_sizing_mode_is_not_flagged_missing(db) -> None:
    """#337 cubic: ``risk_sizing_mode == "exit_only"`` alone also marks a
    reduce-only fill (``_is_exit_only_signal_metadata``), so a missing quote
    snapshot on it is expected, not a gap."""
    signal = _signal(
        metadata={"risk_sizing_mode": "exit_only"}, action="sell"
    )
    db.save_live_signal(signal)
    db.save_live_execution(_execution(signal, price=99.8))

    row = _serialized(db, signal)
    assert row["quote_snapshot_missing"] is None


def test_refusal_log_precedes_rejection_persist(monkeypatch) -> None:
    """#337 should-fix: the operator-visible log must come before the
    rejection write, which is also bounded - a contended database can never
    hold the refusal path (or the per-symbol exit lock) hostage."""
    import logging

    import live_runner.daemon as daemon_mod
    from live_runner.exit_signals import ExitBelowStepError
    from tests.test_live_execution_safety import _deployment

    deployment = _deployment()
    live_signal = _signal(action="sell")
    events: list[str] = []

    class _OrderProbe(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            events.append("log")

    daemon_logger = logging.getLogger("trading.live-runner")
    probe = _OrderProbe()
    daemon_logger.addHandler(probe)

    async def _below_step(*_args, **_kwargs):
        raise ExitBelowStepError(
            "below step", requested_qty=0.001, qty_step=0.01
        )

    def _metadata(*_args, **_kwargs):
        events.append("persist")
        return None

    def _save_rejection(*_args, **_kwargs):
        events.append("persist-write")
        return True

    monkeypatch.setattr(daemon_mod, "prepare_order_with_risk", _below_step)
    monkeypatch.setattr(daemon_mod, "get_live_signal_metadata", _metadata)
    monkeypatch.setattr(daemon_mod, "save_live_signal_rejection", _save_rejection)

    try:
        asyncio.run(
            daemon_mod._prepare_claim_and_submit_signal(
                "acct-quote-snapshot",
                None,
                deployment,
                SimpleNamespace(),
                live_signal,
                is_exit=True,
            )
        )
    finally:
        daemon_logger.removeHandler(probe)

    assert events.index("log") < events.index("persist")
    assert events.index("persist") < events.index("persist-write")


def test_rejection_persist_uses_one_shared_deadline(monkeypatch) -> None:
    """#337 should-fix: the metadata check and the rejection write share one
    deadline, so two slow lookups cannot hold the refusal path for 10s."""
    import live_runner.daemon as daemon_mod
    from tests.test_live_execution_safety import _deployment

    deployment = _deployment()
    live_signal = _signal(action="sell")
    timeouts: list[float] = []
    real_wait_for = asyncio.wait_for

    async def _spy(awaitable, timeout):
        timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout=timeout)

    def _slow_metadata_lookup(*_a, **_k):
        # Burn real time inside the worker thread so the shared deadline is
        # measurably smaller for the second lookup.
        import time

        time.sleep(0.4)
        return None

    monkeypatch.setattr(asyncio, "wait_for", _spy)
    monkeypatch.setattr(
        daemon_mod, "get_live_signal_metadata", _slow_metadata_lookup
    )
    monkeypatch.setattr(
        daemon_mod, "save_live_signal_rejection", lambda *_a, **_k: True
    )

    asyncio.run(
        daemon_mod._persist_submission_rejection(
            deployment, live_signal, stage="test", exc=ValueError("nope")
        )
    )

    assert len(timeouts) == 2
    assert 0 < timeouts[0] <= 5.0
    # The first lookup consumed ~0.4s of the one shared deadline, so the
    # rejection write must get strictly less - two independent timeout=5.0
    # calls would both record ~5.0 and fail this.
    assert timeouts[1] < timeouts[0] - 0.2
