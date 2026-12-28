"""Shared harness for the cTrader broker-close reconcile characterization tests.

Runs inside a ``sandboxed_env`` subprocess (the adapter binds the asyncio
reactor at ``_load_openapi_types``): builds a throwaway SQLite ledger, wires a
``CTraderLiveAdapter`` to ``tests.fakes.ctrader.FakeCTraderBroker`` without
``connect()`` (``_client``/``_authenticated``/``_loop`` are set directly and the
symbol caches are loaded through the fake transport), then drives
``adapter.reconcile_executions()`` - the public reconcile entry - against
broker-side closes the stream never delivered.

Each scenario returns a JSON-serialisable dict; the pytest wrapper asserts on
it. ``run_all`` never raises: a scenario failure is reported as
``{"ok": False, "error": ...}`` so one bad scenario cannot hide the others.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import multiprocessing
import os
import sys
import traceback
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlmodel import SQLModel

from live_runner.accounts_store import get_live_adapter_state
from live_runner.control_state import (
    list_live_control_audit,
    list_stopped_enforced_deployment_ids,
)
from live_runner.deployments_store import list_live_deployments
from live_runner.ledger.store import (
    LEDGER_RECONCILIATION_AUDIT_ACTION,
    get_live_deployment_net_filled_qty,
    save_live_signal,
)
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveAccountModel,
    LiveDeploymentModel,
    LiveExecutionModel,
)

ACCOUNT = "ctrader-reconcile-harness"
DEPLOYMENT = "dep-reconcile-harness"
SYMBOL = "EURUSD"
SYMBOL_ID = 1
MS_PER_DAY = 24 * 60 * 60 * 1000


def _sandbox_database(db_dir: Path) -> Any:
    """Point the database stores at a throwaway SQLite file (conftest's recipe)."""
    from tests.conftest import _live_database_namespace

    data_dir = db_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "backtests.db"
    engine = _db_core.create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    _db_core.event.listen(engine, "connect", _db_core._configure_sqlite_connection)
    SQLModel.metadata.create_all(engine)
    _db_core.ENGINE = engine
    _db_core.DB_PATH = db_path
    _db_core.DATA_DIR = data_dir
    _db_core._DB_INITIALIZED = False
    return _live_database_namespace()


def _seed(database: Any) -> None:
    _db_core.init_db()
    with _db_core.get_session() as session:
        if session.get(LiveAccountModel, ACCOUNT) is None:
            session.add(
                LiveAccountModel(id=ACCOUNT, broker="fixture", name=ACCOUNT)
            )
            session.flush()
        if session.get(LiveDeploymentModel, DEPLOYMENT) is None:
            session.add(
                LiveDeploymentModel(
                    id=DEPLOYMENT,
                    strategy_name="fixture-reconcile",
                    account_id=ACCOUNT,
                    symbols_json=[SYMBOL],
                    timeframe="1m",
                    status="PAUSED",
                )
            )
        session.commit()


def _deal_list_requests(broker: Any) -> list[Any]:
    from tests.fakes.ctrader import _ensure_types

    _ensure_types()
    m = __import__("tests.fakes.ctrader", fromlist=["_m"])._m
    return [
        r
        for r in broker.requests
        if isinstance(r, m.ProtoOADealListReq)
    ]


def _windows(broker: Any) -> list[tuple[int, int]]:
    return [
        (int(getattr(r, "fromTimestamp", 0) or 0), int(getattr(r, "toTimestamp", 0) or 0))
        for r in _deal_list_requests(broker)
    ]


def _flags(database: Any) -> list[dict[str, Any]]:
    return [
        row
        for row in list_live_control_audit(limit=400)
        if row["action"] == LEDGER_RECONCILIATION_AUDIT_ACTION
    ]


def _ledger(database: Any) -> float:
    return float(get_live_deployment_net_filled_qty(DEPLOYMENT, SYMBOL))


def _executions(database: Any) -> list[Any]:
    with _db_core.get_session() as session:
        return list(session.query(LiveExecutionModel).all())


async def _make_adapter(client: Any) -> Any:
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="12345",
        account_config_id=ACCOUNT,
        demo=True,
        connect_max_attempts=1,
        connect_timeout_seconds=10,
    )
    adapter._client = client
    adapter._connected = True
    adapter._authenticated = True
    adapter._loop = asyncio.get_running_loop()
    adapter._load_openapi_types()
    await adapter._load_symbols_into_cache()
    adapter._broker_close_deal_list_min_interval_seconds = 0.0
    return adapter


def _open_close_cycle(
    broker: Any, *, entry_ts_ms: int, close_ts_ms: int
) -> tuple[Any, Any]:
    """Submit+fill an entry through the adapter path is heavy; instead drive
    the broker directly: an accepted entry order filled on ``advance`` opens a
    protected position, then a mark cross closes it - all broker-side truth.

    Returns ``(signal_id, position_id)`` after patching the entry order's
    ``positionId`` so ``OrderListByPositionId`` reports the opener (the fake
    only binds ``bound_position_id`` bookkeeping, not the proto field).
    """
    raise NotImplementedError  # replaced by _entry_then_close below


async def _entry_then_close(
    adapter: Any, broker: Any, *, signal: Any
) -> tuple[str, int]:
    """Submit ``signal`` through the adapter, fill it, then SL/TP-close the
    position broker-side. Returns ``(signal_id, position_id)``."""
    from shared.models import LiveSignal  # noqa: F401  (signal built by caller)

    order_id = await adapter.submit_order(signal, qty=1.0)
    assert order_id
    broker.advance(1.0)
    positions = list(broker.positions)
    assert len(positions) == 1, f"expected one position, got {positions}"
    return str(signal.id), positions[0]


def _signal(*, timestamp: datetime, stop_loss: float = 1.05, take_profit: float = 1.20) -> Any:
    from shared.models import LiveSignal

    return LiveSignal(
        deployment_id=DEPLOYMENT,
        symbol=SYMBOL,
        action="buy",
        theoretical_price=1.1,
        timestamp=timestamp,
        metadata={"stop_loss": stop_loss, "take_profit": take_profit},
    )


def _broker(*, now_ms: int, mark: float = 1.1) -> Any:
    from tests.fakes.ctrader import FakeCTraderBroker, FakeCTraderSymbol

    broker = FakeCTraderBroker(
        account_id=12345,
        symbols=[FakeCTraderSymbol.fx(SYMBOL, SYMBOL_ID)],
        mark_prices={SYMBOL: mark},
    )
    broker.now_ms = int(now_ms)
    return broker


def _result(**fields: Any) -> dict[str, Any]:
    return {"ok": True, **fields}


# ─── scenarios ────────────────────────────────────────────────────────────────


def scenario_old_close_beyond_seven_days(root: Path) -> dict[str, Any]:
    """A broker-side close ~10 days old is still found: the scan floor follows
    the oldest open ledger lot, not the flat 7-day window."""
    import time as time_mod

    from tests.fakes.ctrader import fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    now_ms = int(time_mod.time() * 1000)
    entry_ts_ms = now_ms - 10 * MS_PER_DAY
    broker = _broker(now_ms=entry_ts_ms)

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            signal = _signal(timestamp=datetime.fromtimestamp(entry_ts_ms / 1000, tz=timezone.utc))
            signal_id, position_id = await _entry_then_close(adapter, broker, signal=signal)
            # SL/TP close: mark crosses the 1.05 stop.
            broker.set_mark_price(SYMBOL, 1.0)
            broker.advance(1.0)
            close_deals = [
                d for d in broker.deals if d.HasField("closePositionDetail")
            ]
            assert close_deals, "broker produced no closing deal"
            recovered = await adapter.reconcile_executions()
            return {
                "recovered": recovered,
                "ledger": _ledger(database),
                "signal_id": signal_id,
                "position_id": position_id,
                "windows": _windows(broker),
                "close_deal_ts": int(close_deals[0].executionTimestamp),
                "executions": len(_executions(database)),
                "flags": [f.get("detail", {}).get("cause") for f in _flags(database)],
            }

    out = asyncio.run(main())
    close_ts = out["close_deal_ts"]
    covered = any(start <= close_ts <= end for start, end in out["windows"])
    return _result(
        recovered=out["recovered"],
        ledger=out["ledger"],
        covered=covered,
        min_from_ms=min(s for s, _ in out["windows"]),
        executions=out["executions"],
        flags=out["flags"],
    )


def scenario_boundary_deal(root: Path) -> dict[str, Any]:
    """A close deal stamped exactly on a 7-day window boundary is fetched by
    both abutting windows and booked exactly once."""
    import time as time_mod
    from unittest import mock

    from tests.fakes.ctrader import fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    frozen_now_ms = int(time_mod.time() * 1000)
    boundary_ms = frozen_now_ms - 7 * MS_PER_DAY
    entry_ts_ms = frozen_now_ms - 10 * MS_PER_DAY
    broker = _broker(now_ms=entry_ts_ms)

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            signal = _signal(timestamp=datetime.fromtimestamp(entry_ts_ms / 1000, tz=timezone.utc))
            await _entry_then_close(adapter, broker, signal=signal)
            # Move the broker clock so the SL/TP close lands exactly on the
            # boundary between the two scan windows.
            broker.now_ms = boundary_ms - 1000
            broker.set_mark_price(SYMBOL, 1.0)
            broker.advance(1.0)
            close_deals = [
                d for d in broker.deals
                if d.HasField("closePositionDetail")
            ]
            assert close_deals, "broker produced no closing deal"
            assert int(close_deals[0].executionTimestamp) == boundary_ms, (
                f"close deal ts "
                f"{int(close_deals[0].executionTimestamp)} != {boundary_ms}"
            )
            with mock.patch.object(time_mod, "time", return_value=frozen_now_ms / 1000):
                recovered = await adapter.reconcile_executions()
            state = get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan") or {}
            return {
                "recovered": recovered,
                "ledger": _ledger(database),
                "windows": _windows(broker),
                "boundary_ms": boundary_ms,
                "state": state,
                "close_rows": len([
                    e for e in _executions(database)
                ]),
                "flags": [f.get("detail", {}).get("cause") for f in _flags(database)],
            }

    out = asyncio.run(main())
    boundary = out["boundary_ms"]
    hits = [w for w in out["windows"] if w[0] <= boundary <= w[1]]
    return _result(
        recovered=out["recovered"],
        ledger=out["ledger"],
        windows_hit=hits,
        windows=out["windows"],
        state=out["state"],
        frozen_now_ms=frozen_now_ms,
        executions=out["close_rows"],
        flags=out["flags"],
    )


def scenario_cursor_resume_after_restart(root: Path) -> dict[str, Any]:
    """Pass 1 fails every deal-list window; the persisted cursor carries the
    uncovered ranges to a NEW adapter instance (restart) whose pass 2 books
    the close.

    ``time.time`` is frozen per pass so the persisted ``top_ms`` values are
    exact and the second pass's fresh gap is deterministic.
    """
    import time as time_mod
    from unittest import mock

    from live_runner.ctrader_adapter import CTraderApiError
    from tests.fakes.ctrader import fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    now_ms = int(time_mod.time() * 1000)
    pass1_now_ms = now_ms
    pass2_now_ms = now_ms + 60_000
    entry_ts_ms = now_ms - 3 * MS_PER_DAY
    broker = _broker(now_ms=entry_ts_ms)

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            signal = _signal(timestamp=datetime.fromtimestamp(entry_ts_ms / 1000, tz=timezone.utc))
            await _entry_then_close(adapter, broker, signal=signal)
            broker.set_mark_price(SYMBOL, 1.0)
            broker.advance(1.0)

            # Pass 1: every deal-list read fails -> nothing covered, cursor pending.
            real_handle = broker.handle

            def failing_handle(request: Any) -> Any:
                from tests.fakes.ctrader import _ensure_types

                _ensure_types()
                m = __import__("tests.fakes.ctrader", fromlist=["_m"])._m
                if isinstance(request, m.ProtoOADealListReq):
                    raise CTraderApiError("TOO_MANY_REQUESTS", "deal list down")
                return real_handle(request)

            broker.handle = failing_handle  # type: ignore[assignment]
            with mock.patch.object(
                time_mod, "time", return_value=pass1_now_ms / 1000
            ):
                recovered1 = await adapter.reconcile_executions()
            state1 = get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan") or {}
            pending1 = state1.get("pending") or []
            ledger_after_pass1 = _ledger(database)

            # Pass 2: a NEW adapter instance (restart) with the broker healed.
            broker.handle = real_handle  # type: ignore[assignment]
            adapter2 = await _make_adapter(client)
            requests_before = len(broker.requests)
            with mock.patch.object(
                time_mod, "time", return_value=pass2_now_ms / 1000
            ):
                recovered2 = await adapter2.reconcile_executions()
            state2 = get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan") or {}
            return {
                "windows": _windows(broker),
                "recovered1": recovered1,
                "recovered2": recovered2,
                "pending1": pending1,
                "top_ms1": state1.get("top_ms"),
                "top_ms2": state2.get("top_ms"),
                "ledger_after_pass1": ledger_after_pass1,
                "ledger": _ledger(database),
                "requests_before_pass2": requests_before,
                "executions": len(_executions(database)),
                "flags": [f.get("detail", {}).get("cause") for f in _flags(database)],
            }

    return _result(
        pass1_now_ms=pass1_now_ms,
        pass2_now_ms=pass2_now_ms,
        **asyncio.run(main()),
    )


def scenario_order_rejected_opener(root: Path) -> dict[str, Any]:
    """#538: a REJECTED order on the position must not count as an
    opening-order candidate.

    The rejected order carries the ``clientOrderId`` of a SECOND persisted
    signal, so while order status is ignored it resolves to a different
    parent than the real filled opener and the close is flagged
    ``ambiguous_parent`` instead of being booked. Once status is checked
    the rejected order is skipped, the position resolves exactly one
    parent - the real FILLED opener - and the close books to it. The spy
    ``calls`` list records the parent resolution so the test can pin WHICH
    signal the close was attributed to, not just that something booked.
    """
    import time as time_mod

    from tests.fakes import ctrader as fakes_mod
    from tests.fakes.ctrader import _ensure_types, fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    now_ms = int(time_mod.time() * 1000)
    entry_ts_ms = now_ms - MS_PER_DAY
    broker = _broker(now_ms=entry_ts_ms)

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            signal = _signal(timestamp=datetime.fromtimestamp(entry_ts_ms / 1000, tz=timezone.utc))
            signal_id, _position_id = await _entry_then_close(
                adapter, broker, signal=signal
            )
            # A second persisted signal on the same account: the rejected
            # order below carries ITS id, so it resolves to a different
            # parent signal than the real filled opener.
            other_signal = _signal(
                timestamp=datetime.fromtimestamp(
                    (entry_ts_ms + 3_600_000) / 1000, tz=timezone.utc
                )
            )
            other_signal_id, _created = save_live_signal(other_signal)
            # Reject a second order on the position AFTER the fact: status
            # REJECTED, but ``OrderListByPositionId`` still reports it. A
            # rejected order never executed, so it must not be a parent
            # candidate (#538).
            _ensure_types()
            mm = fakes_mod._mm
            entry_proto = None
            for record in broker.orders.values():
                proto = getattr(record, "proto", record)
                if str(getattr(proto, "clientOrderId", "") or "") == str(signal_id):
                    entry_proto = proto
            assert entry_proto is not None
            rejected = mm.ProtoOAOrder()
            rejected.CopyFrom(entry_proto)
            rejected.orderId = 424242
            rejected.clientOrderId = str(other_signal_id)
            rejected.orderStatus = int(mm.ProtoOAOrderStatus.ORDER_STATUS_REJECTED)
            rejected.executedVolume = 0
            rejected.utcLastUpdateTimestamp = broker.now_ms
            record = fakes_mod._FakeOrder(
                proto=rejected,
                symbol_name=SYMBOL,
                symbol_id=SYMBOL_ID,
                accepted_ms=broker.now_ms,
            )
            broker.orders[424242] = record
            broker.set_mark_price(SYMBOL, 1.0)
            broker.advance(1.0)
            calls: list[Any] = []
            orig_deal = adapter._reconcile_position_close_deal
            orig_parent = adapter._resolve_position_parent_signal
            orig_persist = adapter._persist_position_close_fill

            async def spy_deal(deal: Any, **kw: Any) -> Any:
                try:
                    result = await orig_deal(deal, **kw)
                except Exception as exc:
                    calls.append({"fn": "deal", "raise": f"{type(exc).__name__}: {exc}"[:300]})
                    raise
                deal_id = int(getattr(deal, "dealId", 0))
                calls.append({"fn": "deal", "result": result, "deal_id": deal_id})
                return result

            async def spy_parent(position_id: int, **kw: Any) -> Any:
                result = await orig_parent(position_id, **kw)
                calls.append({"fn": "parent", "position_id": position_id, "result": result})
                return result

            async def spy_persist(**kw: Any) -> Any:
                result = await orig_persist(**kw)
                calls.append({"fn": "persist", "result": result})
                return result

            adapter._reconcile_position_close_deal = spy_deal  # type: ignore[method-assign]
            adapter._resolve_position_parent_signal = spy_parent  # type: ignore[method-assign]
            adapter._persist_position_close_fill = spy_persist  # type: ignore[method-assign]
            recovered = await adapter.reconcile_executions()
            state = get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan") or {}
            return {
                "recovered": recovered,
                "ledger": _ledger(database),
                "executions": len(_executions(database)),
                "signal_id": signal_id,
                "flags": [f.get("detail", {}).get("cause") for f in _flags(database)],
                "calls": calls,
                "state": state,
                "deal_count": len(broker.deals),
            }

    return _result(**asyncio.run(main()))


def scenario_redelivered_close_skipped(root: Path) -> dict[str, Any]:
    """A second reconcile pass finds the close deal already booked: the dedupe
    key short-circuits before any booking - recovered drops to zero and no
    second execution row appears."""
    import time as time_mod

    from tests.fakes.ctrader import fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    now_ms = int(time_mod.time() * 1000)
    entry_ts_ms = now_ms - 2 * MS_PER_DAY
    broker = _broker(now_ms=entry_ts_ms)

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            signal = _signal(timestamp=datetime.fromtimestamp(entry_ts_ms / 1000, tz=timezone.utc))
            await _entry_then_close(adapter, broker, signal=signal)
            broker.set_mark_price(SYMBOL, 1.0)
            broker.advance(1.0)
            first = await adapter.reconcile_executions()
            execs_after_first = len(_executions(database))
            # "Restart": a fresh adapter instance re-reads the same deal list.
            adapter2 = await _make_adapter(client)
            second = await adapter2.reconcile_executions()
            return {
                "first": first,
                "second": second,
                "execs_after_first": execs_after_first,
                "execs_after_second": len(_executions(database)),
                "ledger": _ledger(database),
                "flags": [f.get("detail", {}).get("cause") for f in _flags(database)],
            }

    return _result(**asyncio.run(main()))


def scenario_unattributable_close_flagged(root: Path) -> dict[str, Any]:
    """A manual position's SL/TP close names no opening order of ours: the
    scan flags ``no_opening_order`` and books nothing."""
    import time as time_mod

    from tests.fakes.ctrader import FakeCTraderBroker, FakeCTraderSymbol, fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    now_ms = int(time_mod.time() * 1000) - 120_000
    broker = FakeCTraderBroker(
        account_id=12345,
        symbols=[FakeCTraderSymbol.fx(SYMBOL, SYMBOL_ID)],
        mark_prices={SYMBOL: 1.1},
        positions=[
            {
                "symbol": SYMBOL,
                "position_id": 777001,
                "side": 1,
                "volume": 100_000,
                "entry_price": 1.1,
                "stop_loss": 1.05,
            }
        ],
    )
    broker.now_ms = now_ms

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            broker.set_mark_price(SYMBOL, 1.0)
            broker.advance(1.0)
            close_deals = [d for d in broker.deals if d.HasField("closePositionDetail")]
            assert close_deals, "expected a broker-side close deal"
            recovered = await adapter.reconcile_executions()
            return {
                "recovered": recovered,
                "ledger": _ledger(database),
                "executions": len(_executions(database)),
                "flags": [
                    {"cause": f.get("detail", {}).get("cause"), "action": f.get("action")}
                    for f in _flags(database)
                ],
            }

    return _result(**asyncio.run(main()))


def scenario_empty_page(root: Path) -> dict[str, Any]:
    """A deal list that returns zero rows still advances the scan cursor:
    recovered is 0, the state records the covered top, and nothing flags.

    ``time.time`` is frozen for the reconcile so the persisted ``top_ms``
    and the deal-list ``toTimestamp`` bounds are exact, not approximations
    of wall-clock now.
    """
    import time as time_mod
    from unittest import mock

    from tests.fakes.ctrader import fake_ctrader_transport

    database = _sandbox_database(root / "db")
    _seed(database)
    now_ms = int(time_mod.time() * 1000)
    broker = _broker(now_ms=now_ms - MS_PER_DAY)

    async def main() -> dict[str, Any]:
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            with mock.patch.object(
                time_mod, "time", return_value=now_ms / 1000
            ):
                recovered = await adapter.reconcile_executions()
            state = get_live_adapter_state(ACCOUNT, "ctrader_broker_close_scan") or {}
            return {
                "recovered": recovered,
                "state": state,
                "windows": _windows(broker),
                "executions": len(_executions(database)),
                "flags": [f.get("detail", {}).get("cause") for f in _flags(database)],
            }

    return _result(frozen_now_ms=now_ms, **asyncio.run(main()))


def _terminal_only_opener_scenario(
    *, status_name: str, executed_volume: int | None, order_id: int
) -> Any:
    """Build a scenario whose position lists exactly ONE non-closing order:
    a broker-side seeded position (no entry order of ours exists) plus one
    injected ``ProtoOAOrder`` carrying a persisted signal's
    ``clientOrderId``, the given ``ProtoOAOrderStatus`` name and
    ``executedVolume``.

    This is the #538 "only opener" shape: whether the close books against
    the injected order's signal or flags ``no_opening_order`` is decided
    purely by whether the scan treats that status/volume combination as a
    possible opener.
    """

    def scenario(root: Path) -> dict[str, Any]:
        import time as time_mod

        from tests.fakes import ctrader as fakes_mod
        from tests.fakes.ctrader import (
            FakeCTraderBroker,
            FakeCTraderSymbol,
            _ensure_types,
            fake_ctrader_transport,
        )

        database = _sandbox_database(root / "db")
        _seed(database)
        now_ms = int(time_mod.time() * 1000) - 120_000
        position_id = 777001
        broker = FakeCTraderBroker(
            account_id=12345,
            symbols=[FakeCTraderSymbol.fx(SYMBOL, SYMBOL_ID)],
            mark_prices={SYMBOL: 1.1},
            positions=[
                {
                    "symbol": SYMBOL,
                    "position_id": position_id,
                    "side": 1,
                    "volume": 100_000,
                    "entry_price": 1.1,
                    "stop_loss": 1.05,
                }
            ],
        )
        broker.now_ms = now_ms

        async def main() -> dict[str, Any]:
            _ensure_types()
            mm = fakes_mod._mm
            with fake_ctrader_transport(broker) as (_b, client):
                adapter = await _make_adapter(client)
                # A persisted signal on this account whose id the injected
                # order claims via ``clientOrderId`` - the shape a rejected
                # (or otherwise never-filled) order of ours leaves behind.
                persisted = _signal(
                    timestamp=datetime.fromtimestamp(
                        (now_ms - 3_600_000) / 1000, tz=timezone.utc
                    )
                )
                signal_id, _created = save_live_signal(persisted)
                # SL/TP close: mark crosses the seeded position's 1.05 stop.
                broker.set_mark_price(SYMBOL, 1.0)
                broker.advance(1.0)
                close_deals = [
                    d for d in broker.deals if d.HasField("closePositionDetail")
                ]
                assert close_deals, "broker produced no closing deal"
                # Inject the order AFTER the close: an ACCEPTED order placed
                # in ``broker.orders`` before ``advance`` would be filled by
                # the broker's own pipeline and never reach the scan as a
                # zero-volume candidate.
                order = mm.ProtoOAOrder()
                order.orderId = order_id
                order.clientOrderId = str(signal_id)
                order.orderType = int(mm.ProtoOAOrderType.MARKET)
                order.orderStatus = int(getattr(mm.ProtoOAOrderStatus, status_name))
                if executed_volume is not None:
                    # ``None`` leaves the proto2-optional field unset, the
                    # shape a broker payload that omits a zero field sends.
                    order.executedVolume = executed_volume
                order.positionId = position_id
                order.utcLastUpdateTimestamp = broker.now_ms
                order.tradeData.symbolId = SYMBOL_ID
                order.tradeData.volume = 100_000
                order.tradeData.tradeSide = 1
                order.tradeData.openTimestamp = broker.now_ms - 3_600_000
                broker.orders[order_id] = fakes_mod._FakeOrder(
                    proto=order,
                    symbol_name=SYMBOL,
                    symbol_id=SYMBOL_ID,
                    accepted_ms=broker.now_ms - 3_600_000,
                )
                # Spy on the attribution path itself: whether the injected
                # order is a candidate is decided in parent resolution,
                # before the ledger ever sees the close (the per-signal
                # reconcile path and the ledger's own caps make
                # recovered/ledger counts an indirect - and for ACCEPTED
                # orders, contaminated - signal).
                orig_deal = adapter._reconcile_position_close_deal
                orig_parent = adapter._resolve_position_parent_signal
                orig_persist = adapter._persist_position_close_fill
                calls: list[Any] = []
                parent_calls: list[Any] = []

                async def spy_deal(deal: Any, **kw: Any) -> Any:
                    try:
                        result = await orig_deal(deal, **kw)
                    except Exception as exc:
                        calls.append({"fn": "deal", "raise": f"{type(exc).__name__}: {exc}"[:300]})
                        raise
                    calls.append(
                        {
                            "fn": "deal",
                            "result": result,
                            "deal_id": int(getattr(deal, "dealId", 0)),
                        }
                    )
                    return result

                async def spy_parent(position_id: int, **kw: Any) -> Any:
                    resolved = await orig_parent(position_id, **kw)
                    parent_calls.append(
                        {"position_id": position_id, "result": resolved}
                    )
                    return resolved

                async def spy_persist(**kw: Any) -> Any:
                    result = await orig_persist(**kw)
                    calls.append({"fn": "persist", "result": result})
                    return result

                adapter._reconcile_position_close_deal = spy_deal  # type: ignore[method-assign]
                adapter._resolve_position_parent_signal = spy_parent  # type: ignore[method-assign]
                adapter._persist_position_close_fill = spy_persist  # type: ignore[method-assign]
                recovered = await adapter.reconcile_executions()
                return {
                    "recovered": recovered,
                    "ledger": _ledger(database),
                    "executions": len(_executions(database)),
                    "signal_id": str(signal_id),
                    "flags": [
                        {
                            "cause": f.get("detail", {}).get("cause"),
                            "action": f.get("action"),
                        }
                        for f in _flags(database)
                    ],
                    "calls": calls,
                    "parent_calls": parent_calls,
                }

        return _result(status=status_name, executed_volume=executed_volume, **asyncio.run(main()))

    return scenario


def scenario_scoped_stop_soak(root: Path) -> dict[str, Any]:
    """#422/#573 end-to-end: two deployments on the SAME symbol of one hedged
    account, a real ``CTraderLiveAdapter`` on the fake transport, real signal
    rows for both.

    Book: A's position + A's working LIMIT + B's position + B's working
    LIMIT + one manual position (no orders). Stopping A must close ONLY A's
    position id, cancel ONLY A's order, leave B and the manual position
    untouched - and the manual position blocks the stamp.
    """
    return _scoped_stop_soak(root, manual=True)


def scenario_scoped_stop_soak_clean(root: Path) -> dict[str, Any]:
    """The positive twin of ``scoped_stop_soak``: same book minus the manual
    position, so every open position attributes cleanly - A's own position
    closes, A's LIMIT cancels, B is untouched, and A is stamped."""
    return _scoped_stop_soak(root, manual=False)


def _scoped_stop_soak(root: Path, *, manual: bool) -> dict[str, Any]:
    import time as time_mod
    from uuid import uuid4

    from tests.fakes import ctrader as fakes_mod
    from tests.fakes.ctrader import (
        FakeCTraderBroker,
        FakeCTraderSymbol,
        _ensure_types,
        broker_fills_in_background,
        fake_ctrader_transport,
    )

    _sandbox_database(root / "db")
    _db_core.init_db()
    DEP_A = "11111111-1111-1111-1111-111111111111"
    DEP_B = "22222222-2222-2222-2222-222222222222"
    POS_A, POS_B, POS_MANUAL = 500001, 500002, 500003
    ORDER_A_LIMIT, ORDER_B_LIMIT = 910001, 920001
    ORDER_A_OPEN, ORDER_B_OPEN = 810001, 820001
    with _db_core.get_session() as session:
        session.add(
            LiveAccountModel(
                id=ACCOUNT, broker="ctrader", name=ACCOUNT, is_demo=True
            )
        )
        session.add(
            LiveDeploymentModel(
                id=DEP_A,
                strategy_name="scoped-a",
                account_id=ACCOUNT,
                symbols_json=[SYMBOL],
                timeframe="1m",
                status="STOPPED",
            )
        )
        session.add(
            LiveDeploymentModel(
                id=DEP_B,
                strategy_name="scoped-b",
                account_id=ACCOUNT,
                symbols_json=[SYMBOL],
                timeframe="1m",
                status="ACTIVE",
            )
        )
        session.commit()

    now_ms = int(time_mod.time() * 1000)
    broker = FakeCTraderBroker(
        account_id=12345,
        symbols=[FakeCTraderSymbol.fx(SYMBOL, SYMBOL_ID)],
        account_type="hedged",
        mark_prices={SYMBOL: 1.1},
        positions=[
            {
                "symbol": SYMBOL,
                "position_id": POS_A,
                "side": 1,
                "volume": 50_000,
                "entry_price": 1.1,
            },
            {
                "symbol": SYMBOL,
                "position_id": POS_B,
                "side": 1,
                "volume": 60_000,
                "entry_price": 1.1,
            },
            *(
                [
                    {
                        "symbol": SYMBOL,
                        "position_id": POS_MANUAL,
                        "side": 1,
                        "volume": 70_000,
                        "entry_price": 1.1,
                    }
                ]
                if manual
                else []
            ),
        ],
    )
    broker.now_ms = now_ms

    def _entry_signal(deployment_id: str, broker_order_id: str) -> str:
        from shared.models import LiveSignal

        signal = LiveSignal(
            deployment_id=deployment_id,
            symbol=SYMBOL,
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime.fromtimestamp(
                (now_ms - 3_600_000) / 1000, tz=timezone.utc
            ),
            metadata={
                "idempotency_key": uuid4().hex,
                "broker_order_id": broker_order_id,
            },
        )
        signal_id, created = save_live_signal(signal)
        assert created
        return signal_id

    a_entry = _entry_signal(DEP_A, "BRK-A-ENTRY")
    a_limit = _entry_signal(DEP_A, str(ORDER_A_LIMIT))
    b_entry = _entry_signal(DEP_B, "BRK-B-ENTRY")
    b_limit = _entry_signal(DEP_B, str(ORDER_B_LIMIT))

    def _order(
        order_id: int,
        client_order_id: str,
        order_type: int,
        status: int,
        *,
        position_id: int = 0,
        volume: int = 50_000,
    ) -> Any:
        _ensure_types()
        mm = fakes_mod._mm
        proto = mm.ProtoOAOrder()
        proto.orderId = order_id
        proto.clientOrderId = client_order_id
        proto.orderType = order_type
        proto.orderStatus = status
        # Proto default is IOC(3): an unset field would make ``advance``
        # cancel a non-marketable LIMIT as if it were IOC. Working orders
        # here are GTC.
        proto.timeInForce = 2
        proto.positionId = position_id
        proto.utcLastUpdateTimestamp = broker.now_ms
        proto.tradeData.symbolId = SYMBOL_ID
        proto.tradeData.volume = volume
        proto.tradeData.tradeSide = 1
        proto.tradeData.openTimestamp = now_ms - 3_600_000
        return fakes_mod._FakeOrder(
            proto=proto,
            symbol_name=SYMBOL,
            symbol_id=SYMBOL_ID,
            accepted_ms=broker.now_ms - 3_600_000,
        )

    # Filled openers bound to their positions (positionId set, closingOrder
    # unset) plus one ACCEPTED LIMIT each for A and B.
    broker.orders[ORDER_A_OPEN] = _order(
        ORDER_A_OPEN, a_entry, 1, 2, position_id=POS_A
    )
    broker.orders[ORDER_B_OPEN] = _order(
        ORDER_B_OPEN, b_entry, 1, 2, position_id=POS_B
    )
    broker.orders[ORDER_A_LIMIT] = _order(
        ORDER_A_LIMIT, a_limit, 2, 1, volume=10_000
    )
    broker.orders[ORDER_B_LIMIT] = _order(
        ORDER_B_LIMIT, b_limit, 2, 1, volume=10_000
    )

    async def main() -> dict[str, Any]:
        import live_runner.daemon as daemon
        from shared.models import LiveAccountConfig

        daemon.initialize_runtime()
        with fake_ctrader_transport(broker) as (_b, client):
            adapter = await _make_adapter(client)
            ledger: set[str] = set()
            deployments = list_live_deployments()
            # ClosePositionReq is an ack, not a fill, and the sweep waits for
            # the fill before it counts the close (#627): let the broker
            # advance while the enforcement runs.
            async with broker_fills_in_background(broker):
                await daemon._enforce_stopped_deployments(
                    deployments,
                    {ACCOUNT: adapter},
                    already_enforced=ledger,
                    account_lookup={
                        ACCOUNT: LiveAccountConfig(id=ACCOUNT, broker="ctrader")
                    },
                )
            broker.advance(1.0)
            from tests.fakes.ctrader import _ensure_types as _et

            _et()
            mq = fakes_mod._m
            close_ids = [
                int(r.positionId)
                for r in broker.requests
                if isinstance(r, mq.ProtoOAClosePositionReq)
            ]
            cancel_ids = [
                int(r.orderId)
                for r in broker.requests
                if isinstance(r, mq.ProtoOACancelOrderReq)
            ]
            return {
                "deployment_statuses": {
                    str(d.id): str(d.status) for d in deployments
                },
                "close_ids": close_ids,
                "cancel_ids": cancel_ids,
                "request_types": sorted(
                    {type(r).__name__ for r in broker.requests}
                ),
                "positions_after": sorted(int(p) for p in broker.positions),
                "order_status": {
                    str(oid): int(rec.proto.orderStatus)
                    for oid, rec in broker.orders.items()
                    if oid in {ORDER_A_LIMIT, ORDER_B_LIMIT}
                },
                "stamped": sorted(
                    list_stopped_enforced_deployment_ids()
                ),
                "ledger": sorted(ledger),
            }

    return _result(**asyncio.run(main()))


_SCENARIOS = {
    "old_close_beyond_seven_days": scenario_old_close_beyond_seven_days,
    "boundary_deal": scenario_boundary_deal,
    "cursor_resume_after_restart": scenario_cursor_resume_after_restart,
    "order_rejected_opener": scenario_order_rejected_opener,
    # #538 only-opener shapes: the position's single non-closing order is
    # terminal-and-unfilled (skipped -> ``no_opening_order``), terminal
    # with a partial fill, or non-terminal (FILLED/ACCEPTED) - the latter
    # must stay candidates even at zero executedVolume.
    "rejected_only_opener": _terminal_only_opener_scenario(
        status_name="ORDER_STATUS_REJECTED", executed_volume=0, order_id=424242
    ),
    "expired_only_opener": _terminal_only_opener_scenario(
        status_name="ORDER_STATUS_EXPIRED", executed_volume=0, order_id=424243
    ),
    "cancelled_only_opener": _terminal_only_opener_scenario(
        status_name="ORDER_STATUS_CANCELLED", executed_volume=0, order_id=424244
    ),
    "cancelled_partial_opener": _terminal_only_opener_scenario(
        status_name="ORDER_STATUS_CANCELLED", executed_volume=100_000, order_id=424245
    ),
    # #538 B1: non-terminal openers must NEVER be skipped, even at zero
    # executedVolume - a FILLED order's payload may omit the field (proto2
    # default 0) and an ACCEPTED order may still fill. Both stay candidates.
    "accepted_only_opener": _terminal_only_opener_scenario(
        status_name="ORDER_STATUS_ACCEPTED", executed_volume=0, order_id=424246
    ),
    "filled_zero_volume_opener": _terminal_only_opener_scenario(
        status_name="ORDER_STATUS_FILLED", executed_volume=None, order_id=424247
    ),
    "redelivered_close_skipped": scenario_redelivered_close_skipped,
    "unattributable_close_flagged": scenario_unattributable_close_flagged,
    "empty_page": scenario_empty_page,
    "scoped_stop_soak": scenario_scoped_stop_soak,
    "scoped_stop_soak_clean": scenario_scoped_stop_soak_clean,
}


class _LogCapture:
    """Collects log records emitted while a scenario runs."""

    def __init__(self) -> None:
        self.records: list[str] = []
        self._handler = logging.Handler()
        self._handler.emit = lambda record: self.records.append(  # type: ignore[method-assign]
            f"{record.levelname} {record.name}: {record.getMessage()}"
        )
        self._root = logging.getLogger()

    def __enter__(self) -> "_LogCapture":
        self._root.addHandler(self._handler)
        self._root.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: Any) -> None:
        self._root.removeHandler(self._handler)

    def tail(self, n: int = 40) -> list[str]:
        return self.records[-n:]


def run_scenario(name: str, work_root: Path) -> dict[str, Any]:
    scenario = _SCENARIOS[name]
    scenario_dir = Path(work_root) / name
    scenario_dir.mkdir(parents=True, exist_ok=True)
    with _LogCapture() as logs:
        try:
            result = scenario(scenario_dir)
        except Exception:
            result = {"ok": False, "error": traceback.format_exc()}
    result["log_tail"] = logs.tail()
    result["pid"] = os.getpid()
    return result


#: What a scenario would otherwise import on its own. Not ``ctrader_open_api``: it
#: installs the reactor while it is imported.
_PRELOADED = (
    "tests.fakes.ctrader",
    "live_runner.ctrader_adapter",
    "live_runner.account_discovery",
    "OpenSSL",
    "twisted.internet.asyncioreactor",
)


def run_all(work_root: Path, names: Iterable[str] = _SCENARIOS) -> dict[str, Any]:
    """Run each scenario in its own fork of this process.

    The imports, which cost far more than a scenario, are paid once; a fork
    still starts from the untouched post-import state, so no scenario can see
    process-wide state (database globals, daemon runtime, reactor) of another.
    """
    # Every scenario imports these; loading them here pays for them once.
    for module in _PRELOADED:
        importlib.import_module(module)

    # The reactor binds to the first event loop, so it must be born in the fork.
    assert "twisted.internet.reactor" not in sys.modules

    fork = multiprocessing.get_context("fork")
    payloads = {}
    for name in names:
        # This process was started with sandboxed_env(); the fork inherits it.
        with ProcessPoolExecutor(1, mp_context=fork) as pool:  # sandbox-env: no env parameter
            payloads[name] = pool.submit(run_scenario, name, work_root).result()
    return payloads


def main(argv: list[str]) -> int:
    work_root = Path(argv[1]) if len(argv) > 1 else Path("/tmp/ctrader-reconcile-harness")
    work_root.mkdir(parents=True, exist_ok=True)
    names = argv[2:] or list(_SCENARIOS)
    print(json.dumps(run_all(work_root, names), default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv))
