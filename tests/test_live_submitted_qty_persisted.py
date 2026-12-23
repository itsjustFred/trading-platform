"""The signal row's requested quantity is the one the broker was asked for (#578).

The pre-submit leverage clamp (#359) and each adapter's quantity grid can submit
less than sizing asked for. Every "is something still outstanding" reader
compares persisted fills against ``explicit_qty``/``qty`` on the signal row, so
a row carrying the larger figure reads as unfilled forever after a full fill.
These tests run the real ``submit_order`` of both adapters against the real
signal store, with a fake broker underneath.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from shared.models import LiveExecution, LiveSignal
from tests.conftest import seed_live_deployments
from tests.test_alpaca_adapter import _adapter, _FakePosition, _FakeTradingClient

DEPLOYMENT_ID = "11111111-1111-1111-1111-111111111578"


def _signal(symbol: str, action: str, metadata: dict[str, Any]) -> LiveSignal:
    return LiveSignal(
        id=uuid.uuid4(),
        deployment_id=DEPLOYMENT_ID,
        symbol=symbol,
        action=action,
        theoretical_price=float(metadata.get("entry_price", 100.0)),
        timestamp=datetime.now(timezone.utc),
        metadata=metadata,
    )


def _pending_limit_metadata(
    qty: float, *, level: float, stop: float, take_profit: float
) -> dict[str, Any]:
    return {
        "qty": qty,
        "explicit_qty": qty,
        "entry_price": level,
        "stop_loss": stop,
        "take_profit": take_profit,
        "pending_entry_order_type": "limit",
        "pending_entry_level": level,
    }


def _fill(database, signal: LiveSignal, qty: float, *, part: int = 1) -> None:
    assert database.save_live_execution(
        LiveExecution(
            signal_id=signal.id,
            actual_price=100.0,
            filled_qty=qty,
            commission=0.0,
            timestamp=datetime.now(timezone.utc),
            dedupe_key=f"fill-{signal.id}-{part}",
            broker_order_id="555",
        )
    )


def _ctrader_adapter(monkeypatch, *, step_volume: int = 1):
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAOrderType,
        ProtoOATimeInForce,
        ProtoOATradeSide,
    )

    from live_runner.ctrader_adapter import CTraderLiveAdapter, SymbolScale

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._symbol_props = {
        "EURUSD": SymbolScale(
            volume_per_qty=1.0,
            price_digits=5,
            min_volume=1,
            lot_size=100_000.0,
            step_volume=step_volume,
        )
    }
    adapter._ProtoOANewOrderReq = ProtoOANewOrderReq
    adapter._ProtoOAOrderType = ProtoOAOrderType
    adapter._ProtoOATradeSide = ProtoOATradeSide
    adapter._ProtoOATimeInForce = ProtoOATimeInForce

    sent: list[Any] = []

    async def _send(request):
        sent.append(request)
        return SimpleNamespace()

    monkeypatch.setattr(adapter, "_submit_new_order_request", _send)
    monkeypatch.setattr(adapter, "_extract_order_id_from_payload", lambda _r: 555)
    return adapter, sent


def test_ctrader_clamped_and_floored_pending_entry_is_done_after_its_full_fill(
    isolated_db_sandbox, monkeypatch
) -> None:
    """Sized 5000, clamped to 2050 by the caps, floored to the 100 step."""
    database, _, _ = isolated_db_sandbox
    seed_live_deployments(database, [DEPLOYMENT_ID])
    adapter, sent = _ctrader_adapter(monkeypatch, step_volume=100)
    signal = _signal(
        "EURUSD",
        "buy",
        _pending_limit_metadata(5000.0, level=1.1, stop=1.05, take_profit=1.2),
    )

    asyncio.run(adapter.submit_order(signal, qty=2050.0))

    assert sent[0].volume == 2000
    row = database.get_live_signal_metadata(str(signal.id))
    assert row["explicit_qty"] == row["qty"] == pytest.approx(2000.0)
    # Resting: nothing filled yet, so it must stay listed.
    assert database.list_live_deployment_unfilled_entry_order_refs(DEPLOYMENT_ID)

    _fill(database, signal, 2000.0)

    assert database.list_live_deployment_unfilled_entry_order_refs(DEPLOYMENT_ID) == set()


def test_alpaca_clamped_and_floored_pending_entry_is_done_after_its_full_fill(
    isolated_db_sandbox, monkeypatch
) -> None:
    """Sized 5000, clamped to 20.5 by the caps, floored to whole shares."""
    database, _, _ = isolated_db_sandbox
    seed_live_deployments(database, [DEPLOYMENT_ID])
    client = _FakeTradingClient()
    adapter = _adapter(client)
    signal = _signal(
        "AAPL",
        "buy",
        _pending_limit_metadata(5000.0, level=100.0, stop=95.0, take_profit=110.0),
    )

    asyncio.run(adapter.submit_order(signal, qty=20.5))

    assert float(client.submitted[0].qty) == pytest.approx(20.0)
    row = database.get_live_signal_metadata(str(signal.id))
    assert row["explicit_qty"] == row["qty"] == pytest.approx(20.0)

    _fill(database, signal, 12.0)
    # A partial fill leaves the remainder resting at the broker.
    assert database.list_live_deployment_unfilled_entry_order_refs(DEPLOYMENT_ID)

    _fill(database, signal, 8.0, part=2)

    assert database.list_live_deployment_unfilled_entry_order_refs(DEPLOYMENT_ID) == set()


def test_alpaca_capped_exit_is_done_after_its_full_fill(isolated_db_sandbox) -> None:
    """The position shrank between sizing and submit: 10 asked, 6 sent."""
    database, _, _ = isolated_db_sandbox
    seed_live_deployments(database, [DEPLOYMENT_ID])
    client = _FakeTradingClient(positions=[_FakePosition("AAPL", 6.0)])
    adapter = _adapter(client)
    signal = _signal(
        "AAPL",
        "sell",
        {
            "exit_only": True,
            "risk_sizing_mode": "exit_only",
            "signal_intent": "exit",
            "qty": 10.0,
            "explicit_qty": 10.0,
        },
    )

    asyncio.run(adapter.submit_order(signal, qty=10.0))

    assert float(client.submitted[0].qty) == pytest.approx(6.0)
    row = database.get_live_signal_metadata(str(signal.id))
    assert row["explicit_qty"] == row["qty"] == pytest.approx(6.0)

    _fill(database, signal, 6.0)

    assert (
        database.list_live_deployment_unfilled_exit_orders(DEPLOYMENT_ID, "AAPL") == []
    )
