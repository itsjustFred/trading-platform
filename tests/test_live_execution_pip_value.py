"""#784: ``live_executions.pip_value`` - the account-currency value of one ledger
qty unit per 1.0 price move, persisted best-effort at booking time.

The viewer's realized-PnL walk multiplies ``(price - avg) * qty`` by this value;
without it cTrader money figures are wrong by the contract size and the
quote->account conversion. The lookup must never delay, block or fail a fill:
a missing or failed lookup stores NULL and the viewer reports the money as
unknown rather than wrong.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from live_runner.ledger import store as ledger_store
from live_runner.ledger import writer as ledger_writer
from shared.db import core as _db_core
from shared.models import LiveExecution
from tests.builders import make_live_signal
from tests.conftest import seed_live_deployments

T0 = datetime(2026, 7, 15, 10, 0, 0, tzinfo=timezone.utc)
DEP_1 = "11111111-1111-4111-8111-aaaaaaaaaaaa"
ENTRY_ORDER = 45678


@pytest.fixture
def database(isolated_db):
    db = isolated_db[0]
    seed_live_deployments(db, [DEP_1], account_id="acc-1")
    return db


def _seed_signal(database, *, broker_order_id: str = "") -> str:
    signal = make_live_signal(
        deployment_id=DEP_1,
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.2345,
        timestamp=T0,
        metadata={},
        broker_order_id=broker_order_id or None,
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    return signal_id


def _execution(signal_id: str, **overrides: Any) -> LiveExecution:
    kwargs: dict[str, Any] = {
        "signal_id": UUID(signal_id),
        "actual_price": 1.2345,
        "filled_qty": 5.0,
        "commission": 0.0,
        "timestamp": T0,
        "broker_order_id": "order-1",
        "dedupe_key": None,
    }
    kwargs.update(overrides)
    return LiveExecution(**kwargs)


def _stored_pip_values() -> list[float | None]:
    import sqlite3

    conn = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT pip_value FROM live_executions ORDER BY rowid"
            )
        ]
    finally:
        conn.close()


# ── model / store ─────────────────────────────────────────────────────────────


def test_live_execution_pip_value_is_optional_and_validated() -> None:
    ex = LiveExecution(
        signal_id=UUID("11111111-1111-4111-8111-111111111111"),
        actual_price=1.0,
        filled_qty=1.0,
        commission=0.0,
        timestamp=T0,
        broker_order_id="o",
        pip_value=1234.5,
    )
    assert ex.pip_value == 1234.5
    ex_none = LiveExecution(
        signal_id=UUID("11111111-1111-4111-8111-111111111111"),
        actual_price=1.0,
        filled_qty=1.0,
        commission=0.0,
        timestamp=T0,
        broker_order_id="o",
    )
    assert ex_none.pip_value is None
    for bad in (0.0, -1.0, float("nan"), float("inf"), True, "1.5"):
        with pytest.raises(ValidationError):
            LiveExecution(
                signal_id=UUID("11111111-1111-4111-8111-111111111111"),
                actual_price=1.0,
                filled_qty=1.0,
                commission=0.0,
                timestamp=T0,
                broker_order_id="o",
                pip_value=bad,  # type: ignore[arg-type]
            )


def test_save_live_execution_persists_pip_value(database) -> None:
    signal_id = _seed_signal(database)
    assert database.save_live_execution(
        _execution(signal_id, pip_value=4321.0)
    )
    assert _stored_pip_values() == [4321.0]


def test_save_live_execution_without_pip_value_stores_null(database) -> None:
    signal_id = _seed_signal(database)
    assert database.save_live_execution(_execution(signal_id))
    assert _stored_pip_values() == [None]


def test_broker_close_fill_persists_pip_value(database) -> None:
    parent = _seed_signal(database)
    assert database.set_live_signal_broker_order_id(parent, "entry-1")
    database.save_live_execution(_execution(parent, broker_order_id="entry-1"))

    persisted = ledger_store.record_live_broker_side_close_fill(
        parent_signal_id=parent,
        close_reason="ctrader_position_close",
        filled_qty=2.0,
        actual_price=1.25,
        actual_price_observed="observed",
        commission=0.0,
        timestamp=T0,
        broker_order_id="close-1",
        dedupe_key="ctrader:deal:999",
        pip_value=777.0,
    )
    assert persisted == pytest.approx(2.0)
    assert _stored_pip_values() == [None, 777.0]


def test_serialized_row_carries_pip_value(database) -> None:
    signal_id = _seed_signal(database)
    database.save_live_execution(_execution(signal_id, pip_value=55.0))
    database.save_live_execution(
        _execution(
            signal_id,
            dedupe_key="second",
            broker_order_id="order-2",
        )
    )

    _balances, rows = ledger_store.load_live_account_stats_inputs("acc-1")
    by_order = {row["broker_order_id"]: row for row in rows}
    assert by_order["order-1"]["pip_value"] == pytest.approx(55.0)
    assert by_order["order-2"]["pip_value"] is None


def test_cumulative_amendment_never_values_an_older_null_row(database) -> None:
    """A growing amendment of a row stored without a value leaves it NULL: the
    rate of the part booked earlier is unknown. Rows this process booked cold
    are filled by the adapter's backfill instead."""
    signal_id = _seed_signal(database)
    database.save_live_execution_up_to_cumulative(
        _execution(signal_id, filled_qty=5.0, dedupe_key="deal-1"), 5.0
    )
    database.save_live_execution_up_to_cumulative(
        _execution(signal_id, filled_qty=9.0, dedupe_key="deal-1", pip_value=88.0), 9.0
    )
    assert _stored_pip_values() == [None]


# ── adapter helper: cached, best-effort, never blocking ───────────────────────


def _ctrader_adapter():
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter.account_config_id = "acc-1"
    adapter._ProtoOAExecutionType = SimpleNamespace(ORDER_FILLED=1, ORDER_PARTIAL_FILL=2)
    adapter._ProtoOADealStatus = SimpleNamespace(FILLED=2, PARTIALLY_FILLED=3)
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._order_id_to_symbol[ENTRY_ORDER] = "EURUSD"
    return adapter


def _stream_event(*, signal_id: str, deal_id: int = 1001) -> SimpleNamespace:
    return SimpleNamespace(
        executionType=1,
        order=SimpleNamespace(
            orderId=ENTRY_ORDER,
            clientOrderId=signal_id,
            executedVolume=300_000,
            utcLastUpdateTimestamp=1_700_000_000_000,
        ),
        deal=SimpleNamespace(
            dealId=deal_id,
            orderId=ENTRY_ORDER,
            positionId=777,
            symbolId=1,
            filledVolume=300_000,
            executionPrice=1.2345,
            executionTimestamp=1_700_000_000_000,
            commission=0.0,
        ),
        HasField=lambda field: field in {"deal", "order"},
    )


def test_stream_fill_stores_cached_pip_value(database) -> None:
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    adapter = _ctrader_adapter()
    adapter._note_pip_value_for_ledger("EURUSD", 1234.5)

    asyncio.run(adapter._persist_execution_event(_stream_event(signal_id=signal_id)))

    assert _stored_pip_values() == [pytest.approx(1234.5)]


def test_stream_fill_books_null_when_lookup_cold(database) -> None:
    """No cached value and no connected session: the fill still books, with
    pip_value NULL - the lookup must never block or fail the booking (#784)."""
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    adapter = _ctrader_adapter()

    asyncio.run(adapter._persist_execution_event(_stream_event(signal_id=signal_id)))

    assert _stored_pip_values() == [None]
    assert database.get_live_signal_filled_qty(signal_id) == pytest.approx(300.0)


def test_failed_pip_value_lookup_logs_once_and_still_books(database, caplog) -> None:
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    adapter = _ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True

    async def _explode(symbol: str):
        raise RuntimeError("broker unreachable")

    adapter.get_pip_value = _explode  # type: ignore[method-assign]

    async def _run() -> None:
        await adapter._persist_execution_event(_stream_event(signal_id=signal_id))
        # Let the scheduled refresh run to completion inside this loop.
        for _ in range(10):
            await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING):
        asyncio.run(_run())

    assert _stored_pip_values() == [None]
    assert database.get_live_signal_filled_qty(signal_id) == pytest.approx(300.0)
    warnings = [
        r for r in caplog.records if "pip value" in r.getMessage().lower()
    ]
    assert len(warnings) == 1


def test_ledger_pip_value_cache_serves_repeat_reads_without_broker_call() -> None:
    """Every existing get_pip_value caller (entry sizing, loss breaker) warms
    the ledger cache, so the hot path normally never calls the broker."""
    from live_runner.base_adapter import LivePipValue

    adapter = _ctrader_adapter()
    calls = 0

    async def _fake(symbol: str) -> LivePipValue:
        nonlocal calls
        calls += 1
        return LivePipValue(
            value=4321.0,
            units_per_qty=1000.0,
            conversion_rate=4.321,
            quote_asset="USD",
            account_asset="EUR",
            source="test",
        )

    adapter.get_pip_value = _fake  # type: ignore[method-assign]

    async def _run() -> None:
        resolved = await adapter.get_pip_value("EURUSD")
        adapter._note_pip_value_for_ledger("eurusd", resolved.value)
        assert adapter._ledger_pip_value_for_fill("EURUSD") == pytest.approx(4321.0)
        # Second read is served from the cache: no further broker call.
        assert adapter._ledger_pip_value_for_fill("EURUSD") == pytest.approx(4321.0)

    asyncio.run(_run())
    assert calls == 1


def test_writer_forwards_pip_value_to_broker_close(database) -> None:
    parent = _seed_signal(database)
    database.set_live_signal_broker_order_id(parent, "entry-1")
    database.save_live_execution(_execution(parent, broker_order_id="entry-1"))

    persisted = asyncio.run(
        ledger_writer.record_broker_close(
            record_live_broker_side_close_fill=ledger_store.record_live_broker_side_close_fill,
            parent_signal_id=parent,
            close_reason="test_close",
            filled_qty=1.0,
            actual_price=1.25,
            actual_price_observed="observed",
            commission=0.0,
            timestamp=T0,
            broker_order_id="close-1",
            dedupe_key="close-dedupe-1",
            pip_value=321.0,
        )
    )
    assert persisted == pytest.approx(1.0)
    assert _stored_pip_values() == [None, pytest.approx(321.0)]


# ── staleness: the FX leg of a cached value moves ─────────────────────────────


def _resolved(value: float):
    from live_runner.base_adapter import LivePipValue

    return LivePipValue(
        value=value,
        units_per_qty=1000.0,
        conversion_rate=value / 1000.0,
        quote_asset="USD",
        account_asset="EUR",
        source="test",
    )


def _connected_adapter():
    adapter = _ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    return adapter


async def _drain() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def test_stale_cached_value_serves_the_fill_and_refreshes(monkeypatch) -> None:
    from live_runner import base_adapter

    clock = [1000.0]
    monkeypatch.setattr(base_adapter.time, "monotonic", lambda: clock[0])
    adapter = _connected_adapter()
    calls = 0

    async def _fake(symbol: str):
        nonlocal calls
        calls += 1
        adapter._note_pip_value_for_ledger(symbol, 900.0)
        return _resolved(900.0)

    adapter.get_pip_value = _fake  # type: ignore[method-assign]

    async def _run() -> None:
        adapter._note_pip_value_for_ledger("EURUSD", 800.0)
        clock[0] += adapter._LEDGER_PIP_VALUE_REFRESH_SECONDS - 1
        assert adapter._ledger_pip_value_for_fill("EURUSD") == 800.0
        await _drain()
        assert calls == 0

        clock[0] += 2
        # The fill never waits: it books the last value while the refresh runs.
        assert adapter._ledger_pip_value_for_fill("EURUSD") == 800.0
        await _drain()
        assert calls == 1
        assert adapter._ledger_pip_value_for_fill("EURUSD") == 900.0

    asyncio.run(_run())


def test_refresh_does_not_reconnect_an_unauthenticated_session() -> None:
    adapter = _connected_adapter()
    adapter._authenticated = False
    calls = 0

    async def _fake(symbol: str):
        nonlocal calls
        calls += 1
        return _resolved(1.0)

    adapter.get_pip_value = _fake  # type: ignore[method-assign]

    async def _run() -> None:
        assert adapter._ledger_pip_value_for_fill("EURUSD") is None
        await _drain()

    asyncio.run(_run())
    assert calls == 0


# ── the booking path is never broken by the lookup ────────────────────────────


def test_pip_value_read_never_raises_into_the_booking_path(monkeypatch) -> None:
    adapter = _connected_adapter()

    def _boom(symbol: str) -> None:
        raise ValueError("scheduling broke")

    monkeypatch.setattr(adapter, "_schedule_ledger_pip_value_refresh", _boom)

    assert adapter._ledger_pip_value_for_fill("EURUSD") is None


def test_disconnect_cancels_the_background_lookup() -> None:
    async def _run() -> None:
        adapter = _connected_adapter()
        started = asyncio.Event()

        async def _hang(symbol: str):
            started.set()
            await asyncio.Event().wait()

        adapter.get_pip_value = _hang  # type: ignore[method-assign]
        assert adapter._ledger_pip_value_for_fill("EURUSD") is None
        # The adapter keeps a strong reference: a detached task can be
        # garbage-collected mid-flight.
        (task,) = adapter._ledger_pip_value_tasks.values()
        await asyncio.wait_for(started.wait(), 1.0)

        await adapter.disconnect()
        await _drain()

        assert task.cancelled()
        assert not adapter._ledger_pip_value_tasks

    asyncio.run(_run())


def test_ctrader_adapter_uses_the_real_method_not_the_mixin_stub() -> None:
    from live_runner.base_adapter import BaseLiveAdapter
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    for name in ("_ledger_pip_value_for_fill", "_remember_unvalued_ledger_row"):
        assert getattr(CTraderLiveAdapter, name) is getattr(BaseLiveAdapter, name)


@pytest.mark.parametrize("stored", [0.0, -5.0, float("inf")])
def test_corrupt_stored_pip_value_rehydrates_as_unknown(stored) -> None:
    from shared.db.live_models import LiveExecutionModel

    record = LiveExecutionModel.from_live_execution(
        _execution("11111111-1111-4111-8111-111111111111")
    )
    record.pip_value = stored

    assert record.to_live_execution().pip_value is None


def test_ctrader_get_pip_value_warms_the_ledger_cache() -> None:
    """The real lookup, as entry sizing calls it, feeds the booking path."""
    from live_runner import ctrader_adapter as ctrader

    adapter = _connected_adapter()
    scale = ctrader._symbol_scale_from_broker_props(
        digits=5, lot_size=10_000_000, min_volume=100_000, fallback=None
    )
    assert scale is not None
    adapter._symbol_props["EURUSD"] = scale
    adapter._symbol_assets["EURUSD"] = (1, 2)
    adapter._deposit_asset_id = 2
    adapter._asset_names = {1: "EUR", 2: "USD"}

    async def _run() -> None:
        resolved = await adapter.get_pip_value("EURUSD")
        assert adapter._ledger_pip_value_for_fill("EURUSD") == resolved.value

    asyncio.run(_run())


def test_a_lookup_cancelled_by_disconnect_is_retried_at_once() -> None:
    async def _run() -> None:
        adapter = _connected_adapter()
        calls = 0

        async def _hang(symbol: str):
            nonlocal calls
            calls += 1
            await asyncio.Event().wait()

        adapter.get_pip_value = _hang  # type: ignore[method-assign]
        adapter._ledger_pip_value_for_fill("EURUSD")
        await _drain()
        await adapter.disconnect()
        adapter._connected = True
        adapter._authenticated = True
        adapter._ledger_pip_value_for_fill("EURUSD")
        await _drain()
        assert calls == 2
        await adapter.disconnect()

    asyncio.run(_run())


def test_an_oversized_int_pip_value_is_refused_not_crashed() -> None:
    with pytest.raises(ValidationError):
        _execution("11111111-1111-4111-8111-111111111111", pip_value=10**400)


# ── rows booked on a cold cache are filled once the lookup succeeds ──────────


async def _settle() -> None:
    """Wait for the adapter's lookup and backfill tasks (they use threads)."""
    for _ in range(200):
        await asyncio.sleep(0.01)
        others = asyncio.all_tasks() - {asyncio.current_task()}
        if not others:
            return
    raise AssertionError("adapter tasks did not finish")


def _cold_fill_adapter(*answers: Any):
    """A connected adapter whose lookups answer ``answers`` in turn."""
    adapter = _connected_adapter()
    remaining = list(answers)

    async def _lookup(symbol: str):
        answer = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(answer, Exception):
            raise answer
        adapter._note_pip_value_for_ledger(symbol, answer)
        return _resolved(answer)

    adapter.get_pip_value = _lookup  # type: ignore[method-assign]
    return adapter


def test_cold_stream_fill_is_valued_once_the_lookup_succeeds(database) -> None:
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    adapter = _cold_fill_adapter(900.0)

    async def _run() -> None:
        await adapter._persist_execution_event(_stream_event(signal_id=signal_id))
        await _settle()

    asyncio.run(_run())
    assert _stored_pip_values() == [900.0]


def test_cold_recovered_deal_is_valued_and_the_total_becomes_known(database) -> None:
    from viewer import live_stats

    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    exit_id, created = database.save_live_signal(
        make_live_signal(
            deployment_id=DEP_1,
            symbol="EURUSD",
            action="sell",
            theoretical_price=1.2355,
            timestamp=T0.replace(hour=11),
            metadata={},
        )
    )
    assert created
    adapter = _cold_fill_adapter(900.0)

    def _deal(deal_id: int, price: float, hour: int) -> SimpleNamespace:
        return SimpleNamespace(
            dealId=deal_id,
            dealStatus=2,
            orderId=ENTRY_ORDER,
            symbolId=1,
            filledVolume=200_000,
            executionPrice=price,
            executionTimestamp=int(T0.replace(hour=hour).timestamp() * 1000),
            commission=0,
        )

    async def _run() -> None:
        for sid, deal in ((signal_id, _deal(1, 1.2345, 10)), (exit_id, _deal(2, 1.2355, 11))):
            await adapter._persist_recovered_deals(
                signal_id=sid,
                signal_uuid=UUID(sid),
                broker_order_id=str(ENTRY_ORDER),
                details_res=SimpleNamespace(order=[], deal=[deal]),
            )
        await _settle()

    asyncio.run(_run())
    # The entry was booked before the first lookup answered. The total alone
    # does not show whether it was valued: the exit fill carries the scale.
    assert _stored_pip_values() == [900.0, 900.0]
    _balances, rows = ledger_store.load_live_account_stats_inputs("acc-1")
    realized = live_stats.calculate_realized_live_pnl(rows, pip_value_required=True)
    assert realized.total_pnl == pytest.approx(0.001 * 200.0 * 900.0)


def test_failed_lookup_keeps_the_rows_until_a_later_one_succeeds(database) -> None:
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    adapter = _cold_fill_adapter(RuntimeError("no quote"), 900.0)

    async def _run() -> None:
        await adapter._persist_execution_event(_stream_event(signal_id=signal_id))
        await _settle()
        assert _stored_pip_values() == [None]
        # Any later successful lookup, here entry sizing, values the row.
        await adapter.get_pip_value("EURUSD")
        await _settle()

    asyncio.run(_run())
    assert _stored_pip_values() == [900.0]


def test_failed_backfill_write_keeps_the_rows(database, monkeypatch) -> None:
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    adapter = _cold_fill_adapter(900.0)
    real = ledger_store.fill_missing_live_execution_pip_values
    attempts = []

    def _flaky(execution_ids, pip_value):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("database is locked")
        return real(execution_ids, pip_value)

    monkeypatch.setattr(ledger_store, "fill_missing_live_execution_pip_values", _flaky)

    async def _run() -> None:
        await adapter._persist_execution_event(_stream_event(signal_id=signal_id))
        await _settle()
        assert _stored_pip_values() == [None]
        await adapter.get_pip_value("EURUSD")
        await _settle()

    asyncio.run(_run())
    assert _stored_pip_values() == [900.0]


def test_backfill_leaves_older_null_rows_and_stored_values_alone(database) -> None:
    signal_id = _seed_signal(database, broker_order_id=str(ENTRY_ORDER))
    database.save_live_execution(
        _execution(signal_id, filled_qty=1.0, dedupe_key="older", broker_order_id="old")
    )
    database.save_live_execution(
        _execution(
            signal_id,
            filled_qty=1.0,
            dedupe_key="valued",
            broker_order_id="old-2",
            pip_value=5.0,
        )
    )
    adapter = _cold_fill_adapter(900.0)

    async def _run() -> None:
        await adapter._persist_execution_event(_stream_event(signal_id=signal_id))
        await _settle()

    asyncio.run(_run())
    assert _stored_pip_values() == [None, 5.0, 900.0]


def test_store_backfill_only_fills_null(database) -> None:
    signal_id = _seed_signal(database)
    valued = _execution(signal_id, pip_value=5.0, dedupe_key="a")
    empty = _execution(signal_id, dedupe_key="b", broker_order_id="order-2")
    database.save_live_execution(valued)
    database.save_live_execution(empty)

    filled = ledger_store.fill_missing_live_execution_pip_values(
        [str(valued.id), str(empty.id)], 900.0
    )

    assert filled == 1
    assert _stored_pip_values() == [5.0, 900.0]


def test_remembered_rows_are_bounded() -> None:
    adapter = _ctrader_adapter()
    for _ in range(adapter._LEDGER_PIP_VALUE_MAX_PENDING + 5):
        adapter._remember_unvalued_ledger_row("EURUSD", uuid4())
    assert (
        len(adapter._ledger_pip_value_pending_rows["EURUSD"])
        == adapter._LEDGER_PIP_VALUE_MAX_PENDING
    )


# ── the scale, against the figures reported in #784 ──────────────────────────


@pytest.mark.parametrize(
    ("symbol", "assets", "lot_size", "ledger_figure", "low", "high"),
    [
        # US500: one lot is one index unit (lotSize 100, in cents). Five closes
        # were booked at 1/100 of the ledger figure, e.g. -15,574.56 -> -155.75.
        ("US500", (3, 2), 100, -15574.56, -155.76, -155.74),
        # EURUSD: one lot is 100,000 EUR. The ledger showed -0.02 (rounded to
        # two decimals) against -17.98 booked.
        ("EURUSD", (1, 2), 10_000_000, -0.01798, -17.99, -17.97),
    ],
)
def test_pip_value_reproduces_the_booked_magnitude(
    symbol, assets, lot_size, ledger_figure, low, high
) -> None:
    from live_runner import ctrader_adapter as ctrader

    adapter = _connected_adapter()
    scale = ctrader._symbol_scale_from_broker_props(
        digits=5, lot_size=lot_size, min_volume=1, fallback=None
    )
    assert scale is not None
    adapter._symbol_props[symbol] = scale
    adapter._symbol_assets[symbol] = assets
    adapter._deposit_asset_id = 2  # a USD account
    adapter._asset_names = {1: "EUR", 2: "USD", 3: "US500"}

    pip_value = asyncio.run(adapter.get_pip_value(symbol)).value

    assert low <= ledger_figure * pip_value <= high


# ── gaps the mutation run found ──────────────────────────────────────────────


@pytest.mark.parametrize(("broker", "required"), [("ctrader", True), ("alpaca", False)])
def test_trades_payload_states_whether_the_account_needs_pip_values(
    isolated_db, broker, required
) -> None:
    from live_runner.accounts_store import ensure_live_account
    from viewer import http_helpers

    ensure_live_account("acc-payload", broker, is_demo=True)

    payload = asyncio.run(http_helpers._live_trades_payload("acc-payload"))

    assert payload["pip_value_required"] is required


def test_an_older_database_gets_the_column_and_keeps_its_fills(database, monkeypatch) -> None:
    import sqlite3

    database.save_live_execution(_execution(_seed_signal(database), pip_value=5.0))
    _db_core.get_engine().dispose()
    with sqlite3.connect(_db_core.DB_PATH) as conn:
        conn.execute("ALTER TABLE live_executions DROP COLUMN pip_value")

    for _ in range(2):  # the second start changes nothing
        monkeypatch.setattr(_db_core, "_DB_INITIALIZED", False)
        _db_core.init_db()
        assert _stored_pip_values() == [None]


def test_trades_payload_carries_the_stored_pip_value_of_each_fill(database) -> None:
    from viewer import http_helpers

    signal_id = _seed_signal(database)
    for order_id, pip_value in (("order-1", 900.0), ("order-2", None)):
        database.save_live_execution(
            _execution(signal_id, broker_order_id=order_id, pip_value=pip_value)
        )

    payload = asyncio.run(http_helpers._live_trades_payload("acc-1"))

    assert sorted((t["pip_value"] for t in payload["trades"]), key=str) == [900.0, None]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -1.0])
def test_a_bad_pip_value_is_never_cached(bad) -> None:
    adapter = _ctrader_adapter()

    adapter._note_pip_value_for_ledger("EURUSD", bad)

    assert adapter._ledger_pip_value_for_fill("EURUSD") is None


@pytest.mark.parametrize("stored", [-5.0, 0.0, float("inf")])
def test_corrupt_stored_pip_value_is_none_in_the_serialized_row(database, stored) -> None:
    import sqlite3

    signal_id = _seed_signal(database)
    database.save_live_execution(_execution(signal_id, pip_value=5.0))
    with sqlite3.connect(_db_core.DB_PATH) as conn:
        conn.execute("UPDATE live_executions SET pip_value = ?", (stored,))

    _balances, rows = ledger_store.load_live_account_stats_inputs("acc-1")

    assert [row["pip_value"] for row in rows] == [None]
