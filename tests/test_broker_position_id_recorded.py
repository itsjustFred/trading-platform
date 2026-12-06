"""The broker's per-position id must be recorded at the entry fill (#422).

Step 3 of #422 persists ``deal.positionId`` on ``live_executions`` beside
``broker_fill_id``: on a cTrader HEDGED account every entry opens its own
position, and the exit resolver's cheapest exact proof of "which position did
this entry open" is the id the broker stated on the fill itself - no
order-list read required. Rows written before the column existed carry NULL
and fall back to the order-list opener check, exactly as before.

Like ``broker_fill_id`` this is recorded evidence, not a constraint: it is
nullable, unindexed, and changes no dedupe behaviour.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from live_runner.ledger.store import save_live_execution
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveAccountModel,
    LiveDeploymentModel,
    LiveExecutionModel,
    LiveSignalModel,
)
from shared.models import LiveExecution


def _seed_deployment(deployment_id: str) -> None:
    """An account and a deployment, so a signal has a parent row to point at."""
    with _db_core.get_session() as session:
        session.add(LiveAccountModel(id="acc-1", broker="ctrader", name="acc-1"))
        session.add(
            LiveDeploymentModel(
                id=deployment_id,
                strategy_name="position-id-probe",
                account_id="acc-1",
                symbols_json=["AAPL"],
                timeframe="1m",
            )
        )
        session.commit()


def _seed_signal(dep: Any, *, broker_order_id: str = "450566f0") -> str:
    """A signal row that satisfies `live_executions`' foreign key."""
    signal_id = str(uuid.uuid4())
    with _db_core.get_session() as session:
        session.add(
            LiveSignalModel(
                id=signal_id,
                deployment_id=dep,
                symbol="AAPL",
                action="BUY",
                theoretical_price=261.7,
                source="internal",
                broker_order_id=broker_order_id,
                timestamp=datetime.now(timezone.utc),
            )
        )
        session.commit()
    return signal_id


def _fill(
    signal_id: str,
    *,
    position_id: int | None,
    dedupe_key: str | None,
) -> LiveExecution:
    return LiveExecution(
        signal_id=uuid.UUID(signal_id),
        actual_price=261.7,
        filled_qty=0.07822,
        commission=0.0,
        timestamp=datetime.now(timezone.utc),
        broker_order_id="450566f0",
        dedupe_key=dedupe_key,
        broker_position_id=position_id,
    )


@pytest.fixture
def signal_id(isolated_db: Any) -> str:
    _seed_deployment("acc-1")
    return _seed_signal("acc-1")


def _columns(table: str) -> dict[str, tuple[Any, ...]]:
    """`{name: (type, notnull, default)}` for one table, read-only."""
    conn = sqlite3.connect(f"file:{Path(_db_core.DB_PATH)}?mode=ro", uri=True)
    try:
        return {r[1]: (r[2], r[3], r[4]) for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _rows() -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(f"file:{Path(_db_core.DB_PATH)}?mode=ro", uri=True)
    try:
        return list(
            conn.execute(
                "SELECT dedupe_key, broker_position_id FROM live_executions ORDER BY rowid"
            )
        )
    finally:
        conn.close()


def test_the_column_exists_and_is_nullable(isolated_db: Any) -> None:
    """The precondition, asserted on the schema rather than on a save."""
    info = _columns("live_executions")
    assert "broker_position_id" in info, (
        "live_executions has no broker_position_id column, so the position an "
        "entry fill opened cannot be recorded and exit targeting must re-derive "
        "it with an order-list read on every exit (#422)"
    )
    _type, notnull, default = info["broker_position_id"]
    assert notnull == 0, "the column must be nullable - most fills have no position id"
    assert default is None, (
        "the column must have no database default; a default would fabricate a "
        "position id for rows the broker never attributed"
    )


def test_a_broker_position_id_survives_the_round_trip(signal_id: str) -> None:
    """Written on the way in, readable on the way out - both mapping halves."""
    from sqlmodel import select

    assert save_live_execution(
        _fill(signal_id, position_id=42, dedupe_key="ctrader:deal:26533115")
    )
    assert _rows() == [("ctrader:deal:26533115", 42)], _rows()

    with _db_core.get_session() as session:
        record = session.exec(select(LiveExecutionModel)).one()
    assert record.to_live_execution().broker_position_id == 42, (
        "the column is populated but the model drops the value on read"
    )


def test_an_absent_position_id_is_stored_as_null_not_zero(signal_id: str) -> None:
    """`None` and `0` must not be conflated: `0` is the protobuf default."""
    assert save_live_execution(
        _fill(signal_id, position_id=None, dedupe_key="ctrader:x:1")
    )
    assert _rows()[-1][1] is None, _rows()


def test_the_migration_adds_the_column_and_is_idempotent(isolated_db: Any) -> None:
    """The wiring, and the no-op-on-repeat property `init_db` depends on."""
    db_path = Path(_db_core.DB_PATH)
    conn = sqlite3.connect(db_path)
    try:
        columns_before = {r[1] for r in conn.execute("PRAGMA table_info(live_executions)")}
        if "broker_position_id" in columns_before:
            conn.execute("ALTER TABLE live_executions DROP COLUMN broker_position_id")
            conn.commit()
        missing = "broker_position_id" not in {
            r[1] for r in conn.execute("PRAGMA table_info(live_executions)")
        }
    finally:
        conn.close()
    assert missing, "could not stage a table without the column, so this proves nothing"

    with _db_core.get_engine().connect() as writable:
        _db_core._add_live_executions_broker_position_id(writable)
        writable.commit()
    assert "broker_position_id" in _columns("live_executions"), (
        "the migration did not add the column"
    )
    assert _columns("live_executions")["broker_position_id"][1] == 0, (
        "the added column must be nullable"
    )

    # Re-running must not raise: `init_db` runs on every process start.
    with _db_core.get_engine().connect() as writable:
        _db_core._add_live_executions_broker_position_id(writable)
        writable.commit()


def test_the_reconciled_execution_records_the_deal_position_id() -> None:
    """``_build_reconciled_execution`` (the reconcile path) carries the id too."""
    pytest.importorskip(
        "ctrader_open_api.messages.OpenApiModelMessages_pb2",
        reason="ctrader-open-api package is not installed in this environment",
    )
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    adapter._ProtoOADealStatus = SimpleNamespace(FILLED=2, PARTIALLY_FILLED=3)
    adapter._resolve_filled_volume = lambda **_: 1000.0
    adapter._symbol_name_for_id = lambda _symbol_id: "XAUUSD"
    adapter._scale_for = lambda _symbol: SimpleNamespace(volume_per_qty=1000.0)
    deal = SimpleNamespace(
        dealStatus=2,
        dealId=26533115,
        positionId=42,
        executionPrice=261.7,
        commission=0.0,
        executionTimestamp=1_700_000_000_000,
        utcLastUpdateTimestamp=0,
        symbolId=41,
    )

    execution = adapter._build_reconciled_execution(
        deal, signal_uuid=uuid.uuid4(), broker_order_id="450566f0"
    )

    assert execution is not None
    assert execution.broker_position_id == 42, (
        "the reconcile path did not record deal.positionId, so a fill recovered "
        "after a missed stream event cannot pin its exit without an order-list read"
    )


def test_the_stream_fill_path_persists_the_deal_position_id(isolated_db: Any) -> None:
    """``_persist_execution_event`` stores ``deal.positionId`` end to end."""
    from types import SimpleNamespace as NS

    from live_runner.ctrader_adapter import CTraderLiveAdapter

    _seed_deployment("dep-stream")
    signal_id = _seed_signal("dep-stream", broker_order_id="45678")

    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="12345",
        account_config_id="acc-1",
        demo=True,
    )
    adapter._symbol_name_to_id = {"AAPL": 7}
    adapter._order_id_to_symbol[45678] = "AAPL"
    from live_runner.ctrader_adapter import SymbolScale

    adapter._symbol_props["AAPL"] = SymbolScale(
        volume_per_qty=1.0, price_digits=2, min_volume=1, lot_size=100.0, source="test"
    )
    adapter._ProtoOAExecutionType = NS(ORDER_FILLED=1, ORDER_PARTIAL_FILL=2)
    adapter._ProtoOADealStatus = NS(FILLED=2, PARTIALLY_FILLED=3)
    adapter._ProtoOATradeSide = NS(BUY=1, SELL=2)
    adapter._order_id_to_signal_id[45678] = signal_id

    event = NS(
        executionType=1,
        order=None,
        deal=NS(
            dealId=1001,
            orderId=45678,
            positionId=42,
            symbolId=7,
            filledVolume=10.0,
            volume=10.0,
            executionPrice=261.7,
            executionTimestamp=1_700_000_000_000,
            utcLastUpdateTimestamp=0,
            commission=0,
        ),
        HasField=lambda field: field == "deal",
    )

    asyncio.run(adapter._persist_execution_event(event))

    conn = sqlite3.connect(f"file:{Path(_db_core.DB_PATH)}?mode=ro", uri=True)
    try:
        rows = list(
            conn.execute(
                "SELECT broker_position_id FROM live_executions WHERE signal_id = ?",
                (signal_id,),
            )
        )
    finally:
        conn.close()
    assert 42 in [r[0] for r in rows], (
        f"the stream fill did not persist deal.positionId=42; rows={rows}"
    )


def test_deal_position_id_zero_maps_to_none() -> None:
    """``positionId=0`` is the protobuf default for "the broker stated no
    position" - it must store NULL, exactly like ``_deal_id_or_none`` keeps a
    ``dealId`` of 0 out of ``broker_fill_id``. The DB reader also filters
    ``> 0``, so only a direct unit test pins this mapping."""
    from live_runner.ctrader_adapter import _deal_position_id_or_none

    assert _deal_position_id_or_none(SimpleNamespace(positionId=0)) is None
    assert _deal_position_id_or_none(SimpleNamespace(positionId=42)) == 42
    assert _deal_position_id_or_none(SimpleNamespace()) is None
    assert _deal_position_id_or_none(None) is None
