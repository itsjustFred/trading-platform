"""Safety-net tests for live execution, risk sizing boundaries, persistence and recovery.

These pin the behaviors that mutation testing showed were unprotected:
pip scaling, fallback-stop geometry, submit guards, fill persistence/idempotency,
and fail-closed recovery decisions.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import numpy as np
import pytest
from alpaca.trading.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from sqlalchemy import text
from sqlmodel import (
    SQLModel,
    select,
)

from live_runner.accounts_store import ensure_live_account
from live_runner.base_adapter import BaseLiveAdapter, LiveQuote, is_order_not_submitted
from live_runner.deployments_store import create_live_deployment
from live_runner.ledger.store import (
    _insert_live_execution_locked,
    find_live_signal_id_by_broker_order_id,
    get_live_signal_broker_order_id,
    get_live_signal_filled_qty,
    get_live_signal_reconciliation_cursor,
    get_live_signal_timestamp,
    list_live_signal_ids_for_reconciliation,
    list_live_signal_ids_missing_executions,
    save_live_execution,
    save_live_execution_up_to_cumulative,
    save_live_signal,
    set_live_signal_broker_order_id,
)
from risk.config import RiskConfig
from risk.engine import RiskEngine
from risk.models import TradeSignal
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveExecutionModel,
    LiveSignalModel,
)
from shared.models import LiveDeploymentConfig, LiveExecution, LiveSignal
from tests.conftest import seed_live_deployments
from tests.fakes import ctrader as ctrader_fakes
from tests.fakes.alpaca import (
    FakeAlpacaOrder,
    FakeAlpacaPositionRow,
    FakeAlpacaTradeUpdate,
    FakeAlpacaTradingClient,
)
from tests.fakes.ctrader import FakeCTraderBroker, FakeCTraderSymbol
from tests.helpers.adapter import FakeLiveAdapter


def _alpaca_order_id(label: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"alpaca-test:{label}"))


def _alpaca_stream_update(
    *,
    event: str,
    order_id: Any,
    client_order_id: str,
    filled_qty: float = 0.0,
    filled_avg_price: float | None = None,
    qty: float | None = None,
    price: float | None = None,
    execution_id: str | None = None,
    timestamp: datetime | None = None,
    order_qty: float | None = None,
    status: Any = OrderStatus.FILLED,
) -> FakeAlpacaTradeUpdate:
    """One Alpaca trade update, in the fake's broker-row shape.

    ``filled_qty`` is the order's CUMULATIVE filled quantity, as alpaca-py
    reports it; ``order_qty`` is the order's total requested quantity and
    ``status`` its status at the moment of the update - pass
    ``PARTIALLY_FILLED`` for ``partial_fill`` events rather than letting the
    default stamp a lie the wire could not produce for a partial fill.
    """
    when = timestamp or datetime.now(timezone.utc)
    return FakeAlpacaTradeUpdate(
        event=event,
        qty=qty,
        price=price,
        timestamp=when,
        execution_id=execution_id,
        order=FakeAlpacaOrder(
            id=order_id,
            client_order_id=client_order_id,
            symbol="AAPL",
            qty=filled_qty if order_qty is None else order_qty,
            status=status,
            filled_qty=filled_qty,
            filled_avg_price=filled_avg_price,
            filled_at=when,
        ),
    )


def _ctrader_messages() -> tuple[Any, Any]:
    """``(OpenApiMessages_pb2, OpenApiModelMessages_pb2)`` after type loading."""
    ctrader_fakes._ensure_types()
    return ctrader_fakes._m, ctrader_fakes._mm


_CTRADER_LOOP: Any = None


def _ctrader_loop() -> Any:
    """One throwaway loop for ``_load_openapi_types``' ``_loop`` assert; the
    wire is faked per-test so it never runs."""
    global _CTRADER_LOOP
    if _CTRADER_LOOP is None:
        _CTRADER_LOOP = asyncio.new_event_loop()
    return _CTRADER_LOOP


@pytest.fixture(autouse=True)
def _ctrader_adapter_without_reactor_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_load_openapi_types`` pins the asyncio reactor to ``adapter._loop``;
    these tests fake the wire, so the pin is stubbed out."""
    import live_runner.ctrader_adapter as ctrader_module

    monkeypatch.setattr(
        ctrader_module, "_ensure_asyncio_twisted_reactor", lambda _loop: None
    )


def _make_ctrader_adapter():
    """Bootstrap a detached cTrader adapter for unit-scoped tests.

    Real OpenAPI types and enums are loaded, so request builders produce the
    same protos the broker speaks; the wire itself stays per-test.
    """
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="123",
    )
    adapter._loop = _ctrader_loop()
    adapter._load_openapi_types()
    return module, adapter


def _brokered_ctrader_adapter(
    *,
    symbols: list[FakeCTraderSymbol] | None = None,
    mark_prices: dict[str, float] | None = None,
    **broker_kwargs: Any,
) -> tuple[Any, Any, FakeCTraderBroker]:
    """``(module, adapter, broker)``: an adapter whose wire is the shared fake.

    EURUSD symbol id 1 with a 1-unit-per-qty fallback-compatible scale is the
    default; pass ``symbols``/``mark_prices``/broker knobs to specialise.
    """
    module, adapter = _make_ctrader_adapter()
    broker = FakeCTraderBroker(
        account_id=int(adapter.ctid_trader_account_id or 123),
        symbols=(
            symbols
            if symbols is not None
            else [
                FakeCTraderSymbol.fx(
                    "EURUSD",
                    1,
                    digits=5,
                    lot_size=100_000.0,
                    min_volume=1,
                    step_volume=1,
                    max_volume=2_147_483_647,
                )
            ]
        ),
        mark_prices=(
            mark_prices if mark_prices is not None else {"EURUSD": 1.1}
        ),
        **broker_kwargs,
    )

    async def _send(request: Any, **_kwargs: Any) -> Any:
        return broker.handle(request)

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]
    adapter._fake_broker = broker
    # reconcile_executions and the order paths gate on a live client and an
    # authenticated session; without these the fake wire is never reached.
    adapter._client = object()
    adapter._authenticated = True
    return module, adapter, broker


def _ctrader_order_proto(
    *,
    order_id: int = 45678,
    client_order_id: str = "",
    symbol_id: int = 1,
    volume: int = 0,
    trade_side: int | None = None,
    order_status: int | None = None,
    open_ms: int = 0,
    closing: bool = False,
    position_id: int = 0,
    executed_volume: int = 0,
    utc_last_update_ms: int = 0,
) -> Any:
    """A ``ProtoOAOrder`` row for broker-book seeds and event payloads."""
    _m, mm = _ctrader_messages()
    order = mm.ProtoOAOrder()
    order.orderId = order_id
    if client_order_id:
        order.clientOrderId = client_order_id
    if order_status is not None:
        order.orderStatus = order_status
    if closing:
        order.closingOrder = True
    if position_id:
        order.positionId = position_id
    if executed_volume:
        order.executedVolume = executed_volume
    if utc_last_update_ms:
        order.utcLastUpdateTimestamp = utc_last_update_ms
    trade_data = order.tradeData
    trade_data.symbolId = symbol_id
    trade_data.volume = volume
    if trade_side is not None:
        trade_data.tradeSide = trade_side
    trade_data.openTimestamp = open_ms
    return order


def _ctrader_deal_proto(
    *,
    deal_id: int,
    order_id: int = 45678,
    position_id: int = 0,
    symbol_id: int = 1,
    filled_volume: int = 0,
    volume: int = 0,
    deal_status: int | None = None,
    execution_price: float = 1.2345,
    execution_ms: int = 0,
    trade_side: int | None = None,
    commission: int = 0,
    money_digits: int = 2,
    closed_volume: int | None = None,
) -> Any:
    """A ``ProtoOADeal`` row; ``closed_volume`` marks a position close."""
    _m, mm = _ctrader_messages()
    deal = mm.ProtoOADeal()
    deal.dealId = deal_id
    deal.orderId = order_id
    if position_id:
        deal.positionId = position_id
    if symbol_id:
        deal.symbolId = symbol_id
    deal.volume = volume
    deal.filledVolume = filled_volume
    if deal_status is not None:
        deal.dealStatus = deal_status
    deal.executionPrice = execution_price
    deal.executionTimestamp = execution_ms
    deal.moneyDigits = money_digits
    deal.commission = commission
    if trade_side is not None:
        deal.tradeSide = trade_side
    if closed_volume is not None:
        deal.closePositionDetail.closedVolume = closed_volume
    return deal


def _ctrader_exec_event(
    *,
    order: Any = None,
    deal: Any = None,
    position: Any = None,
    execution_type: int | None = None,
) -> Any:
    """A ``ProtoOAExecutionEvent`` carrying the given payloads."""
    m, _mm = _ctrader_messages()
    event = m.ProtoOAExecutionEvent()
    if order is not None:
        event.order.CopyFrom(order)
    if deal is not None:
        event.deal.CopyFrom(deal)
    if position is not None:
        event.position.CopyFrom(position)
    if execution_type is not None:
        event.executionType = execution_type
    return event


def _seed_ctrader_order(
    broker: FakeCTraderBroker,
    order: Any,
    *,
    symbol_name: str = "EURUSD",
    symbol_id: int = 1,
) -> int:
    """Put a proto order row into the fake's book under its own orderId."""
    order_id = int(order.orderId)
    broker.orders[order_id] = ctrader_fakes._FakeOrder(
        proto=order,
        symbol_name=symbol_name,
        symbol_id=symbol_id,
        accepted_ms=int(order.tradeData.openTimestamp),
    )
    return order_id


# ── Risk engine boundaries ─────────────────────────────────────────────────────


def _engine(**overrides: Any) -> RiskEngine:
    config = RiskConfig(
        max_risk_per_trade=overrides.pop("max_risk_per_trade", 0.01),
        max_total_exposure=overrides.pop("max_total_exposure", 0.05),
        max_positions=overrides.pop("max_positions", 5),
        default_sl_atr_multiplier=overrides.pop("default_sl_atr_multiplier", 2.0),
        **overrides,
    )
    return RiskEngine(config)


def test_position_size_scales_inversely_with_pip_value():
    """Kills mutant: dropping `* pip` from the sizing formula."""
    signal_kwargs = dict(
        action="buy",
        symbol="EURUSD",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit=None,
        timeframe="1h",
    )
    sized_pip_1 = _engine(max_notional_per_trade=0.2).calculate_position_size(
        signal=TradeSignal(**signal_kwargs, metadata={}),
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )
    # A cap of 100 % of balance does not bind for either pip value, so the
    # comparison sees the raw sizing formula (#146: the cap now counts
    # notional as size * entry * pip, so the explicit 20 % would bind both).
    uncapped = _engine(max_notional_per_trade=1.0)
    uncapped_pip_1 = uncapped.calculate_position_size(
        signal=TradeSignal(**signal_kwargs, metadata={}),
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )
    sized_pip_10 = uncapped.calculate_position_size(
        signal=TradeSignal(**signal_kwargs, metadata={}),
        account_balance=10_000.0,
        pip_value=10.0,
        current_exposure=0.0,
    )

    # Notional cap binds: explicit 0.2 * 10k = 2000 / entry 100 = 20 shares.
    assert sized_pip_1.position_size == pytest.approx(20.0)
    # Uncapped: 1 % of 10k = 100 / (2 * pip). pip 1 -> 50 (notional 5,000);
    # pip 10 -> 5 (notional 5 * 100 * 10 = 5,000). Dropping `* pip` gives 50,
    # capped to 10,000 / (100 * 10) = 10.
    assert uncapped_pip_1.position_size == pytest.approx(50.0)
    assert sized_pip_10.position_size == pytest.approx(5.0)


def test_fallback_stop_is_below_entry_for_buys_and_above_for_sells():
    """Kills mutant: fallback stop placed on the wrong side of entry."""
    buy = TradeSignal(
        action="buy", symbol="AAPL", entry_price=100.0, stop_loss=None,
        take_profit=None, timeframe="1h", metadata={"atr": 1.5},
    )
    sell = TradeSignal(
        action="sell", symbol="AAPL", entry_price=100.0, stop_loss=None,
        take_profit=None, timeframe="1h", metadata={"atr": 1.5},
    )
    sized_buy = _engine().calculate_position_size(
        signal=buy, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0
    )
    sized_sell = _engine().calculate_position_size(
        signal=sell, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0
    )

    long_stop = sized_buy.resolved_stop_loss
    short_stop = sized_sell.resolved_stop_loss
    assert long_stop is not None, "the long leg must carry a stop loss"
    assert long_stop < buy.entry_price, "a long stop must sit below entry"
    assert short_stop is not None, "the short leg must carry a stop loss"
    assert short_stop > sell.entry_price, "a short stop must sit above entry"
    # The resolved stop is returned, not written back onto the signal.
    assert buy.stop_loss is None
    assert sell.stop_loss is None


def test_fallback_stop_without_atr_is_percent_of_price():
    """No-ATR fallback must scale with price, never an absolute pip distance.

    With the old absolute $2 fallback, a 100k asset got a stop 0.002% away and an
    absurd position size. Percent-based: distance == entry * fallback_stop_pct.
    """
    signal = TradeSignal(
        action="buy", symbol="BTCUSD", entry_price=100_000.0, stop_loss=None,
        take_profit=None, timeframe="1h", metadata={},
    )
    sized = _engine(max_notional_per_trade=0.2).calculate_position_size(
        signal=signal, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0
    )

    expected_distance = 100_000.0 * 0.02
    assert sized.resolved_stop_loss == pytest.approx(100_000.0 - expected_distance)
    assert signal.stop_loss is None
    # risk_amount (1% of 10k) = 100; the explicit 20% notional cap
    # (2000 / 100k entry) binds at 0.02 units — far below the uncapped 0.05,
    # not hundreds of BTC.
    assert sized.position_size == pytest.approx(0.02)
    assert sized.decision.metadata["capped_by_notional"] is True


def test_unknown_deployment_status_is_fail_closed():
    """Kills mutant: unknown status normalized to ACTIVE (trading a corrupt row)."""
    from live_runner.daemon import _normalize_deployment_status

    assert _normalize_deployment_status("ACTIVE") == "ACTIVE"
    assert _normalize_deployment_status("paused") == "PAUSED"
    assert _normalize_deployment_status("DISABLED") == "UNKNOWN"
    assert _normalize_deployment_status("") == "UNKNOWN"
    assert _normalize_deployment_status(None) == "UNKNOWN"


# ── Live submission guards ─────────────────────────────────────────────────────


@dataclass
class _PositionsAdapter(BaseLiveAdapter):

    async def disconnect(self) -> None:
        return None
    positions: list[dict[str, Any]] = field(default_factory=list)
    submitted_signal: LiveSignal | None = None
    submitted_qty: float | None = None
    # The broker's working-order id set (broker ids and client order ids):
    # #562 counts a persisted unfilled entry against the caps only while the
    # broker still works it.
    working: set[str] = field(default_factory=set)
    # A double has to prove it is a demo account (`_adapter_is_demo`); without
    # the flag it is real money and the promotion gate (#165) refuses entries.
    demo: bool = True

    async def connect(self) -> None:
        return None

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        self.submitted_signal = signal
        self.submitted_qty = qty
        return "order-1"

    async def listen_executions(self) -> None:
        return None

    async def get_balance(self) -> tuple[float, float]:
        return 100_000.0, 100_000.0

    async def get_positions(self) -> list[dict[str, Any]]:
        return list(self.positions)

    async def working_order_ids(self) -> set[str]:
        return set(self.working)

    async def get_used_margin(self) -> float | None:
        return 0.0

    async def get_pip_value(self, symbol):
        # #146: a USD-quoted share in a USD account moves 1.0 per 1.0.
        from live_runner.base_adapter import LivePipValue

        return LivePipValue(
            value=1.0, units_per_qty=1.0, conversion_rate=1.0,
            quote_asset="USD", account_asset="USD", source="test",
        )

    async def get_quote(self, symbol: str) -> LiveQuote:
        # #125 entry-deviation gate: every entry in this module is at 100, so
        # a quote there passes; the gate itself is pinned in
        # tests/test_live_sizing_single_resolver.py.
        return LiveQuote(bid=100.0, ask=100.0, timestamp=datetime.now(timezone.utc), source="test")


class _NoPositionsAdapter(FakeLiveAdapter):
    """Adapter whose broker does not expose open positions (B-10 seam default).

    The capability contract declares ``get_positions`` on
    ``BaseLiveAdapter``; an adapter that cannot report open positions inherits
    the base default, which ``adapter_implements`` reads as unsupported. An
    override that raises ``NotImplementedError`` is a contract violation and
    propagates instead of reading as "unsupported".
    """


def _deployment(**settings: Any) -> LiveDeploymentConfig:
    return LiveDeploymentConfig(
        id=str(uuid4()),
        strategy_name="demo",
        account_id="acc-1",
        symbols=["EURUSD"],
        timeframe="1h",
        status="ACTIVE",
        signal_source="internal",
        signal_config={},
        settings={"max_risk_per_trade": 0.01, "max_total_exposure": 0.05, **settings},
    )


def _live_signal(deployment: LiveDeploymentConfig) -> LiveSignal:
    return LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 95.0, "take_profit": 110.0},
    )


def test_submit_order_with_risk_blocks_when_broker_positions_fill_max_positions():
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    deployment = _deployment(max_positions=2)
    adapter = _PositionsAdapter(
        positions=[
            {"symbol": "AAPL", "qty": 10.0},
            {"symbol": "MSFT", "qty": 5.0},
        ]
    )

    # #422: the account-wide cap names itself (scope/count/limit).
    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert adapter.submitted_signal is None


def test_submit_order_with_risk_blocks_when_broker_exposure_consumes_cap():
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment(max_total_exposure=0.02, max_positions=10)
    adapter = _PositionsAdapter(
        positions=[
            {"symbol": "AAPL", "qty": 10.0},
            {"symbol": "MSFT", "qty": 5.0},
        ]
    )

    with pytest.raises(ValueError, match="zero-size"):
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is None


def test_submit_order_with_risk_sizes_normally_when_flat():
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])

    asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is not None
    assert adapter.submitted_signal.metadata["qty"] == pytest.approx(200.0)
    # Trusted quantity channel: the sized qty is handed to the adapter
    # explicitly, so the broker request cannot be driven by payload state.


def test_submit_order_with_risk_fails_closed_without_resolved_stop(monkeypatch):
    """A position sized against a computed stop must not open naked at the broker.

    The risk engine resolves a fallback stop (ATR/percent) when the signal carries
    none. The fail-closed guard fires when sizing produced no resolvable stop/TP —
    simulated here by a sizing regression — so a future contract change cannot
    silently reopen unbounded positions.
    """
    import live_runner.daemon as daemon_module

    def _sizing_without_stop(signal, deployment, **_kwargs):
        return signal.model_copy(
            update={"metadata": {**signal.metadata, "qty": 1.0, "explicit_qty": 1.0}}
        )

    monkeypatch.setattr(
        daemon_module, "size_live_signal_for_submission", _sizing_without_stop
    )
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])
    sized_signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={},
    )

    submit = submit_order_with_risk(adapter, deployment, sized_signal)
    with pytest.raises(ValueError, match="stop loss"):
        asyncio.run(submit)

    assert adapter.submitted_signal is None


def test_submit_order_with_risk_does_not_let_incoming_qty_override_sizing():
    """A self-declared qty in the signal metadata must not bypass the risk
    sizing: the sized qty/explicit_qty win, unrelated keys are preserved."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])

    asyncio.run(
        submit_order_with_risk(
            adapter,
            deployment,
            _live_signal(deployment).model_copy(
                update={
                    "metadata": {
                        "qty": 999_999.0,
                        "note": "hello",
                        "stop_loss": 95.0,
                        "take_profit": 110.0,
                    }
                }
            ),
        )
    )

    submitted = adapter.submitted_signal
    assert submitted is not None
    assert submitted.metadata["qty"] == pytest.approx(200.0)
    assert submitted.metadata["explicit_qty"] == pytest.approx(200.0)
    assert submitted.metadata["note"] == "hello"
    assert submitted.metadata["stop_loss"] == pytest.approx(95.0)
    assert submitted.metadata["take_profit"] == pytest.approx(110.0)


def test_submit_order_with_risk_resolves_stop_for_stopless_signals():
    """A stopless signal is sized on the engine's fallback stop; the TP must
    be explicit (C1: no invented 1:1 bracket) and the sized qty is binding."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"take_profit": 110.0},
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, signal, pip_value=1.0))

    assert adapter.submitted_signal is not None
    metadata = adapter.submitted_signal.metadata
    # Sizing: risk budget 1000 (1% of 100k) / distance 2 = 500; the default
    # 100% notional cap (100000 / entry 100 = 1000) does not bind.
    assert metadata["qty"] == pytest.approx(500.0)
    assert metadata["stop_loss"] == pytest.approx(98.0)
    assert metadata["take_profit"] == pytest.approx(110.0)
    assert adapter.submitted_qty == pytest.approx(500.0)


def test_submit_order_with_risk_fails_closed_without_take_profit():
    """C1 (owner decision): a missing TP fails — no invented bracket."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={},
    )

    with pytest.raises(ValueError, match="take profit"):
        asyncio.run(submit_order_with_risk(adapter, deployment, signal, pip_value=1.0))

    assert adapter.submitted_signal is None


def test_submit_order_with_risk_forwards_sl_tp_to_broker_metadata():
    """The broker adapter must receive the computed SL/TP, not just the risk stats."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])

    asyncio.run(
        submit_order_with_risk(
            adapter,
            deployment,
            _live_signal(deployment),
            pip_value=1.0,
        )
    )

    assert adapter.submitted_signal is not None
    assert adapter.submitted_signal.metadata["stop_loss"] == pytest.approx(95.0)
    assert adapter.submitted_signal.metadata["take_profit"] == pytest.approx(110.0)


def test_alpaca_submit_order_blocks_non_positive_quantity(monkeypatch):
    """C1/B2: qty is binding and finite — missing, non-positive and NaN
    quantities never reach the broker (no default-config sizing)."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: None)

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "entry_price": 100.0,
            "stop_loss": 95.0,
        },
    )

    with pytest.raises(ValueError, match="explicit risk-sized qty"):
        asyncio.run(adapter.submit_order(signal))
    for invalid_qty in (0.0, -1.0, float("nan"), float("inf"), False, "not-a-number"):
        with pytest.raises(ValueError, match="finite and positive"):
            asyncio.run(adapter.submit_order(signal, qty=invalid_qty))
    assert client.submissions == []


def test_alpaca_extended_hours_entries_fail_closed():
    """The broker rejects bracket orders with extended_hours enabled ("bracket
    order has non-zero extended_hours value", HTTP 422), and dropping the
    SL/TP to work around it would open an unbounded position. Extended-hours
    entries must therefore fail closed at the request builder."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)

    def _fail_request_cls(**_kwargs):
        pytest.fail("no broker request may be constructed for extended-hours entries")

    base_kwargs = dict(
        qty=1.0,
        order_side=OrderSide,
        time_in_force=TimeInForce,
        market_request_cls=_fail_request_cls,
        client_order_id="cid-eh",
    )
    with_limit = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 1.0,
            "extended_hours": True,
            "limit_price": 101.5,
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )

    builder = adapter._build_order_request
    with pytest.raises(ValueError, match="extended_hours"):
        builder(with_limit, **base_kwargs)


def test_alpaca_regular_market_orders_carry_bracket_legs(monkeypatch):
    """Regular-session signals always build market orders with extended_hours
    disabled and the mandatory bracket legs attached."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    order_side = OrderSide
    time_in_force = TimeInForce

    def _market_request_cls(**kwargs):
        return ("market", kwargs)

    def _build(signal, client_order_id):
        return adapter._build_order_request(
            signal,
            qty=2.0,
            order_side=order_side,
            time_in_force=time_in_force,
            market_request_cls=_market_request_cls,
            client_order_id=client_order_id,
        )

    regular = LiveSignal(
        deployment_id="dep-1",
        symbol="MSFT",
        action="sell",
        theoretical_price=300.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 2.0, "stop_loss": 310.0, "take_profit": 280.0},
    )
    market_kind, market_kwargs = _build(regular, "cid-regular")
    assert market_kind == "market"
    assert market_kwargs["symbol"] == "MSFT"
    assert market_kwargs["qty"] == 2.0
    assert market_kwargs["side"] == "sell"
    assert market_kwargs["time_in_force"] == "gtc"
    assert market_kwargs["extended_hours"] is False
    assert market_kwargs["client_order_id"] == "cid-regular"
    assert market_kwargs["order_class"] is module.OrderClass.BRACKET


def test_alpaca_discord_redelivery_submits_once_with_canonical_signal_id(monkeypatch):
    """A Discord redelivery resolves to the canonical signal AND the broker
    order it already produced: exactly one ``submit_order`` reaches the
    broker (under the canonical id), and the redelivery's submit returns the
    same broker order id via recovery instead of raising on the duplicate."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    canonical_signal_id = str(uuid4())
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    save_results = iter(
        [(canonical_signal_id, True), (canonical_signal_id, False)]
    )
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: next(save_results))
    persisted_order_ids: list[tuple[str, str]] = []
    persisted_stamps: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, *, submitted_at=None, acknowledged_at=None: (
            persisted_order_ids.append((sid, oid))
            or persisted_stamps.append((submitted_at, acknowledged_at))
            or True
        ),
    )

    first = LiveSignal(
        id=UUID(canonical_signal_id),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0,
            "discord_message_id": "discord-123",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )
    redelivery = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0, "discord_message_id": "discord-123",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )

    broker_order_id = asyncio.run(adapter.submit_order(first, qty=1.0))
    # The redelivery resolves to the SAME broker order: the ledger says the
    # canonical signal exists, and the broker's book still holds the order it
    # accepted under that client order id, so recovery returns it instead of
    # submitting a duplicate.
    assert asyncio.run(adapter.submit_order(redelivery, qty=1.0)) == broker_order_id

    assert len(client.submissions) == 1
    assert client.submissions[0].client_order_id == canonical_signal_id
    assert broker_order_id == client.submissions[0].id
    assert persisted_order_ids == [
        (canonical_signal_id, client.submissions[0].id),
        (canonical_signal_id, client.submissions[0].id),
    ]
    assert isinstance(persisted_stamps[0][0], datetime)
    assert isinstance(persisted_stamps[0][1], datetime), (
        "submit/ack stamps must be real datetimes, not swallowed kwargs"
    )


def _discord_redelivery_signals(canonical_signal_id: str) -> tuple[LiveSignal, LiveSignal]:
    first = LiveSignal(
        id=UUID(canonical_signal_id),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0,
            "discord_message_id": "discord-123",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )
    redelivery = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0, "discord_message_id": "discord-123",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )
    return first, redelivery


def _discord_redelivery_adapter(monkeypatch, canonical_signal_id: str):
    """Adapter + fake client wired so the first submit books and every
    redelivery resolves to the same canonical signal id."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    save_results = iter(
        [(canonical_signal_id, True), (canonical_signal_id, False)]
    )
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: next(save_results))
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, **_kwargs: True,
    )
    return adapter, client


def test_alpaca_redelivery_fails_closed_when_broker_recovery_fails(monkeypatch):
    """Canonical signal exists but the broker lookup itself fails: the adapter
    must refuse rather than risk a duplicate live order."""
    canonical_signal_id = str(uuid4())
    adapter, client = _discord_redelivery_adapter(monkeypatch, canonical_signal_id)
    first, redelivery = _discord_redelivery_signals(canonical_signal_id)

    assert asyncio.run(adapter.submit_order(first, qty=1.0))
    # The redelivery asks a client whose book never saw the order: the
    # client-id lookup misses and recovery must fail closed.
    empty_client = FakeAlpacaTradingClient()
    adapter._trading_client = empty_client

    redelivery_submit = adapter.submit_order(redelivery, qty=1.0)
    with pytest.raises(RuntimeError, match="broker recovery failed"):
        asyncio.run(redelivery_submit)

    assert len(client.submissions) == 1
    assert client.submissions[0].client_order_id == canonical_signal_id
    assert empty_client.submissions == []
    assert empty_client.order_by_client_id_calls == [canonical_signal_id]


def test_alpaca_redelivery_fails_closed_when_recovered_order_has_no_id(monkeypatch):
    """A broker answer without a usable order id pins the 'without a
    recoverable broker order id' refusal branch."""
    canonical_signal_id = str(uuid4())
    adapter, _client = _discord_redelivery_adapter(monkeypatch, canonical_signal_id)
    first, redelivery = _discord_redelivery_signals(canonical_signal_id)

    assert asyncio.run(adapter.submit_order(first, qty=1.0))
    adapter._trading_client = FakeAlpacaTradingClient()
    monkeypatch.setattr(
        adapter._trading_client,
        "get_order_by_client_id",
        lambda _cid: SimpleNamespace(id=None),
    )

    redelivery_submit = adapter.submit_order(redelivery, qty=1.0)
    with pytest.raises(RuntimeError, match="without a recoverable broker order id"):
        asyncio.run(redelivery_submit)

    assert adapter._trading_client.submissions == []


def test_alpaca_redelivery_recovers_accepted_order_without_resubmitting(monkeypatch):
    """A timeout after broker acceptance must recover by canonical client order id."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    canonical_signal_id = str(uuid4())
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0, "discord_message_id": "discord-timeout",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )
    accepted_order = FakeAlpacaOrder(
        id=_alpaca_order_id("accepted-before-timeout"),
        client_order_id=canonical_signal_id,
        symbol="AAPL",
        side=OrderSide.BUY,
        qty=1.0,
        order_type=OrderType.MARKET,
        status=OrderStatus.ACCEPTED,
        submitted_at=datetime.now(timezone.utc),
    )
    client = FakeAlpacaTradingClient(orders=[accepted_order])
    adapter._trading_client = client
    monkeypatch.setattr(
        module, "save_live_signal", lambda _signal: (canonical_signal_id, False)
    )
    persisted_order_ids: list[tuple[str, str]] = []
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, *, submitted_at=None, acknowledged_at=None: (
            persisted_order_ids.append((sid, oid)) or True
        ),
    )

    assert asyncio.run(adapter.submit_order(signal, qty=1.0)) == accepted_order.id
    assert client.order_by_client_id_calls == [canonical_signal_id]
    assert client.submissions == []
    assert persisted_order_ids == [
        (canonical_signal_id, accepted_order.id)
    ]


def test_alpaca_redelivery_uses_persisted_order_id_without_broker_call(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    canonical_signal_id = str(uuid4())
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 2, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0, "discord_message_id": "discord-persisted",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )

    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    monkeypatch.setattr(
        module, "save_live_signal", lambda _signal: (canonical_signal_id, False)
    )
    monkeypatch.setattr(
        module,
        "get_live_signal_broker_order_id",
        lambda signal_id: _alpaca_order_id("already-persisted")
        if signal_id == canonical_signal_id
        else None,
    )

    assert asyncio.run(adapter.submit_order(signal, qty=1.0)) == _alpaca_order_id(
        "already-persisted"
    )
    assert client.order_by_client_id_calls == []
    assert client.submissions == []


def test_alpaca_rejects_invalid_persisted_order_id_on_redelivery(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: (str(uuid4()), False))
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "0")

    with pytest.raises(RuntimeError, match="persisted broker order id is invalid"):
        asyncio.run(
            adapter.submit_order(
                LiveSignal(
                    deployment_id="dep-1",
                    symbol="AAPL",
                    action="buy",
                    theoretical_price=100.0,
                    timestamp=datetime.now(timezone.utc),
                    metadata={"stop_loss": 95.0, "take_profit": 110.0},
                ),
                qty=1.0,
            )
        )
    assert client.order_by_client_id_calls == []
    assert client.submissions == []


def test_alpaca_broker_order_id_persistence_failure_is_not_success(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    canonical_signal_id = str(uuid4())
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={
            "qty": 1.0,
            "discord_message_id": "discord-456",
            "stop_loss": 95.0,
            "take_profit": 110.0,
        },
    )
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    monkeypatch.setattr(
        module, "save_live_signal", lambda _signal: (canonical_signal_id, True)
    )
    persistence_calls: list[tuple[str, str]] = []

    def _fail_persistence(
        signal_id: str,
        broker_order_id: str,
        *,
        submitted_at: datetime | None = None,
        acknowledged_at: datetime | None = None,
    ) -> bool:
        assert signal_id == canonical_signal_id, (
            "Alpaca broker order id was persisted against the noncanonical signal row"
        )
        persistence_calls.append((signal_id, broker_order_id))
        return False

    monkeypatch.setattr(module, "set_live_signal_broker_order_id", _fail_persistence)

    with pytest.raises(RuntimeError, match="Failed to persist Alpaca broker order id"):
        asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert len(client.submissions) == 1
    assert persistence_calls == [(canonical_signal_id, client.submissions[0].id)]






@pytest.mark.parametrize(
    "broker_order_id", [None, "", "   ", "None", 0, -1, "-2.5", "not-a-uuid"]
)
def test_alpaca_rejects_missing_or_nonpositive_order_id(monkeypatch, broker_order_id) -> None:
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    client = FakeAlpacaTradingClient()
    # The broker hands back whatever id it likes; the fake's id sequence is
    # scripted to the unusable value under test.
    client._next_order_id = lambda: broker_order_id
    adapter._trading_client = client
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 95.0, "take_profit": 110.0},
    )
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: (str(uuid4()), True))
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda *_args: pytest.fail("invalid broker order id must not be persisted"),
    )

    with pytest.raises(RuntimeError, match="valid positive broker order id"):
        asyncio.run(adapter.submit_order(signal, qty=1.0))


def test_ctrader_volume_rejects_missing_and_below_minimum_qty():
    """Volume floor must not silently override risk sizing; no default size."""
    _module, adapter = _make_ctrader_adapter()

    def _signal(metadata: dict[str, Any]) -> LiveSignal:
        return LiveSignal(
            deployment_id="dep-1",
            symbol="EURUSD",
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime.now(timezone.utc),
            metadata=metadata,
        )

    empty = _signal({})
    with pytest.raises(ValueError, match="no positive quantity"):
        adapter._resolve_order_volume(empty)
    with pytest.raises(ValueError, match="below the broker minimum"):
        adapter._resolve_order_volume(_signal({"qty": 0.07}))
    assert adapter._resolve_order_volume(_signal({"qty": 5.0})) == 5000


# ── B-6: an exit-only close never sums or guesses across positions ───────────
#
# Since #121 every exit-only SELL closes the deployment's own ledger quantity
# (``live_runner.exit_signals.resolve_exit_order``), capped at the broker
# position. These pin the broker-book guards that sizing still applies.


def _patch_exit_ledger(monkeypatch, deployment: LiveDeploymentConfig, qty: float) -> None:
    """Ledgers without a database: this deployment holds ``qty``, nobody else
    on the account holds anything, and no earlier exit is still pending."""
    import live_runner.daemon as daemon

    deployment_id = str(deployment.id)
    monkeypatch.setattr(
        daemon,
        "get_account_net_filled_qty_by_deployment",
        lambda _account_id, _symbol: {deployment_id: qty},
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda _deployment_id, _symbol: [],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_account_unfilled_exit_orders",
        lambda _account_id, _symbol, **_kwargs: [],
        raising=False,
    )


def _exit_only_sell(deployment_id: str = "dep-1", **metadata: Any) -> LiveSignal:
    return LiveSignal(
        deployment_id=deployment_id,
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, **metadata},
    )


def _prepare_exit_only(monkeypatch, positions, *, ledger_qty: float, **metadata: Any):
    from live_runner.daemon import prepare_order_with_risk

    class _Adapter(FakeLiveAdapter):
        async def get_positions(self):
            return list(positions)

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, ledger_qty)
    signal = _exit_only_sell(str(deployment.id), **metadata)
    return asyncio.run(prepare_order_with_risk(_Adapter(), deployment, signal))


def test_exit_only_rejects_multiple_matching_positions(monkeypatch):
    positions = [
        {"symbol": "EURUSD", "qty": 2.0},
        {"symbol": "eurusd", "qty": 3.5},
    ]

    with pytest.raises(ValueError, match="2 broker positions"):
        _prepare_exit_only(monkeypatch, positions, ledger_qty=2.0)


def test_exit_only_preserves_single_short_position(monkeypatch):
    prepared, qty = _prepare_exit_only(
        monkeypatch, [{"symbol": "EURUSD", "qty": -0.5}], ledger_qty=-0.5
    )

    assert qty == pytest.approx(0.5)
    assert prepared.action == "buy"


def test_exit_only_rejects_mixed_books(monkeypatch):
    with pytest.raises(ValueError, match="2 broker positions"):
        _prepare_exit_only(
            monkeypatch,
            [{"symbol": "EURUSD", "qty": 2.0}, {"symbol": "EURUSD", "qty": -1.0}],
            ledger_qty=2.0,
        )


def test_exit_only_metadata_restamps_action_for_short_book(monkeypatch):
    prepared, _qty = _prepare_exit_only(
        monkeypatch, [{"symbol": "EURUSD", "qty": -2.0}], ledger_qty=-2.0
    )

    assert prepared.metadata["explicit_qty"] == pytest.approx(2.0)
    assert prepared.metadata["risk_sizing_mode"] == "exit_only"
    assert prepared.metadata["action"] == "buy"
    assert prepared.metadata["signal_action"] == "sell"
    assert prepared.action == "buy"


def test_exit_only_metadata_drops_a_forged_reprotection_marker(monkeypatch):
    """#145: ``exit_reprotection`` is adapter-owned crash-recovery state. A
    producer payload carrying it must not survive to persistence - only the
    adapter may stamp it after it released the broker-side protection itself."""
    prepared, _qty = _prepare_exit_only(
        monkeypatch,
        [{"symbol": "EURUSD", "qty": 2.0}],
        ledger_qty=2.0,
        exit_reprotection={"side": "sell", "stop_price": 1.0},
    )

    assert "exit_reprotection" not in prepared.metadata


def test_exit_only_metadata_rejects_multiple_positions(monkeypatch):
    with pytest.raises(ValueError, match="2 broker positions"):
        _prepare_exit_only(
            monkeypatch,
            [
                {"symbol": "EURUSD", "qty": 1.0, "position_id": 10},
                {"symbol": "EURUSD", "qty": 2.0, "position_id": 11},
            ],
            ledger_qty=1.0,
        )


def test_exit_only_rejects_unparseable_rows(monkeypatch):
    with pytest.raises(ValueError, match="invalid broker position quantity"):
        _prepare_exit_only(
            monkeypatch, [{"symbol": "EURUSD", "qty": "not-a-number"}], ledger_qty=1.0
        )


def test_exit_only_without_a_matching_position_closes_nothing(monkeypatch):
    from live_runner.exit_signals import NothingToExitError

    with pytest.raises(NothingToExitError):
        _prepare_exit_only(monkeypatch, [{"symbol": "AAPL", "qty": 10.0}], ledger_qty=1.0)


# ── #382: per-lot exits (``exit_target_signal_id``) ──────────────────────────


def _lot(signal_id: str, *, action: str = "buy", qty: float = 1.0) -> dict[str, Any]:
    return {
        "signal_id": signal_id,
        "symbol": "EURUSD",
        "action": action,
        "qty": qty,
        "timestamp": None,
        "broker_order_id": "",
    }


def _prepare_targeted_exit(
    monkeypatch,
    positions,
    *,
    ledger_qty: float,
    lots: list[dict[str, Any]],
    target: str = "entry-1",
    pending_exits: list[dict[str, Any]] | None = None,
    working_ids: set[str] | None = None,
    resolved_position_id: int | None = None,
):
    """``prepare_order_with_risk`` for an exit naming one entry lot (#382)."""
    import live_runner.daemon as daemon
    from live_runner.daemon import prepare_order_with_risk

    class _Adapter(FakeLiveAdapter):
        async def get_positions(self):
            return list(positions)

        async def working_order_ids(self):
            return set(working_ids or set())

        async def resolve_exit_position_target(self, symbol, entry_signal_id):
            return resolved_position_id

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, ledger_qty)
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda d, _s: [
            {**row, "deployment_id": str(d)} for row in (pending_exits or [])
        ],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_open_position_lots",
        lambda _d, _s: list(lots),
        raising=False,
    )
    signal = _exit_only_sell(
        str(deployment.id), exit_target_signal_id=target
    )
    return asyncio.run(prepare_order_with_risk(_Adapter(), deployment, signal))


def test_targeted_exit_sizes_off_the_lot_residual(monkeypatch):
    """#382: a per-lot exit closes the named entry's residual, not the
    deployment's whole net ledger."""
    prepared, qty = _prepare_targeted_exit(
        monkeypatch,
        [{"symbol": "EURUSD", "qty": 5.0}],
        ledger_qty=5.0,
        lots=[_lot("entry-1", qty=2.0), _lot("entry-2", qty=3.0)],
        target="entry-1",
    )

    assert qty == pytest.approx(2.0)
    assert prepared.metadata["exit_target_signal_id"] == "entry-1"
    assert prepared.metadata["exit_ledger_qty"] == pytest.approx(2.0)


@pytest.mark.parametrize("bad_qty", [True, np.bool_(True)])
def test_targeted_exit_refuses_a_boolean_lot_qty(monkeypatch, bad_qty):
    """#601: ``float(True)`` is ``1.0`` — a boolean ledger qty must refuse
    like any other unreadable quantity, not size a 1.0 close. Pins the
    ``is_bool_value`` guard in ``prepare_exit_intent_order``: without it the
    exit silently sizes off ``1.0``."""
    with pytest.raises(ValueError, match="boolean qty"):
        _prepare_targeted_exit(
            monkeypatch,
            [{"symbol": "EURUSD", "qty": 2.0}],
            ledger_qty=2.0,
            lots=[_lot("entry-1", qty=bad_qty)],
            target="entry-1",
        )


def test_targeted_exit_for_a_short_lot_buys_back(monkeypatch):
    prepared, qty = _prepare_targeted_exit(
        monkeypatch,
        [{"symbol": "EURUSD", "qty": -4.0}],
        ledger_qty=-4.0,
        lots=[_lot("entry-1", action="sell", qty=1.5)],
        target="entry-1",
    )

    assert qty == pytest.approx(1.5)
    assert prepared.action == "buy"


def test_targeted_exit_without_an_open_lot_closes_nothing(monkeypatch):
    from live_runner.exit_signals import NothingToExitError

    lots = [_lot("entry-2")]
    with pytest.raises(NothingToExitError, match="no open residual"):
        _prepare_targeted_exit(
            monkeypatch,
            [{"symbol": "EURUSD", "qty": 2.0}],
            ledger_qty=2.0,
            lots=lots,
            target="entry-1",
        )


def test_targeted_exit_pins_the_hedging_position_id(monkeypatch):
    """#382: on a hedging book the close names the position its entry
    opened, so a sibling lot's quantity cannot be taken."""
    prepared, qty = _prepare_targeted_exit(
        monkeypatch,
        [
            {"symbol": "EURUSD", "qty": 2.0, "position_id": 10},
            {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
        ],
        ledger_qty=5.0,
        lots=[_lot("entry-1", qty=2.0), _lot("entry-2", qty=3.0)],
        target="entry-1",
        resolved_position_id=10,
    )

    assert qty == pytest.approx(2.0)
    assert prepared.metadata["position_id"] == 10


def test_targeted_exit_unresolved_on_multi_position_book_fails_closed(monkeypatch):
    """#382: no position resolved for the lot and several broker positions
    exist - the close is ambiguous and refused, never guessed."""

    class _NoResolverAdapter(FakeLiveAdapter):
        async def get_positions(self):
            return [
                {"symbol": "EURUSD", "qty": 2.0, "position_id": 10},
                {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
            ]

        async def working_order_ids(self):
            return set()

    import live_runner.daemon as daemon
    from live_runner.daemon import prepare_order_with_risk

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, 5.0)
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_open_position_lots",
        lambda _d, _s: [_lot("entry-1", qty=2.0)],
        raising=False,
    )
    signal = _exit_only_sell(str(deployment.id), exit_target_signal_id="entry-1")
    coro = prepare_order_with_risk(_NoResolverAdapter(), deployment, signal)

    with pytest.raises(ValueError, match="2 broker positions"):
        asyncio.run(coro)


def _assert_targeted_exit_in_flight(
    monkeypatch,
    *,
    positions: list[dict[str, Any]],
    working_ids: set[str],
    pending_exits: list[dict[str, Any]],
) -> None:
    """Shared #382 rig: ledger/lot patches around a working exit, then the
    targeted exit must be refused as ``ExitInFlightError``."""
    import live_runner.daemon as daemon
    from live_runner.daemon import ExitInFlightError, prepare_order_with_risk

    class _Adapter(FakeLiveAdapter):
        async def get_positions(self):
            return list(positions)

        async def working_order_ids(self):
            return set(working_ids)

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, 5.0)
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda _d, _s: [{**row, "deployment_id": str(_d)} for row in pending_exits],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_account_unfilled_exit_orders",
        lambda _a, _s, **_k: [],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_open_position_lots",
        lambda _d, _s: [_lot("entry-1", qty=2.0)],
        raising=False,
    )
    signal = _exit_only_sell(str(deployment.id), exit_target_signal_id="entry-1")
    coro = prepare_order_with_risk(_Adapter(), deployment, signal)

    with pytest.raises(ExitInFlightError):
        asyncio.run(coro)


def test_targeted_exits_of_different_lots_do_not_block_each_other(monkeypatch):
    """#382: a working exit of lot A must not refuse the exit of lot B -
    they close different positions of the same deployment."""
    pending = [
        {
            "signal_id": "exit-a",
            "broker_order_id": "bo-exit-a",
            "requested_qty": 2.0,
            "filled_qty": 0.0,
            "action": "sell",
            "metadata": {"exit_target_signal_id": "entry-a"},
        }
    ]
    _prepared, qty = _prepare_targeted_exit(
        monkeypatch,
        [{"symbol": "EURUSD", "qty": 5.0}],
        ledger_qty=5.0,
        lots=[_lot("entry-1", qty=2.0)],
        target="entry-1",
        pending_exits=pending,
        working_ids={"bo-exit-a"},
    )

    assert qty == pytest.approx(2.0)


def test_same_lot_exit_still_blocked_while_working(monkeypatch):
    """#382: a second exit naming the SAME lot while the first still works
    is refused - sizing off a ledger without its fills would double-close."""
    _assert_targeted_exit_in_flight(
        monkeypatch,
        positions=[{"symbol": "EURUSD", "qty": 5.0}],
        working_ids={"bo-exit-a"},
        pending_exits=[
            {
                "signal_id": "exit-a",
                "broker_order_id": "bo-exit-a",
                "requested_qty": 2.0,
                "filled_qty": 0.0,
                "action": "sell",
                "metadata": {"exit_target_signal_id": "entry-1"},
            }
        ],
    )


def test_untargeted_pending_exit_blocks_targeted_exit(monkeypatch):
    """#382: an untargeted working exit may close any lot, so it still
    blocks a targeted one of the same deployment."""
    _assert_targeted_exit_in_flight(
        monkeypatch,
        positions=[{"symbol": "EURUSD", "qty": 5.0}],
        working_ids={"bo-exit-x"},
        pending_exits=[
            {
                "signal_id": "exit-x",
                "broker_order_id": "bo-exit-x",
                "requested_qty": 2.0,
                "filled_qty": 0.0,
                "action": "sell",
                "metadata": {},
            }
        ],
    )


# ── #422: on a proven-hedging book an exit is pinned or refused ─────────────


class _HedgedAdapter:
    """Adapter stand-in whose ``account_type`` proves a hedging book."""

    def __init__(
        self,
        positions: list[dict[str, Any]],
        *,
        account_type: str | None = "hedged",
        resolved_position_id: int | None = None,
        working_ids: set[str] | None = None,
    ) -> None:
        self._positions = list(positions)
        self._account_type = account_type
        self._resolved = resolved_position_id
        self._working_ids = set(working_ids or set())

    async def account_type(self) -> str | None:
        return self._account_type

    async def get_positions(self) -> list[dict[str, Any]]:
        return list(self._positions)

    async def working_order_ids(self) -> set[str]:
        return set(self._working_ids)

    async def resolve_exit_position_target(self, symbol, entry_signal_id):
        return self._resolved


def _hedged_reconciliation_flags(monkeypatch) -> list[dict[str, Any]]:
    """Capture ``flag_live_ledger_reconciliation`` writes on the daemon."""
    import live_runner.daemon as daemon

    flags: list[dict[str, Any]] = []
    monkeypatch.setattr(
        daemon,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flags.append(kwargs) or {},
        raising=False,
    )
    return flags


def _unresolved_grace_clock() -> list[float]:
    """Install a manually advanced clock on the daemon's flag grace (#422).

    Returns the mutable ``[now]`` so a test can fast-forward past the
    60 s / 2-observation window between ``prepare_exit_intent_order`` calls.
    Only the clock is patched - the grace keeps the runtime's own
    ``max_gap_seconds`` and the per-observation bound the daemon passes,
    so the cadence-derived gap bound is exercised (#551).
    """
    from live_runner.runtime import current_runtime

    now = [1_000.0]
    current_runtime().unresolved_flag_grace._clock = lambda: now[0]
    return now


def _prepare_hedged_exit_unresolved(
    monkeypatch,
    adapter: _HedgedAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    **kwargs: Any,
):
    """``_prepare_hedged_exit`` expected to refuse with the unresolved error."""
    from live_runner.exit_signals import LotPositionUnresolvedError

    with pytest.raises(LotPositionUnresolvedError):
        _prepare_hedged_exit(monkeypatch, adapter, deployment, signal, **kwargs)


def _lot_position_unresolved_alerts(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and getattr(record, "data", {}).get("alert") == "lot_position_unresolved"
    ]


def _prepare_hedged_exit(
    monkeypatch,
    adapter: _HedgedAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    *,
    ledgers: dict[str, float] | None = None,
    lots: list[dict[str, Any]] | None = None,
    other_exits: list[dict[str, Any]] | None = None,
):
    """``prepare_order_with_risk`` for an exit on a hedging-book adapter."""
    import live_runner.daemon as daemon
    from live_runner.daemon import prepare_order_with_risk

    monkeypatch.setattr(
        daemon,
        "get_account_net_filled_qty_by_deployment",
        lambda _a, _s: dict(ledgers or {}),
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda _d, _s: [],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_account_unfilled_exit_orders",
        lambda _a, _s, **_k: list(other_exits or []),
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_open_position_lots",
        lambda _d, _s: list(lots or []),
        raising=False,
    )
    return asyncio.run(prepare_order_with_risk(adapter, deployment, signal))


def test_hedged_exit_whose_position_vanished_never_takes_a_siblings_row(
    monkeypatch, live_runner_logs
):
    """#422 NEW-1/B1: A's ledger still holds the lot but its broker position is
    gone, and B holds the only position on the symbol. The targeted exit
    resolves to nothing, so it is refused with an ERROR alert and recorded
    as a refused exit - never sized off B's row and never pinned to B's
    ``positionId``. The durable flag waits out the unresolved grace so a
    close still in flight to the ledger cannot halt the account on a
    race-window blip."""
    flags = _hedged_reconciliation_flags(monkeypatch)
    now = _unresolved_grace_clock()
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [{"symbol": "EURUSD", "qty": 3.0, "position_id": 11}],
        resolved_position_id=None,
    )
    signal = _exit_only_sell(deployment_id, exit_target_signal_id="entry-a")

    def attempt() -> None:
        _prepare_hedged_exit_unresolved(
            monkeypatch,
            adapter,
            deployment,
            signal,
            ledgers={deployment_id: 2.0, "dep-b": 3.0},
            lots=[_lot("entry-a", qty=2.0)],
        )

    attempt()

    alerts = _lot_position_unresolved_alerts(live_runner_logs)
    assert len(alerts) == 1
    assert alerts[0].data["target_signal_id"] == "entry-a"
    assert alerts[0].data["deployment_id"] == deployment_id
    # First observation: blocked and alerted, but no durable flag yet.
    assert flags == []

    now[0] += 60.0
    attempt()

    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]
    assert flags[0]["symbol"] == "EURUSD"


def test_hedged_targeted_unresolved_flag_waits_for_a_sustained_condition(
    monkeypatch,
):
    """#422 S2: a second observation inside the grace still writes nothing,
    and an episode that resolves inside the grace restarts counting - the
    flag needs the condition to persist, not merely to recur."""
    flags = _hedged_reconciliation_flags(monkeypatch)
    now = _unresolved_grace_clock()
    deployment = _deployment()
    deployment_id = str(deployment.id)
    positions = [{"symbol": "EURUSD", "qty": 3.0, "position_id": 11}]
    # Lot residual and ledgers agree with the broker row so the resolved
    # mid-episode run exits cleanly without an unrelated mismatch flag.
    lots = [_lot("entry-a", qty=3.0)]
    ledgers = {deployment_id: 3.0}
    signal = _exit_only_sell(deployment_id, exit_target_signal_id="entry-a")

    unresolved = _HedgedAdapter(positions, resolved_position_id=None)
    resolved = _HedgedAdapter(positions, resolved_position_id=11)

    def attempt(adapter: _HedgedAdapter) -> None:
        _prepare_hedged_exit_unresolved(
            monkeypatch, adapter, deployment, signal,
            ledgers=ledgers, lots=lots,
        )

    attempt(unresolved)
    # A second observation 10 s later is still inside the grace.
    now[0] += 10.0
    attempt(unresolved)
    assert flags == []

    # The lot resolves (its position is found again) 20 s later: the episode
    # ends, so the next unresolved run must earn the whole grace anew.
    now[0] += 20.0
    _prepare_hedged_exit(
        monkeypatch, resolved, deployment, signal,
        ledgers=ledgers, lots=lots,
    )
    now[0] += 30.0
    attempt(unresolved)
    assert flags == []

    now[0] += 60.0
    attempt(unresolved)
    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]


def _targeted_unresolved_refusal_rig(
    monkeypatch, *, timeframe: str = "1h", signal_config: dict | None = None
) -> tuple[list[dict[str, Any]], list[float], Any, LiveDeploymentConfig]:
    """Shared rig for the targeted-unresolved grace tests (#422/#551):
    captured flags, the grace clock, an ``attempt`` callable that runs one
    refused ``prepare_exit_intent_order`` for entry-a on EURUSD, and the
    deployment."""
    flags = _hedged_reconciliation_flags(monkeypatch)
    now = _unresolved_grace_clock()
    deployment = _deployment()
    updates: dict[str, Any] = {}
    if timeframe != "1h":
        updates["timeframe"] = timeframe
    if signal_config is not None:
        updates["signal_config"] = signal_config
    if updates:
        deployment = deployment.model_copy(update=updates)
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [{"symbol": "EURUSD", "qty": 3.0, "position_id": 11}],
        resolved_position_id=None,
    )
    signal = _exit_only_sell(deployment_id, exit_target_signal_id="entry-a")
    ledgers = {deployment_id: 2.0}
    lots = [_lot("entry-a", qty=2.0)]

    def attempt() -> None:
        _prepare_hedged_exit_unresolved(
            monkeypatch,
            adapter,
            deployment,
            signal,
            ledgers=ledgers,
            lots=lots,
        )

    return flags, now, attempt, deployment


def test_hedged_targeted_unresolved_flags_despite_per_bar_gap(
    monkeypatch, live_runner_logs
):
    """#422 review: the daemon observes the refusal once per bar, so on any
    timeframe above M1 consecutive observations are minutes apart. The
    grace must not treat that gap as a new episode: the 2nd refused bar
    ≥60 s after the first writes exactly one ``lot_position_unresolved``
    flag."""
    flags, now, attempt, _deployment_config = _targeted_unresolved_refusal_rig(
        monkeypatch
    )

    attempt()
    assert flags == []

    # An M15 bar later: far beyond min_seconds, but the episode continues.
    now[0] += 900.0
    attempt()

    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]
    assert len(_lot_position_unresolved_alerts(live_runner_logs)) == 2


def test_hedged_targeted_unresolved_flags_across_a_weekly_bar_gap(
    monkeypatch, live_runner_logs
):
    """#551: the gap bound is cadence-aware - a ``1w`` deployment's refused
    bars are ~7 days apart, far beyond any flat day-scale bound, and must
    still count as one episode: the 2nd refused bar writes the flag."""
    flags, now, attempt, _deployment_config = _targeted_unresolved_refusal_rig(
        monkeypatch, timeframe="1w"
    )

    attempt()
    assert flags == []

    # One weekly bar plus slack: inside the deployment's own bound, so the
    # episode continues and the flag lands.
    now[0] += 8 * 24 * 60 * 60
    attempt()

    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]


def test_hedged_targeted_unresolved_stale_refusal_restarts_the_grace(
    monkeypatch, live_runner_logs
):
    """#551: the daemon's grace bounds the gap between observations by the
    deployment's own cadence. A refusal stale by more than that - e.g. the
    lot unresolved, then dark across a long broker read outage, then
    unresolved again - is a new episode, not a continuation: the next
    refusal blocks and alerts but writes no flag until the condition
    persists for another full window."""
    import live_runner.daemon as daemon_mod

    flags, now, attempt, deployment = _targeted_unresolved_refusal_rig(
        monkeypatch
    )
    gap_bound = daemon_mod._lot_unresolved_gap_bound_seconds(deployment)

    attempt()
    assert flags == []

    # A refusal beyond the deployment's gap bound is a new episode:
    # blocked and alerted, but no durable flag on this observation.
    now[0] += gap_bound + 1.0
    attempt()
    assert flags == []

    # The restarted episode earns the flag after 60 s of consecutive
    # refused bars.
    now[0] += 60.0
    attempt()
    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]


def test_hedged_targeted_unresolved_flags_across_a_market_closure_gap(
    monkeypatch, live_runner_logs
):
    """#551: the market-closure margin must actually cover a weekend - on a
    1h deployment refused bars ~3 days apart (Friday to Monday) still
    count as one episode, so the flag lands on the Monday refusal."""
    flags, now, attempt, _deployment_config = _targeted_unresolved_refusal_rig(
        monkeypatch
    )

    attempt()
    assert flags == []

    now[0] += 3 * 24 * 60 * 60
    attempt()

    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]


def test_daemon_unresolved_grace_fallback_restarts_a_stale_gap():
    """#551: the runtime grace's instance bound - the market-closure margin
    - is the fallback for any ``observe`` call that omits the
    per-observation override. A gap beyond it restarts the episode even
    with no override passed, so a stale first observation cannot pair
    with a fresh one."""
    from live_runner.runtime import (
        LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS,
        current_runtime,
    )

    grace = current_runtime().unresolved_flag_grace
    now = _unresolved_grace_clock()
    key = ("acct", "EURUSD", "dep", "sig")

    assert grace.observe(key) is False

    now[0] += LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS + 1.0
    # Beyond the fallback this observation is a first pass again, not a
    # flag-eligible continuation.
    assert grace.observe(key) is False

    now[0] += 60.0
    assert grace.observe(key) is True


def test_lot_unresolved_gap_bound_is_finite_for_every_execution_timeframe():
    """#551: the daemon's per-observation gap bound must never collapse to
    the instance fallback for a recognised execution timeframe - every
    label in ``VALID_TIMEFRAMES`` yields a finite bound - while a
    store-only label like ``mn1`` (unknown cadence) disables the reset
    entirely."""
    import math

    from live_runner.daemon import _lot_unresolved_gap_bound_seconds
    from live_runner.runtime import LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS
    from shared.models import VALID_TIMEFRAMES

    deployment = _deployment()
    for timeframe in VALID_TIMEFRAMES:
        bound = _lot_unresolved_gap_bound_seconds(
            deployment.model_copy(update={"timeframe": timeframe})
        )
        assert math.isfinite(bound), timeframe
        assert bound >= LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS, timeframe

    assert _lot_unresolved_gap_bound_seconds(
        deployment.model_copy(update={"timeframe": "mn1"})
    ) == float("inf")


def test_hedged_targeted_unresolved_unknown_cadence_never_resets(
    monkeypatch, live_runner_logs
):
    """#551: a deployment whose signal timeframe has no fixed bar length
    (``mn1`` is a store timeframe but not an execution one) has an unknown
    observation cadence that could exceed any flat bound, so the gap check
    is disabled for it rather than narrowed below its spacing: refused
    bars weeks apart still count as one episode and the flag lands."""
    flags, now, attempt, _deployment_config = _targeted_unresolved_refusal_rig(
        monkeypatch, signal_config={"timeframe": "mn1"}
    )

    attempt()
    assert flags == []

    now[0] += 20 * 24 * 60 * 60
    attempt()

    assert [flag["cause"] for flag in flags] == ["lot_position_unresolved"]


def test_hedged_untargeted_exit_never_falls_back_to_the_single_symbol_row(
    monkeypatch, live_runner_logs
):
    """#422 NEW-1/S1: an untargeted exit on a hedging book cannot prove which
    position is its own - with no single open lot to self-target it is
    refused with an ERROR alert but writes NO durable flag: "unproven" is
    not "proven mismatched"."""
    flags = _hedged_reconciliation_flags(monkeypatch)
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [{"symbol": "EURUSD", "qty": 3.0, "position_id": 11}]
    )
    signal = _exit_only_sell(deployment_id)
    ledgers = {deployment_id: 2.0, "dep-b": 3.0}

    # Repeated observations still never flag: the untargeted refusal is
    # "unproven", not "proven mismatched".
    for _ in range(2):
        _prepare_hedged_exit_unresolved(
            monkeypatch, adapter, deployment, signal, ledgers=ledgers
        )

    alerts = _lot_position_unresolved_alerts(live_runner_logs)
    assert len(alerts) == 2
    assert all(alert.data["target_signal_id"] is None for alert in alerts)
    assert flags == []


def test_hedged_untargeted_exit_self_targets_the_single_open_lot(monkeypatch):
    """#422 S1: an untargeted exit on a hedging book whose deployment has
    exactly one open lot is pinned by the daemon itself - the same target
    the runner would have stamped - so the common lone-lot case does not
    depend on the runner's lot read."""
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [{"symbol": "EURUSD", "qty": 2.0, "position_id": 10}],
        resolved_position_id=10,
    )
    signal = _exit_only_sell(deployment_id)
    lots = [_lot("entry-a", qty=2.0)]

    prepared, qty = _prepare_hedged_exit(
        monkeypatch,
        adapter,
        deployment,
        signal,
        ledgers={deployment_id: 2.0},
        lots=lots,
    )

    assert qty == pytest.approx(2.0)
    assert prepared.action == "sell"
    assert prepared.metadata["position_id"] == 10
    assert prepared.metadata["exit_target_signal_id"] == "entry-a"


def test_hedged_untargeted_exit_with_two_open_lots_is_refused(
    monkeypatch, live_runner_logs
):
    """#422 S1: two open lots mean the daemon cannot pick the exit's own
    position - the untargeted exit is refused with the ERROR alert and no
    durable flag."""
    flags = _hedged_reconciliation_flags(monkeypatch)
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [
            {"symbol": "EURUSD", "qty": 2.0, "position_id": 10},
            {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
        ]
    )
    signal = _exit_only_sell(deployment_id)

    _prepare_hedged_exit_unresolved(
        monkeypatch,
        adapter,
        deployment,
        signal,
        ledgers={deployment_id: 5.0},
        lots=[_lot("entry-a", qty=2.0), _lot("entry-b", qty=3.0)],
    )

    alerts = _lot_position_unresolved_alerts(live_runner_logs)
    assert len(alerts) == 1
    # The exit stayed untargeted: the daemon must not have self-targeted a
    # lot out of the two open ones (a ``len(probe) >= 1`` mutant would).
    assert alerts[0].data["target_signal_id"] is None
    assert flags == []


def test_hedged_exit_with_unreadable_ledger_qty_fails_closed(
    monkeypatch, live_runner_logs
):
    """#422 review: a NaN ledger quantity is not "flat" - ``abs(nan) > eps``
    is False, so without the isfinite guard the exit would be silently
    ignored while the ledger may still claim a lot. It must refuse with
    the ERROR alert like any other unresolved hedged exit."""
    flags = _hedged_reconciliation_flags(monkeypatch)
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [{"symbol": "EURUSD", "qty": 3.0, "position_id": 11}]
    )
    signal = _exit_only_sell(deployment_id)

    _prepare_hedged_exit_unresolved(
        monkeypatch,
        adapter,
        deployment,
        signal,
        ledgers={deployment_id: float("nan"), "dep-b": 3.0},
    )

    assert len(_lot_position_unresolved_alerts(live_runner_logs)) == 1
    assert flags == []


def test_exit_with_raising_account_type_keeps_untargeted_sizing(monkeypatch):
    """#422 S3: an ``account_type()`` that raises is unproven, not hedging -
    the untargeted exit keeps the netted single-row sizing and the
    single-row ``position_id`` stamp, exactly like an adapter with no
    ``account_type`` at all."""
    from live_runner.daemon import prepare_order_with_risk

    class _Adapter:
        async def account_type(self):
            raise RuntimeError("account type endpoint down")

        async def get_positions(self):
            return [{"symbol": "EURUSD", "qty": 2.0, "position_id": 10}]

        async def working_order_ids(self):
            return set()

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, 2.0)
    signal = _exit_only_sell(str(deployment.id))

    prepared, qty = asyncio.run(
        prepare_order_with_risk(_Adapter(), deployment, signal)
    )

    assert qty == pytest.approx(2.0)
    assert prepared.action == "sell"
    assert prepared.metadata["position_id"] == 10


def test_hedged_exit_with_nothing_of_its_own_is_ignored_without_a_flag(
    monkeypatch, live_runner_logs
):
    """Control: a flat deployment's exit on a hedged book is the ordinary
    nothing-to-close ignore - a plain ``NothingToExitError``, no ERROR
    alert and no reconciliation flag for a non-event."""
    from live_runner.exit_signals import LotPositionUnresolvedError, NothingToExitError

    flags = _hedged_reconciliation_flags(monkeypatch)
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [{"symbol": "EURUSD", "qty": 3.0, "position_id": 11}]
    )
    signal = _exit_only_sell(deployment_id)

    with pytest.raises(NothingToExitError) as raised:
        _prepare_hedged_exit(
            monkeypatch,
            adapter,
            deployment,
            signal,
            ledgers={deployment_id: 0.0, "dep-b": 3.0},
        )

    assert not isinstance(raised.value, LotPositionUnresolvedError)
    assert _lot_position_unresolved_alerts(live_runner_logs) == []
    assert flags == []


def test_hedged_pinned_exit_ignores_other_positions_working_exits(monkeypatch):
    """#422: a resolved pinned exit reserves only against working exits
    pinned to the SAME position - a sibling's working exit on its own
    position must neither shrink nor block this deployment's close."""
    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [
            {"symbol": "EURUSD", "qty": 2.0, "position_id": 10},
            {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
        ],
        resolved_position_id=10,
        working_ids={"exit-b"},
    )
    signal = _exit_only_sell(deployment_id, exit_target_signal_id="entry-a")

    prepared, qty = _prepare_hedged_exit(
        monkeypatch,
        adapter,
        deployment,
        signal,
        ledgers={deployment_id: 2.0, "dep-b": 3.0},
        lots=[_lot("entry-a", qty=2.0)],
        other_exits=[
            {
                "signal_id": "exit-b",
                "deployment_id": "dep-b",
                "broker_order_id": "bo-exit-b",
                "requested_qty": 3.0,
                "filled_qty": 0.0,
                "action": "sell",
                "metadata": {"position_id": 11},
            }
        ],
    )

    assert qty == pytest.approx(2.0)
    assert prepared.metadata["position_id"] == 10


def test_hedged_pinned_exit_still_reserves_same_position_exits(monkeypatch):
    """Control: a working exit pinned to the SAME position id still has its
    unfilled quantity spoken for - the pin narrows the reservation, it does
    not remove it."""
    from live_runner.daemon import ExitInFlightError

    deployment = _deployment()
    deployment_id = str(deployment.id)
    adapter = _HedgedAdapter(
        [
            {"symbol": "EURUSD", "qty": 2.0, "position_id": 10},
            {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
        ],
        resolved_position_id=10,
        working_ids={"exit-same"},
    )
    signal = _exit_only_sell(deployment_id, exit_target_signal_id="entry-a")
    lots = [_lot("entry-a", qty=2.0)]
    other_exits = [
        {
            "signal_id": "exit-same",
            "deployment_id": "dep-b",
            "broker_order_id": "bo-exit-same",
            "requested_qty": 2.0,
            "filled_qty": 0.0,
            "action": "sell",
            "metadata": {"position_id": 10},
        }
    ]

    with pytest.raises(ExitInFlightError):
        _prepare_hedged_exit(
            monkeypatch,
            adapter,
            deployment,
            signal,
            ledgers={deployment_id: 2.0, "dep-b": 3.0},
            lots=lots,
            other_exits=other_exits,
        )


# ── B-10: exposure fed to the risk engine is risk-at-stake in balance units ───

def test_broker_exposure_estimate_is_risk_at_stake_in_balance_fraction_units():
    """Each open position contributes at most its per-trade risk budget, never
    a quantity-like number, so max_total_exposure (fraction of balance) and the
    exposure estimate share one unit."""
    from live_runner.daemon import _broker_exposure_estimate

    deployment = _deployment(max_risk_per_trade=0.01, max_total_exposure=0.05)
    adapter = _PositionsAdapter(
        positions=[
            {"symbol": "AAPL", "qty": 100.0},
            {"symbol": "MSFT", "qty": 300.0},
        ]
    )

    count, exposure = asyncio.run(_broker_exposure_estimate(adapter, deployment))

    assert count == 2
    assert exposure == pytest.approx(0.02)


def test_broker_exposure_estimate_returns_zero_without_position_support():
    from live_runner.daemon import _broker_exposure_estimate

    deployment = _deployment()
    adapter = _NoPositionsAdapter()

    count, exposure = asyncio.run(_broker_exposure_estimate(adapter, deployment))

    assert count is None
    assert exposure == 0.0


def test_submit_order_with_risk_clamps_exposure_to_total_cap():
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=100)
    adapter = _PositionsAdapter(
        positions=[{"symbol": f"S{i}", "qty": 1.0} for i in range(9)]
    )

    with pytest.raises(ValueError, match="zero-size"):
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is None


def test_submit_order_with_risk_exposure_binds_before_max_positions():
    """Exposure must bind in risk units, not position rows: with the budget
    consumed by one fewer position than max_positions allows, the next signal
    is sized from the remainder, not from the full per-trade cap."""
    from live_runner.daemon import submit_order_with_risk

    # 3 open positions x 1% == 3% consumed of the 5% budget; 2% remain, so the
    # next trade is sized from the remainder (2% < per-trade cap is false here,
    # but the point is the estimate stays in risk units, not quantities).
    deployment = _deployment(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=4)
    adapter = _PositionsAdapter(
        positions=[
            {"symbol": "AAPL", "qty": 50_000.0},
            {"symbol": "MSFT", "qty": 50_000.0},
            {"symbol": "TSLA", "qty": 20.0},
        ]
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is not None
    # Sizing must see 3 open positions and a risk-unit exposure of 3% — the
    # position rows' quantities must not leak into the exposure estimate.
    assert adapter.submitted_signal.metadata["current_positions"] == 3
    assert adapter.submitted_signal.metadata["qty"] == pytest.approx(200.0)


def test_submit_order_with_risk_rejects_zero_size_when_budget_exhausted():
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment(max_risk_per_trade=0.01, max_total_exposure=0.02, max_positions=10)
    adapter = _PositionsAdapter(
        positions=[
            {"symbol": "AAPL", "qty": 1.0},
            {"symbol": "MSFT", "qty": 1.0},
        ]
    )

    submission = submit_order_with_risk(adapter, deployment, _live_signal(deployment))
    with pytest.raises(ValueError, match="zero-size"):
        asyncio.run(submission)

    assert adapter.submitted_signal is None


# ── #562: working pending entries count against the account caps ──────────────
#
# A resting pending entry is committed-but-unfilled exposure: no position row
# shows it, so before this change ``max_positions`` and ``max_total_exposure``
# could not see it and every deployment on the account could stack pendings
# past both caps. The ledger's unfilled entry refs, intersected with the
# broker's working orders, are the count; an unreadable working read refuses
# the entry (fail closed).


def _cap_pending_signal(deployment: LiveDeploymentConfig) -> LiveSignal:
    return LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "stop_loss": 95.0,
            "take_profit": 110.0,
            "pending_entry_order_type": "stop",
            "pending_entry_level": 94.0,
            "qty": 1.0,
            "explicit_qty": 1.0,
        },
    )


def _persist_pending_entry(
    database: Any,
    deployment_id: str,
    *,
    symbol: str = "EURUSD",
    broker_order_id: str = "",
) -> str:
    """Persist one unfilled pending entry signal; return its id (the broker's
    client order id).

    ``broker_order_id`` is what both adapters persist when the placement is
    accepted, so a row that models production carries it: the broker then
    lists the order under that id AND under the client order id (the signal
    id), which names one resting order twice."""
    signal = LiveSignal(
        deployment_id=deployment_id,
        symbol=symbol,
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 94.0,
            "qty": 1.0,
            "explicit_qty": 1.0,
        },
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    if broker_order_id:
        assert database.set_live_signal_broker_order_id(signal_id, broker_order_id)
    return signal_id


def _seed_account_deployments(database: Any, *deployments: LiveDeploymentConfig) -> None:
    seed_live_deployments(
        database, [str(deployment.id) for deployment in deployments],
        account_id="acc-1",
    )


def test_working_pending_entries_count_against_max_positions(isolated_db):
    """``max_positions: 2`` with two resting pendings refuses BOTH a third
    pending and a market entry: each working pending is one committed slot."""
    from live_runner.daemon import (
        PositionLimitError,
        prepare_order_with_risk,
        submit_order_with_risk,
    )

    database = isolated_db
    deployment = _deployment(max_positions=2)
    _seed_account_deployments(database, deployment)
    working = {
        _persist_pending_entry(database, str(deployment.id)) for _ in range(2)
    }
    adapter = _PositionsAdapter(working=working)

    with pytest.raises(PositionLimitError) as pending_exc:
        asyncio.run(
            prepare_order_with_risk(
                adapter, deployment, _cap_pending_signal(deployment)
            )
        )
    assert pending_exc.value.scope == "account"
    assert pending_exc.value.count == 2
    assert pending_exc.value.limit == 2

    with pytest.raises(PositionLimitError) as market_exc:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))
    assert market_exc.value.scope == "account"
    assert market_exc.value.count == 2
    assert adapter.submitted_signal is None


def test_working_pending_entries_count_across_deployments_on_one_account(isolated_db):
    """The account cap is account-wide: one pending resting under EACH of two
    deployments fills ``max_positions: 2`` for both."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=2)
    sibling = _deployment()
    _seed_account_deployments(database, deployment, sibling)
    working = {
        _persist_pending_entry(database, str(deployment.id)),
        _persist_pending_entry(database, str(sibling.id)),
    }
    adapter = _PositionsAdapter(working=working)

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert adapter.submitted_signal is None


def test_one_working_pending_entry_counts_one_slot_not_two(isolated_db):
    """One resting pending is ONE committed slot, priced as ONE risk.

    Production shape: the placement persists the broker order id, and both
    adapters report a working order under its broker id AND its client order
    id (the canonical signal id), so the ledger names one order twice. Counting
    refs instead of orders charged two ``max_positions`` slots and twice the
    ``max_total_exposure`` risk for a single resting entry, which refused a
    legitimate entry while reporting a count no single order supports."""
    from live_runner.daemon import _broker_exposure_estimate, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(
        max_positions=2, max_risk_per_trade=0.01, max_total_exposure=0.05
    )
    _seed_account_deployments(database, deployment)
    signal_id = _persist_pending_entry(
        database, str(deployment.id), broker_order_id="broker-order-1"
    )
    adapter = _PositionsAdapter(working={"broker-order-1", signal_id})

    count, exposure = asyncio.run(_broker_exposure_estimate(adapter, deployment))

    assert count == 1
    assert exposure == pytest.approx(0.01)
    # One slot is taken, so the second entry still fits under ``max_positions: 2``.
    asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is not None


def test_two_working_pending_entries_with_broker_ids_count_two(isolated_db):
    """Two resting pendings in the production shape (broker order ids
    persisted, both ids working) fill ``max_positions: 2`` exactly - the count
    is per order, so it grows by one per resting entry, not per ref."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=2)
    _seed_account_deployments(database, deployment)
    working: set[str] = set()
    for order_id in ("broker-order-1", "broker-order-2"):
        signal_id = _persist_pending_entry(
            database, str(deployment.id), broker_order_id=order_id
        )
        working |= {order_id, signal_id}
    adapter = _PositionsAdapter(working=working)

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert adapter.submitted_signal is None


def test_broker_exposure_estimate_charges_each_working_pending_entry(isolated_db):
    """``max_total_exposure`` sees pendings in the same risk-at-stake units:
    two working pendings contribute ``2 * max_risk_per_trade``."""
    from live_runner.daemon import _broker_exposure_estimate

    database = isolated_db
    deployment = _deployment(max_risk_per_trade=0.01, max_total_exposure=0.05)
    _seed_account_deployments(database, deployment)
    working = {
        _persist_pending_entry(database, str(deployment.id)) for _ in range(2)
    }
    adapter = _PositionsAdapter(working=working)

    count, exposure = asyncio.run(_broker_exposure_estimate(adapter, deployment))

    assert count == 2
    assert exposure == pytest.approx(0.02)


def test_pending_entries_the_broker_no_longer_works_do_not_count(isolated_db):
    """The ledger's unfilled refs are candidates only: a persisted entry the
    broker no longer lists as working (cancelled, filled, expired) commits
    nothing and must not consume a cap slot."""
    from live_runner.daemon import submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=2)
    _seed_account_deployments(database, deployment)
    for _ in range(2):
        _persist_pending_entry(database, str(deployment.id))
    adapter = _PositionsAdapter(working=set())

    asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is not None


def test_unreadable_working_orders_refuses_the_entry(isolated_db):
    """Fail closed: when the broker's working-order read fails, a persisted
    unfilled entry cannot be told from a dead one, so the entry is refused
    rather than sized on a guess."""
    from live_runner import daemon
    from live_runner.daemon import submit_order_with_risk

    class _WorkingOrdersDownAdapter(_PositionsAdapter):
        async def working_order_ids(self) -> set[str]:
            raise RuntimeError("working orders endpoint down")

    database = isolated_db
    deployment = _deployment(max_positions=2)
    _seed_account_deployments(database, deployment)
    _persist_pending_entry(database, str(deployment.id))
    adapter = _WorkingOrdersDownAdapter()

    with pytest.raises(daemon.UnreadableWorkingOrdersError):
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is None


def test_pending_filling_between_the_cap_reads_still_counts(isolated_db):
    """#562 fix round: the working pending-entry read runs BEFORE the
    position read, so a pending whose stop triggers in between can never
    count zero times - the unsafe direction for the caps.

    The double's ``get_positions`` returns the pre-fill snapshot and THEN
    lands the fill (a position appears, the working ids clear): read in the
    old order the position snapshot missed the fill AND the working read no
    longer saw the order, so the caps counted 0 while a real position sat
    at the broker. Read pending-first, the order is still working when the
    pending read runs, so it counts once."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    _seed_account_deployments(database, deployment)
    signal_id = _persist_pending_entry(
        database, str(deployment.id), broker_order_id="broker-order-1"
    )

    class _FillBetweenReadsAdapter(_PositionsAdapter):
        async def get_positions(self) -> list[dict[str, Any]]:
            snapshot = list(self.positions)
            # The pending's stop triggers now: the fill lands and the order
            # leaves the working book - AFTER this snapshot was taken.
            self.positions.append(
                {"symbol": "EURUSD", "qty": 1.0, "position_id": 7}
            )
            self.working = set()
            return snapshot

    adapter = _FillBetweenReadsAdapter(working={"broker-order-1", signal_id})

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(
            submit_order_with_risk(adapter, deployment, _live_signal(deployment))
        )

    assert excinfo.value.scope == "account"
    assert excinfo.value.count >= 1
    assert adapter.submitted_signal is None


def test_same_side_pending_replace_without_a_supersede_stamp_is_refused(
    isolated_db,
):
    """#562: a signal that carries no ``pending_entry_supersedes`` stamp gives
    the gate no supersede information, so the account cap counts the resting
    pending the replace would vacate and REFUSES it - over-refusal, never
    under-counting. Decision (k)(a): only the runner's stamp frees a slot
    (see the stamped twin below)."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    _seed_account_deployments(database, deployment)
    working = {_persist_pending_entry(database, str(deployment.id))}
    adapter = _PositionsAdapter(working=working)

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert excinfo.value.scope == "account"
    # The one slot is the resting pending the replaced order would vacate.
    assert excinfo.value.count == 1
    assert excinfo.value.limit == 1
    assert adapter.submitted_signal is None


def _stamped_signal(
    deployment: LiveDeploymentConfig, supersedes: object
) -> LiveSignal:
    signal = _live_signal(deployment)
    return signal.model_copy(
        update={
            "metadata": {
                **signal.metadata,
                "pending_entry_supersedes": supersedes,
            }
        }
    )


@pytest.mark.parametrize("max_deployment_positions", [None, 1])
def test_a_supersede_stamp_frees_its_own_pending_slot_at_the_caps(
    isolated_db, max_deployment_positions
):
    """#562 decision (k)(a): the runner stamps the counted resting pendings a
    signal supersedes, and the gate subtracts exactly those of THIS
    deployment's working pendings from the account and deployment counts -
    engine parity for a cancel/replace at the cap. The pre-submit hook still
    refuses the entry unless that cancel is proven, so the freed slot cannot
    hide a fill. Measured through ``prepare_order_with_risk`` - the gate the
    leased (hooked) path runs."""
    from live_runner.daemon import prepare_order_with_risk

    database = isolated_db
    caps: dict[str, Any] = {"max_positions": 1}
    if max_deployment_positions is not None:
        caps["max_deployment_positions"] = max_deployment_positions
    deployment = _deployment(**caps)
    _seed_account_deployments(database, deployment)
    resting_id = _persist_pending_entry(
        database, str(deployment.id), broker_order_id="bo-1"
    )
    adapter = _PositionsAdapter(working={resting_id, "bo-1"})

    prepared, _qty = asyncio.run(
        prepare_order_with_risk(
            adapter, deployment, _stamped_signal(deployment, [resting_id])
        )
    )

    assert prepared is not None


def test_the_hookless_chokepoint_ignores_a_supersede_stamp(isolated_db):
    """``submit_order_with_risk`` has no pre-submit hook to prove the
    supersede cancel, so it drops the stamp: the superseded pending keeps its
    slot and the entry is refused at the cap (Opus bundle 131 N1)."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    _seed_account_deployments(database, deployment)
    resting_id = _persist_pending_entry(database, str(deployment.id))
    adapter = _PositionsAdapter(working={resting_id})

    with pytest.raises(PositionLimitError):
        asyncio.run(
            submit_order_with_risk(
                adapter, deployment, _stamped_signal(deployment, [resting_id])
            )
        )
    assert adapter.submitted_signal is None


def test_a_supersede_stamp_never_frees_a_siblings_pending(isolated_db):
    """The stamp only subtracts the submitting deployment's own pendings: a
    stamp naming a sibling's resting pending (a bug or a forged signal) leaves
    that slot counted, and the entry is refused."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    sibling = _deployment()
    _seed_account_deployments(database, deployment, sibling)
    sibling_id = _persist_pending_entry(database, str(sibling.id))
    adapter = _PositionsAdapter(working={sibling_id})

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(
            submit_order_with_risk(
                adapter, deployment, _stamped_signal(deployment, [sibling_id])
            )
        )

    assert excinfo.value.count == 1
    assert adapter.submitted_signal is None


@pytest.mark.parametrize("stamp", ["not-a-list", [None, 7], {"a": 1}])
def test_a_malformed_supersede_stamp_frees_nothing(isolated_db, stamp):
    """A stamp that is not a list of signal ids is ignored - nothing is
    subtracted, so the cap fails closed."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    _seed_account_deployments(database, deployment)
    resting_id = _persist_pending_entry(database, str(deployment.id))
    adapter = _PositionsAdapter(working={resting_id})

    with pytest.raises(PositionLimitError):
        asyncio.run(
            submit_order_with_risk(
                adapter, deployment, _stamped_signal(deployment, stamp)
            )
        )
    assert adapter.submitted_signal is None


def test_a_deployment_the_listing_misses_still_counts_its_pendings(
    isolated_db, monkeypatch
):
    """#562 fail-closed pin: the current deployment is UNIONED into the
    account's pending count, so a ledger race that drops it from
    ``list_live_deployments_for_account`` cannot drop its resting pendings out
    of the account caps."""
    from live_runner import daemon
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    _seed_account_deployments(database, deployment)
    working = {_persist_pending_entry(database, str(deployment.id))}

    # The listing answers for the account but omits this deployment.
    monkeypatch.setattr(
        daemon, "list_live_deployments_for_account", lambda _account: []
    )
    adapter = _PositionsAdapter(working=working)

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 1
    assert excinfo.value.limit == 1
    assert adapter.submitted_signal is None


def test_stopped_siblings_working_pending_still_counts(isolated_db):
    """#562: ``list_live_deployments_for_account`` has no status filter on
    purpose - a STOPPED deployment's uncancelled pending can still fill, so
    it keeps counting against the account caps. A status filter added later
    would silently drop it."""
    from live_runner.daemon import PositionLimitError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=1)
    sibling = _deployment()
    _seed_account_deployments(database, deployment, sibling)
    database.update_live_deployment_status(str(sibling.id), "STOPPED")
    working = {_persist_pending_entry(database, str(sibling.id))}
    adapter = _PositionsAdapter(working=working)

    with pytest.raises(PositionLimitError) as excinfo:
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 1
    assert excinfo.value.limit == 1
    assert adapter.submitted_signal is None


def test_unreadable_sibling_listing_refuses_the_entry(
    isolated_db, monkeypatch, live_runner_logs
):
    """#562 fail-closed pin: the account pending count needs EVERY deployment
    sharing the account; when the sibling listing cannot be read the count is
    unprovable, so the entry is refused - never silently counted as zero."""
    from live_runner import daemon
    from live_runner.daemon import UnreadableWorkingOrdersError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=2)
    sibling = _deployment()
    _seed_account_deployments(database, deployment, sibling)
    _persist_pending_entry(database, str(sibling.id))

    def _listing_down(_account_id: str):
        raise RuntimeError("deployments endpoint down")

    monkeypatch.setattr(
        daemon, "list_live_deployments_for_account", _listing_down
    )
    adapter = _PositionsAdapter()

    with pytest.raises(UnreadableWorkingOrdersError):
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is None
    assert any(
        getattr(record, "data", {}).get("alert")
        == "working_pending_entries_unreadable"
        for record in live_runner_logs.records
    )


def test_unreadable_unfilled_entry_ledger_refuses_the_entry(
    isolated_db, monkeypatch, live_runner_logs
):
    """#562 fail-closed pin: the ledger's unfilled-entry read feeds the same
    count; when it fails for a deployment the pending count is unprovable,
    so the entry is refused - never silently counted as zero."""
    from live_runner import daemon
    from live_runner.daemon import UnreadableWorkingOrdersError, submit_order_with_risk

    database = isolated_db
    deployment = _deployment(max_positions=2)
    _seed_account_deployments(database, deployment)
    _persist_pending_entry(database, str(deployment.id))

    def _ledger_down(*_args: Any, **_kwargs: Any):
        raise RuntimeError("ledger read failed")

    monkeypatch.setattr(
        daemon, "list_live_deployment_unfilled_entry_orders", _ledger_down
    )
    adapter = _PositionsAdapter()

    with pytest.raises(UnreadableWorkingOrdersError):
        asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))

    assert adapter.submitted_signal is None
    assert any(
        getattr(record, "data", {}).get("alert")
        == "working_pending_entries_unreadable"
        for record in live_runner_logs.records
    )


@pytest.fixture
def live_runner_logs(caplog):
    """Capture ``live-runner`` records: that logger does not propagate (#263 alert)."""
    target = logging.getLogger("trading.live-runner")
    target.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger="trading.live-runner")
    try:
        yield caplog
    finally:
        target.removeHandler(caplog.handler)


# ── #263: a broker quantity that cannot be read is never "no position" ────────
#
# `_count_open_broker_positions` is the broker-truth half of the entry gates: it
# feeds max_positions and the risk-at-stake exposure estimate. It used to coerce
# an unreadable `qty` to 0.0, so a position the broker described badly read as
# "flat" and the next signal was sized as if the account were empty - a new
# position on top of a cap that may already be full. Every unreadable quantity
# now stops the count and refuses the entry.


def test_count_open_broker_positions_ignores_readable_flat_rows():
    """A *readable* zero is a position that is not open; it is not an error."""
    from live_runner.daemon import _count_open_broker_positions

    assert _count_open_broker_positions([]) == 0
    assert _count_open_broker_positions([{"symbol": "AAPL", "qty": 0.0}]) == 0
    assert _count_open_broker_positions([{"symbol": "AAPL", "qty": "0"}]) == 0
    assert _count_open_broker_positions([{"symbol": "AAPL", "qty": -0.0}]) == 0


@pytest.mark.parametrize(
    "qty",
    [
        None,
        "abc",
        "",
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        # ``np.bool_(False)`` coerces to ``0.0`` — without ``is_bool_value``
        # the row reads as flat and the entry gates see an empty book
        # (pre-mortem on #601).
        np.bool_(True),
        np.bool_(False),
        Decimal("sNaN"),
        10**400,
    ],
)
def test_count_open_broker_positions_fails_closed_on_an_unreadable_qty(qty):
    from live_runner.daemon import UnreadableBrokerPositionQtyError, _count_open_broker_positions

    with pytest.raises(UnreadableBrokerPositionQtyError, match="refusing to read the account"):
        _count_open_broker_positions([{"symbol": "AAPL", "qty": qty}])


def test_count_open_broker_positions_fails_closed_when_the_qty_key_is_absent():
    from live_runner.daemon import UnreadableBrokerPositionQtyError, _count_open_broker_positions

    with pytest.raises(UnreadableBrokerPositionQtyError, match="states no qty"):
        _count_open_broker_positions([{"symbol": "AAPL"}])


def test_count_open_broker_positions_fails_closed_on_alpacas_unparseable_marker():
    """Alpaca marks a row whose REST qty string it could not parse, keeping the
    coerced 0.0 as the displayed qty: only the marker says it is not flat."""
    from live_runner.daemon import UnreadableBrokerPositionQtyError, _count_open_broker_positions

    with pytest.raises(UnreadableBrokerPositionQtyError, match="unparseable qty"):
        _count_open_broker_positions(
            [{"symbol": "AAPL", "qty": 0.0, "qty_unparseable": True, "qty_raw": "n/a"}]
        )


@pytest.mark.parametrize("qty", ["10", "0.5", "-3.5", 2.0, "  7  "])
def test_count_open_broker_positions_accepts_string_quantities(qty):
    """A quantity the broker sent as a string is a quantity, not an error."""
    from live_runner.daemon import _count_open_broker_positions

    assert _count_open_broker_positions([{"symbol": "AAPL", "qty": qty}]) == 1


def test_count_open_broker_positions_counts_string_quantities_in_a_mixed_book():
    """A readable "0" is a flat row; the other two rows are open positions."""
    from live_runner.daemon import _count_open_broker_positions

    positions = [
        {"symbol": "AAPL", "qty": "10"},
        {"symbol": "MSFT", "qty": "0"},
        {"symbol": "TSLA", "qty": "-3.5"},
    ]

    assert _count_open_broker_positions(positions) == 2


def test_count_open_broker_positions_names_the_symbol_and_row_of_the_bad_quantity():
    from live_runner.daemon import UnreadableBrokerPositionQtyError, _count_open_broker_positions

    with pytest.raises(UnreadableBrokerPositionQtyError) as excinfo:
        _count_open_broker_positions(
            [
                {"symbol": "AAPL", "qty": 1.0},
                {"symbol": "MSFT", "qty": float("nan")},
            ]
        )

    assert excinfo.value.symbol == "MSFT"
    assert excinfo.value.row_index == 1
    assert excinfo.value.log_data() == {
        "position_symbol": "MSFT",
        "position_qty_raw": "nan",
        "position_row_index": 1,
    }


def test_submit_order_with_risk_refuses_an_entry_when_a_broker_qty_is_unreadable():
    """The dependent decision is skipped, not taken: nothing reaches the broker."""
    from live_runner.daemon import UnreadableBrokerPositionQtyError, submit_order_with_risk

    # max_positions is already full, so an entry is refused anyway: this pins
    # that the unreadable row refuses it first and not as "one open position".
    deployment = _deployment(max_positions=1)
    adapter = _PositionsAdapter(positions=[{"symbol": "AAPL", "qty": "abc"}])
    signal = _live_signal(deployment)

    # One throwing invocation inside the block, so the assertion cannot pass on
    # a failure to build the signal.
    with pytest.raises(UnreadableBrokerPositionQtyError):
        asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted_signal is None
    assert adapter.submitted_qty is None


def test_submit_order_with_risk_refuses_an_entry_when_a_broker_qty_is_missing():
    from live_runner.daemon import UnreadableBrokerPositionQtyError, submit_order_with_risk

    deployment = _deployment(max_positions=5)
    adapter = _PositionsAdapter(positions=[{"symbol": "AAPL"}])
    signal = _live_signal(deployment)

    with pytest.raises(UnreadableBrokerPositionQtyError):
        asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted_signal is None


def test_the_dispatcher_skips_and_logs_an_entry_when_a_broker_qty_is_unreadable(
    live_runner_logs,
):
    """The dispatcher's own handling: no submission, one warning, no crash.

    The refusal happens inside ``prepare_order_with_risk``, so this runs the real
    path and pins only what the caller does with it.
    """
    from live_runner.daemon import _prepare_claim_and_submit_signal
    from risk.models import TradeSignal

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[{"symbol": "AAPL", "qty": "abc"}])
    normalized_signal = TradeSignal(
        action="buy",
        symbol="EURUSD",
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={},
    )

    asyncio.run(
        _prepare_claim_and_submit_signal(
            "acc-1",
            adapter,
            deployment,
            normalized_signal,
            _live_signal(deployment),
            is_exit=False,
        )
    )

    assert adapter.submitted_signal is None
    refusals = [
        record
        for record in live_runner_logs.records
        if record.levelno == logging.WARNING
        and "refused before submission" in record.getMessage()
    ]
    assert len(refusals) == 1, [r.getMessage() for r in live_runner_logs.records]
    assert refusals[0].data["deployment_id"] == str(deployment.id)


def test_an_unreadable_broker_qty_alerts_an_operator_and_skips_the_entry(live_runner_logs):
    from live_runner.daemon import UnreadableBrokerPositionQtyError, prepare_order_with_risk

    deployment = _deployment(max_positions=5)
    adapter = _PositionsAdapter(positions=[{"symbol": "AAPL", "qty": float("inf")}])
    signal = _live_signal(deployment)

    with pytest.raises(UnreadableBrokerPositionQtyError):
        asyncio.run(prepare_order_with_risk(adapter, deployment, signal))

    alerts = [
        record
        for record in live_runner_logs.records
        if record.levelno == logging.ERROR
        and getattr(record, "data", {}).get("alert") == "broker_position_qty_unreadable"
    ]
    assert len(alerts) == 1, [r.getMessage() for r in live_runner_logs.records]
    assert "refusing the entry" in alerts[0].getMessage()
    alert_data = alerts[0].data
    # The deployment and the entry signal at stake ...
    assert alert_data["account_id"] == deployment.account_id
    assert alert_data["deployment_id"] == str(deployment.id)
    assert alert_data["signal_symbol"] == "EURUSD"
    # ... and the row that could not be read, named with its raw value.
    assert alert_data["position_symbol"] == "AAPL"
    assert alert_data["position_qty_raw"] == "inf"
    assert alert_data["position_row_index"] == 0
    assert adapter.submitted_signal is None


# ── B-7: one cTrader volume contract ──────────────────────────────────────────

def test_ctrader_volume_contract_uses_qty_units_only():
    """The one contract: signal metadata 'qty' is in broker volume / 1000
    (account-currency lots for FX). Raw 'ctrader_volume' and 'volume' keys are
    rejected for entries and exit-only closes; the daemon-bound 'qty' is the
    only traded-size authority."""
    _module, adapter = _make_ctrader_adapter()

    def _signal(metadata: dict[str, Any]) -> LiveSignal:
        return LiveSignal(
            deployment_id="dep-1",
            symbol="EURUSD",
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime.now(timezone.utc),
            metadata=metadata,
        )

    assert adapter._resolve_order_volume(_signal({"qty": 5.0})) == 5000
    # Entry + explicit volume: rejected, never honored.
    with pytest.raises(ValueError, match="ambiguous"):
        adapter._resolve_order_volume(_signal({"ctrader_volume": 100000}))
    with pytest.raises(ValueError, match="ambiguous"):
        adapter._resolve_order_volume(_signal({"volume": 100000}))
    with pytest.raises(ValueError, match="ambiguous"):
        adapter._resolve_order_volume(
            _signal({"ctrader_volume": 100000, "risk_sizing_mode": "exit_only"})
        )
    with pytest.raises(ValueError, match="ambiguous"):
        adapter._resolve_order_volume(
            _signal({"volume": 100000, "risk_sizing_mode": "exit_only"})
        )
    empty = _signal({})
    with pytest.raises(ValueError, match="no positive quantity"):
        adapter._resolve_order_volume(empty)


def test_ctrader_exit_only_rejects_ambiguous_raw_metadata_volume() -> None:
    _module, adapter = _make_ctrader_adapter()
    signal = _ctrader_signal(
        "EURUSD",
        {
            "qty": 3.0,
            "ctrader_volume": 999_999,
            "volume": 888_888,
            "risk_sizing_mode": "exit_only",
        },
    )

    with pytest.raises(ValueError, match="ambiguous"):
        adapter._resolve_order_volume(signal)


def test_ctrader_rejects_raw_volume_before_signal_persistence(monkeypatch):
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 3.0,
            "volume": 999_999,
            "stop_loss": 1.05,
            "take_profit": 1.2,
        },
    )
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(
        module,
        "save_live_signal",
        lambda _signal: pytest.fail("raw volume must be rejected before persistence"),
    )

    with pytest.raises(ValueError, match="ambiguous"):
        asyncio.run(adapter.submit_order(signal, qty=3.0))


def test_ctrader_volume_rejects_non_finite_qty():
    """Non-finite or non-positive qty must fail closed, never int()-truncate
    NaN/inf into a broker volume."""
    _module, adapter = _make_ctrader_adapter()

    def _signal(qty: Any) -> LiveSignal:
        return LiveSignal(
            deployment_id="dep-1",
            symbol="EURUSD",
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime.now(timezone.utc),
            metadata={"qty": qty},
        )

    bad_signal = _signal(float("nan"))
    with pytest.raises(ValueError, match="no positive quantity"):
        adapter._resolve_order_volume(bad_signal)
    bad_signal = _signal(float("inf"))
    with pytest.raises(ValueError, match="no positive quantity"):
        adapter._resolve_order_volume(bad_signal)
    bad_signal = _signal(-2.0)
    with pytest.raises(ValueError, match="no positive quantity"):
        adapter._resolve_order_volume(bad_signal)
    for invalid_qty in ("not-a-number", True):
        bad_signal = _signal(invalid_qty)
        with pytest.raises(ValueError, match="no positive quantity"):
            adapter._resolve_order_volume(bad_signal)


def test_ctrader_direct_persistence_strips_raw_broker_volume_keys(monkeypatch):
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "volume": 999_999,
            "ctrader_volume": 888_888,
            "note": "keep",
        },
    )
    persisted: list[LiveSignal] = []

    class _PersistenceCaptured(Exception):
        pass

    def _capture(persisted_signal):
        persisted.append(persisted_signal)
        raise _PersistenceCaptured

    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: None)
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(module, "save_live_signal", _capture)
    # A floored volume consistent with the binding qty=3.0 (never above it):
    # 2500 broker units = 2.5 qty at the EURUSD fallback scale.
    monkeypatch.setattr(adapter, "_resolve_order_volume", lambda _signal: 2_500)
    # The request build now runs before persistence; this test is about the
    # persisted metadata, not the wire request.
    monkeypatch.setattr(
        adapter,
        "_build_new_order_request",
        lambda _signal, *, symbol_id, volume, label=None: object(),
    )

    with pytest.raises(_PersistenceCaptured):
        asyncio.run(adapter.submit_order(signal, qty=3.0))

    assert len(persisted) == 1
    metadata = persisted[0].metadata
    # The persisted qty is the quantity the broker was asked for: the mocked
    # volume resolution returns 2500 broker units, which is 2.5 qty units at
    # the EURUSD fallback scale (volume_per_qty 1000) - the grid-floored
    # submitted qty, not the binding 3.0.
    assert metadata["qty"] == pytest.approx(2.5)
    assert metadata["explicit_qty"] == pytest.approx(2.5)
    assert metadata["note"] == "keep"
    assert "volume" not in metadata
    assert "ctrader_volume" not in metadata


def test_ctrader_fill_quantities_are_persisted_in_qty_units(monkeypatch):
    """Live fill events and reconcile backfills must persist filled_qty in the
    same unit as signal metadata qty (broker volume / 1000), so the viewer's
    position reconstruction and the cumulative cap compare like with like."""
    module, adapter = _make_ctrader_adapter()
    adapter.account_config_id = "local-account-123"
    # #80: fills scale per symbol — the fake deal carries its symbolId.
    adapter._symbol_name_to_id = {"EURUSD": 1}
    _m, mm = _ctrader_messages()
    monkeypatch.setattr(
        module,
        "find_live_signal_id_by_broker_order_id",
        lambda account_id, order_id: str(uuid4()),
    )
    # The pipeline is under test, not attribution: the resolved signal id
    # names no persisted row, so #429's account guard would flag it foreign.
    monkeypatch.setattr(
        module,
        "get_live_signal_account_id",
        lambda _sid: adapter.account_config_id,
    )
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    event = _ctrader_exec_event(
        deal=_ctrader_deal_proto(
            deal_id=777,
            order_id=45678,
            symbol_id=1,
            filled_volume=5_000_000,  # raw broker units
            execution_price=1.2345,
            execution_ms=1_700_000_000_000,
            deal_status=mm.ProtoOADealStatus.FILLED,
        ),
        execution_type=mm.ProtoOAExecutionType.ORDER_FILLED,
    )

    asyncio.run(adapter._persist_execution_event(event))

    assert len(saved) == 1
    assert saved[0].filled_qty == pytest.approx(5000.0)  # 5_000_000 / 1000
    assert saved[0].dedupe_key == "ctrader:deal:777"


def test_ctrader_sparse_deal_uses_order_executed_volume(monkeypatch):
    module, adapter = _make_ctrader_adapter()
    adapter._order_id_to_symbol[45678] = "EURUSD"
    _m, mm = _ctrader_messages()
    saved: list[LiveExecution] = []
    cumulative_caps: list[float] = []

    def _capture(execution: LiveExecution, cumulative_qty: float) -> float:
        # The order states a cumulative executed volume, so the fill is persisted through the
        # capped path - that is what keeps a repeated order-level snapshot from being added
        # twice. What this test pins is the *unit*, so the cap is recorded and returned as met.
        saved.append(execution)
        cumulative_caps.append(cumulative_qty)
        return execution.filled_qty

    monkeypatch.setattr(module, "save_live_execution_up_to_cumulative", _capture)
    # The fill pipeline is under test, not attribution: this UUID names no
    # persisted signal, so #429's account guard would flag it foreign.
    monkeypatch.setattr(
        module,
        "get_live_signal_account_id",
        lambda _sid: adapter.account_config_id,
    )

    event = _ctrader_exec_event(
        order=_ctrader_order_proto(
            order_id=45678,
            client_order_id=str(uuid4()),
            executed_volume=5_000_000,
            utc_last_update_ms=1_700_000_000_000,
        ),
        deal=_ctrader_deal_proto(
            deal_id=778,
            order_id=45678,
            symbol_id=0,  # no symbolId: the order map resolves EURUSD, as before
            filled_volume=0,
            volume=0,
            execution_price=1.2345,
            execution_ms=1_700_000_000_000,
        ),
        execution_type=mm.ProtoOAExecutionType.ORDER_FILLED,
    )

    asyncio.run(adapter._persist_execution_event(event))

    assert len(saved) == 1
    assert saved[0].filled_qty == pytest.approx(5000.0)
    assert saved[0].dedupe_key == "ctrader:deal:778"
    assert cumulative_caps == [pytest.approx(5000.0)], (
        "the broker's cumulative executed volume must reach the cap in qty units, or the cap "
        "compares broker units against qty and stops capping anything"
    )


def test_ctrader_reconciled_deals_are_persisted_in_qty_units(monkeypatch):
    """The reconcile backfill path uses the same unit contract."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._authenticated = True
    signal_id = str(uuid4())
    monkeypatch.setattr(
        module,
        "list_live_signal_ids_for_reconciliation",
        lambda account_id, limit: [signal_id],
    )
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "45678")
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    # #80: fills scale per symbol — the fake deal carries its symbolId.
    adapter._symbol_name_to_id = {"EURUSD": 1}
    _m, mm = _ctrader_messages()
    deal = _ctrader_deal_proto(
        deal_id=999,
        order_id=45678,
        symbol_id=1,
        filled_volume=2_500_000,
        execution_price=1.2345,
        execution_ms=1_700_000_000_000,
        deal_status=mm.ProtoOADealStatus.FILLED,
    )
    order_details_res = _m.ProtoOAOrderDetailsRes()
    order_details_res.deal.add().CopyFrom(deal)

    async def _mock_send_request(req, *, timeout_seconds=15):
        return order_details_res

    adapter._send_request = _mock_send_request

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 1
    assert saved[0].filled_qty == pytest.approx(2500.0)  # 2_500_000 / 1000


def test_ctrader_reconcile_sparse_deal_uses_order_executed_volume():
    _module, adapter = _make_ctrader_adapter()
    adapter._order_id_to_symbol[45678] = "EURUSD"
    _m, mm = _ctrader_messages()
    deal = _ctrader_deal_proto(
        deal_id=779,
        order_id=45678,
        symbol_id=0,  # no symbolId: the order map resolves EURUSD, as before
        filled_volume=0,
        volume=0,
        execution_price=1.2345,
        execution_ms=1_700_000_000_000,
        deal_status=mm.ProtoOADealStatus.FILLED,
    )
    order = _ctrader_order_proto(order_id=45678, executed_volume=5_000_000)

    execution = adapter._build_reconciled_execution(
        deal,
        signal_uuid=UUID("00000000-0000-0000-0000-000000000001"),
        broker_order_id="45678",
        order=order,
    )

    assert execution is not None
    assert execution.filled_qty == pytest.approx(5000.0)


@pytest.mark.parametrize(
    ("execution_ts", "update_ts", "expected_ms"),
    [
        (math.nan, 1_700_000_000_000.0, 1_700_000_000_000),
        (math.inf, 1_700_000_000_000.0, 1_700_000_000_000),
        (1_700_000_000_000.0, math.nan, 1_700_000_000_000),
    ],
)
def test_ctrader_reconcile_skips_a_non_finite_deal_timestamp(
    execution_ts, update_ts, expected_ms
):
    """#611 / #693 review: the reconcile path read the deal timestamps with a
    raw ``int()``, so NaN raised ValueError and inf OverflowError. It uses the
    guarded resolver now: a non-finite value is unreadable and the next source
    is used, exactly as on the stream path."""
    _module, adapter = _make_ctrader_adapter()
    adapter._order_id_to_symbol[45678] = "EURUSD"
    _m, mm = _ctrader_messages()
    deal = SimpleNamespace(
        dealStatus=mm.ProtoOADealStatus.FILLED,
        dealId=780,
        orderId=45678,
        symbolId=0,
        filledVolume=2_500_000,
        volume=2_500_000,
        executionPrice=1.2345,
        commission=0,
        executionTimestamp=execution_ts,
        utcLastUpdateTimestamp=update_ts,
    )

    execution = adapter._build_reconciled_execution(
        deal,
        signal_uuid=UUID("00000000-0000-0000-0000-000000000002"),
        broker_order_id="45678",
    )

    assert execution is not None
    assert execution.timestamp == datetime.fromtimestamp(expected_ms / 1000, tz=timezone.utc)


def test_ctrader_get_positions_qty_matches_volume_contract():
    """get_positions qty must use the same unit as signal metadata qty."""
    _m, mm = _ctrader_messages()
    _module, adapter, broker = _brokered_ctrader_adapter(
        positions=[
            {
                "symbol": "EURUSD",
                "volume": 2_500_000,
                "side": mm.ProtoOATradeSide.BUY,
                "entry_price": 1.1,
                "take_profit": 1.2,
            },
            {
                "symbol": "EURUSD",
                "volume": 1_000_000,
                "side": mm.ProtoOATradeSide.SELL,
                "entry_price": 1.1,
            },
        ],
        mark_prices={"EURUSD": 1.1},
    )
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._connected = True
    adapter._authenticated = True
    # A closed position sits in the broker's book too; get_positions must skip it.
    closed = mm.ProtoOAPosition()
    closed.positionId = 999999
    closed.positionStatus = mm.ProtoOAPositionStatus.POSITION_STATUS_CLOSED
    closed.tradeData.symbolId = 1
    closed.tradeData.volume = 500_000
    closed.tradeData.tradeSide = mm.ProtoOATradeSide.BUY
    broker.positions[999999] = ctrader_fakes._FakePosition(
        proto=closed, symbol_name="EURUSD", symbol_id=1
    )

    positions = asyncio.run(adapter.get_positions())

    # The broker's own open time (#662): reconciliation reads it from the row.
    open_ms = broker.positions[800001].proto.tradeData.openTimestamp
    assert open_ms > 0
    assert positions == [
        {"symbol": "EURUSD", "qty": pytest.approx(2500.0), "entry_price": pytest.approx(1.1),
         "current_price": 0.0, "unrealized_pnl": 0.0, "take_profit": 1.2,
         "position_id": 800001, "open_ms": open_ms},
        {"symbol": "EURUSD", "qty": pytest.approx(-1000.0), "entry_price": pytest.approx(1.1),
         "current_price": 0.0, "unrealized_pnl": 0.0, "take_profit": None,
         "position_id": 800002, "open_ms": open_ms},
    ]


# ── B-8: validate symbol/action BEFORE the first persistence ──────────────────

def test_ctrader_invalid_symbol_never_persists_signal(monkeypatch):
    """An unknown symbol must be rejected before save_live_signal: otherwise the
    signal row exists with no broker order and every redelivery wedges on the
    duplicate-persisted recovery path."""
    module, adapter = _make_ctrader_adapter()
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._connected = True
    adapter._authenticated = True

    def _fail_save(signal):
        pytest.fail("save_live_signal must not run before symbol/action validation")

    monkeypatch.setattr(module, "save_live_signal", _fail_save)
    monkeypatch.setattr(
        module, "get_live_signal_timestamp", lambda _sid: None
    )
    monkeypatch.setattr(
        module, "get_live_signal_broker_order_id", lambda _sid: None
    )

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="NOSUCHSYMBOL",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 5.0},
    )

    submission = adapter.submit_order(signal)
    with pytest.raises(ValueError, match="Unknown cTrader symbol"):
        asyncio.run(submission)


def test_ctrader_invalid_action_never_persists_signal(monkeypatch):
    """Same wedge, action facet: an unsupported action must be refused before
    the first persistence, not after it."""
    module, adapter = _make_ctrader_adapter()
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._connected = True
    adapter._authenticated = True

    def _fail_save(signal):
        pytest.fail("save_live_signal must not run before symbol/action validation")

    monkeypatch.setattr(module, "save_live_signal", _fail_save)
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module, "get_live_signal_broker_order_id", lambda _sid: None
    )

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 5.0},
    )
    # LiveSignal restricts action to buy/sell; the guard also protects the
    # broker request builder, so force an out-of-domain action through the model.
    object.__setattr__(signal, "action", "hold")

    submission = adapter.submit_order(signal)
    with pytest.raises(ValueError, match=r"Unsupported (signal )?action"):
        asyncio.run(submission)


def test_alpaca_invalid_action_never_persists_signal(monkeypatch):
    """Alpaca facet of the B-8 wedge: validate before the first persistence."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client
    monkeypatch.setattr(
        module, "save_live_signal", lambda _signal: pytest.fail("persisted before validation")
    )

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0},
    )
    object.__setattr__(signal, "action", "hold")

    submission = adapter.submit_order(signal)
    with pytest.raises(ValueError, match=r"Unsupported (signal )?action"):
        asyncio.run(submission)
    assert client.submissions == []



# ── Persistence durability / idempotency / recovery reads ─────────────────────


@pytest.fixture
def isolated_db(monkeypatch, tmp_path: Path):
    from tests.conftest import _live_database_namespace

    database = _live_database_namespace()
    engine = _db_core.create_engine(
        f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    _db_core.event.listen(engine, "connect", _db_core._configure_sqlite_connection)
    monkeypatch.setattr(_db_core, "ENGINE", engine)
    monkeypatch.setattr(_db_core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(_db_core, "_DB_INITIALIZED", False)
    # `live_signals.deployment_id` carries a foreign key, so the synthetic ids this module writes
    # need parents like any other signal. The ids are the module's, not the code's.
    seed_live_deployments(database, ["dep-1", "dep-2", "dep-naive", "dep-aware"])
    yield database
    engine.dispose()


def _persist_signal(database: Any) -> LiveSignal:
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={},
    )
    save_live_signal(signal)
    return signal


def test_save_live_signal_returns_canonical_discord_claim(isolated_db):
    _database = isolated_db
    discord_message_id = "discord-123"
    first = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"discord_message_id": discord_message_id},
    )
    second = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
        metadata={"discord_message_id": discord_message_id},
    )

    assert save_live_signal(first) == (str(first.id), True)
    assert save_live_signal(second) == (str(first.id), False)

    with _db_core.get_session() as session:
        rows = session.exec(select(LiveSignalModel)).all()
    assert [row.id for row in rows] == [str(first.id)]


def test_save_live_signal_scopes_discord_claim_by_deployment(isolated_db):
    _database = isolated_db
    discord_message_id = "discord-fanout-123"
    first = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"discord_message_id": discord_message_id},
    )
    second = LiveSignal(
        deployment_id="dep-2",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"discord_message_id": discord_message_id},
    )

    assert save_live_signal(first) == (str(first.id), True)
    assert save_live_signal(second) == (str(second.id), True)

    with _db_core.get_session() as session:
        rows = session.exec(
            select(LiveSignalModel).where(
                LiveSignalModel.discord_message_id == discord_message_id
            )
        ).all()
    assert {(row.deployment_id, row.id) for row in rows} == {
        ("dep-1", str(first.id)),
        ("dep-2", str(second.id)),
    }


def _legacy_live_signal_table(database: Any, *, table_unique: bool = False) -> None:
    unique_clause = ", UNIQUE(discord_message_id)" if table_unique else ""
    with _db_core.ENGINE.begin() as connection:
        # Replaces whatever the fixture's `init_db()` created: these tests stage the *legacy* shape,
        # which by definition predates the deployment foreign key and the deployment-scoped indexes.
        connection.execute(text("DROP TABLE IF EXISTS live_signals"))
        connection.execute(
            text(
                "CREATE TABLE live_signals ("
                "id TEXT PRIMARY KEY, deployment_id TEXT NOT NULL, symbol TEXT NOT NULL, "
                "action TEXT NOT NULL, theoretical_price FLOAT NOT NULL, timestamp TEXT NOT NULL, "
                "source TEXT NOT NULL DEFAULT 'internal', "
                "broker_order_id TEXT NOT NULL DEFAULT '', "
                f"discord_message_id TEXT, metadata TEXT NOT NULL{unique_clause})"
            )
        )
        if not table_unique:
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX uq_live_signals_discord_msg_id "
                    "ON live_signals(discord_message_id) WHERE discord_message_id IS NOT NULL"
                )
            )


def _insert_legacy_live_signal(
    database: Any,
    *,
    row_id: str,
    deployment_id: str,
    discord_message_id: str | None,
) -> None:
    metadata = {"discord_message_id": discord_message_id} if discord_message_id else {}
    with _db_core.ENGINE.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO live_signals (id, deployment_id, symbol, action, theoretical_price, "
                "timestamp, source, broker_order_id, discord_message_id, metadata) "
                "VALUES (:id, :deployment_id, 'EURUSD', 'buy', 1.1, :timestamp, "
                "'discord', '', :discord_message_id, :metadata)"
            ),
            {
                "id": row_id,
                "deployment_id": deployment_id,
                "timestamp": "2026-07-15T10:00:00+00:00",
                "discord_message_id": discord_message_id,
                "metadata": json.dumps(metadata),
            },
        )


def _run_legacy_live_signal_migration(database: Any) -> None:
    SQLModel.metadata.create_all(_db_core.ENGINE)
    _db_core._migrate_schema()


def _discord_unique_indexes(database: Any) -> dict[str, list[str]]:
    with _db_core.ENGINE.connect() as connection:
        indexes = connection.execute(text("PRAGMA index_list('live_signals')")).fetchall()
        result = {}
        for row in indexes:
            if not bool(row[2]):
                continue
            name = str(row[1])
            columns = connection.execute(
                text(f'PRAGMA index_info("{name}")')
            ).fetchall()
            result[name] = [str(column[2]) for column in columns]
        return {
            name: columns
            for name, columns in result.items()
            if "discord_message_id" in columns
        }


def test_migration_replaces_global_discord_index_with_deployment_scope(isolated_db):
    database = isolated_db
    _legacy_live_signal_table(database)
    _insert_legacy_live_signal(
        database,
        row_id="dep-1-signal",
        deployment_id="dep-1",
        discord_message_id="fanout-message",
    )

    _run_legacy_live_signal_migration(database)
    _run_legacy_live_signal_migration(database)

    indexes = _discord_unique_indexes(database)
    assert indexes == {
        "uq_live_signals_deployment_discord_msg": [
            "deployment_id",
            "discord_message_id",
        ]
    }
    with _db_core.ENGINE.connect() as connection:
        sql = connection.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='uq_live_signals_deployment_discord_msg'"
            )
        ).scalar_one()
    assert "WHERE discord_message_id IS NOT NULL" in sql


def test_migration_allows_legacy_fanout_across_deployments(isolated_db):
    database = isolated_db
    _legacy_live_signal_table(database)
    _insert_legacy_live_signal(
        database,
        row_id="dep-1-signal",
        deployment_id="dep-1",
        discord_message_id="fanout-message",
    )
    # Simulate the second deployment arriving through legacy metadata after the
    # global index was created; migration must backfill it after dropping that index.
    _insert_legacy_live_signal(
        database,
        row_id="dep-2-signal",
        deployment_id="dep-2",
        discord_message_id=None,
    )
    with _db_core.ENGINE.begin() as connection:
        connection.execute(
            text("UPDATE live_signals SET metadata = :metadata WHERE id = 'dep-2-signal'"),
            {"metadata": json.dumps({"discord_message_id": "fanout-message"})},
        )

    _run_legacy_live_signal_migration(database)

    with _db_core.ENGINE.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT deployment_id, discord_message_id FROM live_signals ORDER BY deployment_id"
            )
        ).fetchall()
    assert rows == [("dep-1", "fanout-message"), ("dep-2", "fanout-message")]


def test_migration_fails_closed_for_duplicate_composite_claim(isolated_db):
    database = isolated_db
    _legacy_live_signal_table(database)
    _insert_legacy_live_signal(
        database,
        row_id="duplicate-a",
        deployment_id="dep-1",
        discord_message_id="duplicate-message",
    )
    _insert_legacy_live_signal(
        database,
        row_id="duplicate-b",
        deployment_id="dep-1",
        discord_message_id=None,
    )
    with _db_core.ENGINE.begin() as connection:
        connection.execute(
            text("UPDATE live_signals SET metadata = :metadata WHERE id = 'duplicate-b'"),
            {"metadata": json.dumps({"discord_message_id": "duplicate-message"})},
        )

    with pytest.raises(RuntimeError, match="No rows were deleted"):
        _run_legacy_live_signal_migration(database)

    with _db_core.ENGINE.connect() as connection:
        foreign_keys_enabled = int(
            connection.execute(text("PRAGMA foreign_keys")).scalar_one()
        )
        row_count = connection.execute(
            text("SELECT COUNT(*) FROM live_signals")
        ).scalar_one()
        rolled_back_claim = connection.execute(
            text(
                "SELECT discord_message_id FROM live_signals WHERE id = 'duplicate-b'"
            )
        ).scalar_one()
        legacy_table_count = connection.execute(
            text(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
                "AND name = 'live_signals__discord_legacy'"
            )
        ).scalar_one()
    assert foreign_keys_enabled == 1
    assert row_count == 2
    assert rolled_back_claim is None
    assert legacy_table_count == 0
    assert _discord_unique_indexes(database) == {
        "uq_live_signals_discord_msg_id": ["discord_message_id"]
    }


def test_migration_rebuilds_table_backed_global_unique_constraint(isolated_db):
    database = isolated_db
    _legacy_live_signal_table(database, table_unique=True)
    _insert_legacy_live_signal(
        database,
        row_id="dep-1-signal",
        deployment_id="dep-1",
        discord_message_id="table-unique",
    )

    _run_legacy_live_signal_migration(database)
    _insert_legacy_live_signal(
        database,
        row_id="dep-2-signal",
        deployment_id="dep-2",
        discord_message_id="table-unique",
    )

    assert _discord_unique_indexes(database) == {
        "uq_live_signals_deployment_discord_msg": [
            "deployment_id",
            "discord_message_id",
        ]
    }
    with _db_core.ENGINE.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id, deployment_id, discord_message_id FROM live_signals "
                "ORDER BY deployment_id"
            )
        ).fetchall()
    assert rows == [
        ("dep-1-signal", "dep-1", "table-unique"),
        ("dep-2-signal", "dep-2", "table-unique"),
    ]


def test_migration_rebuild_preserves_live_execution_foreign_key(isolated_db):
    database = isolated_db
    _legacy_live_signal_table(database, table_unique=True)
    _insert_legacy_live_signal(
        database,
        row_id="signal-with-execution",
        deployment_id="dep-1",
        discord_message_id="fk-message",
    )
    with _db_core.ENGINE.begin() as connection:
        # Replaces the fixture's table: the point is a minimal legacy one whose only feature is the
        # child foreign key the rebuild must not rewrite.
        connection.execute(text("DROP TABLE IF EXISTS live_executions"))
        connection.execute(
            text(
                "CREATE TABLE live_executions ("
                "id TEXT PRIMARY KEY, signal_id TEXT NOT NULL, "
                "FOREIGN KEY(signal_id) REFERENCES live_signals(id))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO live_executions (id, signal_id) "
                "VALUES ('execution-1', 'signal-with-execution')"
            )
        )

    with _db_core.ENGINE.connect() as connection:
        foreign_keys_before = int(
            connection.execute(text("PRAGMA foreign_keys")).scalar_one()
        )

    _run_legacy_live_signal_migration(database)
    _run_legacy_live_signal_migration(database)

    with _db_core.ENGINE.connect() as connection:
        foreign_keys_after = int(
            connection.execute(text("PRAGMA foreign_keys")).scalar_one()
        )
        foreign_keys = connection.execute(
            text("PRAGMA foreign_key_list('live_executions')")
        ).fetchall()
        violations = connection.execute(text("PRAGMA foreign_key_check")).fetchall()
        execution = connection.execute(
            text("SELECT id, signal_id FROM live_executions")
        ).one()
    assert foreign_keys_before == 1
    assert foreign_keys_after == foreign_keys_before
    assert {str(row[2]) for row in foreign_keys} == {"live_signals"}
    assert violations == []
    assert execution == ("execution-1", "signal-with-execution")


def _concurrent_discord_claims(database: Any, deployments: list[str]) -> list[tuple[str, bool]]:
    def persist(deployment_id: str) -> tuple[str, bool]:
        signal = LiveSignal(
            deployment_id=deployment_id,
            symbol="EURUSD",
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
            metadata={"discord_message_id": "concurrent-message"},
        )
        return save_live_signal(signal)

    _db_core.init_db()
    with ThreadPoolExecutor(max_workers=len(deployments)) as executor:
        return list(executor.map(persist, deployments))


def test_concurrent_discord_claim_is_atomic_within_deployment(isolated_db):
    database = isolated_db
    results = _concurrent_discord_claims(database, ["dep-1", "dep-1"])

    assert sorted(created for _signal_id, created in results) == [False, True]
    assert len({signal_id for signal_id, _created in results}) == 1


def test_concurrent_discord_claims_are_independent_across_deployments(isolated_db):
    database = isolated_db
    results = _concurrent_discord_claims(database, ["dep-1", "dep-2"])

    assert [created for _signal_id, created in results] == [True, True]
    assert len({signal_id for signal_id, _created in results}) == 2


def test_ctrader_reconciliation_candidates_include_partially_executed_signal(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "ctrader")
    create_live_deployment(deployment)
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"broker_order_id": "45678"},
    )
    save_live_signal(signal)
    save_live_execution(
        LiveExecution(
            signal_id=signal.id,
            actual_price=1.1,
            filled_qty=0.5,
            commission=0.0,
            timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
            broker_order_id="45678",
            dedupe_key="ctrader:deal:1",
        )
    )

    assert str(signal.id) in list_live_signal_ids_for_reconciliation("acc-1")


def test_reconciliation_candidates_are_scoped_to_account(isolated_db):
    _database = isolated_db
    deployment_a = _deployment()
    deployment_b = LiveDeploymentConfig(
        **{**deployment_a.model_dump(), "id": str(uuid4()), "account_id": "acc-2"}
    )
    ensure_live_account("acc-1", "ctrader")
    ensure_live_account("acc-2", "ctrader")
    create_live_deployment(deployment_a)
    create_live_deployment(deployment_b)

    signal_a = LiveSignal(
        deployment_id=str(deployment_a.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
    )
    signal_b = LiveSignal(
        deployment_id=str(deployment_b.id),
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
    )
    save_live_signal(signal_a)
    save_live_signal(signal_b)

    assert list_live_signal_ids_for_reconciliation("acc-1") == [str(signal_a.id)]
    assert list_live_signal_ids_for_reconciliation("acc-2") == [str(signal_b.id)]
    assert list_live_signal_ids_for_reconciliation("") == []


def test_reconciliation_candidates_support_keyset_pagination(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "alpaca")
    create_live_deployment(deployment)
    timestamps = [
        datetime(2026, 7, 15, 10, minute, tzinfo=timezone.utc)
        for minute in range(5)
    ]
    signals = []
    for timestamp in timestamps:
        signal = LiveSignal(
            deployment_id=str(deployment.id),
            symbol="AAPL",
            action="buy",
            theoretical_price=200.0,
            timestamp=timestamp,
        )
        save_live_signal(signal)
        signals.append(signal)

    first_page = list_live_signal_ids_for_reconciliation("acc-1", limit=2)
    first_cursor = get_live_signal_reconciliation_cursor(first_page[-1])
    second_page = list_live_signal_ids_for_reconciliation(
        "acc-1", limit=2, before=first_cursor
    )
    second_cursor = get_live_signal_reconciliation_cursor(second_page[-1])
    third_page = list_live_signal_ids_for_reconciliation(
        "acc-1", limit=2, before=second_cursor
    )

    assert first_page == [str(signals[4].id), str(signals[3].id)]
    assert second_page == [str(signals[2].id), str(signals[1].id)]
    assert third_page == [str(signals[0].id)]
    assert len(set(first_page + second_page + third_page)) == 5


def test_reconciliation_keyset_is_stable_when_newer_signal_arrives(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "alpaca")
    create_live_deployment(deployment)
    shared_timestamp = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
    original_ids = []
    for _ in range(4):
        signal = LiveSignal(
            deployment_id=str(deployment.id),
            symbol="AAPL",
            action="buy",
            theoretical_price=200.0,
            timestamp=shared_timestamp,
        )
        save_live_signal(signal)
        original_ids.append(str(signal.id))

    first_page = list_live_signal_ids_for_reconciliation("acc-1", limit=2)
    first_cursor = get_live_signal_reconciliation_cursor(first_page[-1])
    newer_signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=201.0,
        timestamp=shared_timestamp + timedelta(minutes=1),
    )
    save_live_signal(newer_signal)
    second_page = list_live_signal_ids_for_reconciliation(
        "acc-1", limit=2, before=first_cursor
    )

    assert first_page + second_page == sorted(original_ids, reverse=True)
    assert str(newer_signal.id) not in second_page
    assert len(set(first_page + second_page)) == 4


def test_save_live_execution_is_durable(isolated_db):
    """Kills mutant: removing the commit (fills silently rolled back)."""
    _database = isolated_db
    signal = _persist_signal(isolated_db)
    execution = LiveExecution(
        signal_id=signal.id,
        actual_price=100.5,
        filled_qty=10.0,
        commission=0.1,
        timestamp=datetime.now(timezone.utc),
        broker_order_id="bo-1",
        dedupe_key="alpaca:exec:e-1",
    )

    assert save_live_execution(execution) is True

    with _db_core.get_session() as session:
        rows = session.exec(select(LiveExecutionModel)).all()
    assert len(rows) == 1
    assert rows[0].filled_qty == 10.0
    assert rows[0].dedupe_key == "alpaca:exec:e-1"


def test_save_live_execution_skips_duplicate_dedupe_key(isolated_db):
    database = isolated_db
    signal = _persist_signal(database)

    def _execution() -> LiveExecution:
        return LiveExecution(
            signal_id=signal.id,
            actual_price=100.5,
            filled_qty=10.0,
            commission=0.0,
            timestamp=datetime.now(timezone.utc),
            broker_order_id="bo-1",
            dedupe_key="alpaca:exec:dup",
        )

    assert save_live_execution(_execution()) is True
    assert save_live_execution(_execution()) is False

    with _db_core.get_session() as session:
        rows = session.exec(select(LiveExecutionModel)).all()
    assert len(rows) == 1


def test_live_signal_timestamp_lookup_normalizes_to_utc(isolated_db):
    _database = isolated_db

    assert get_live_signal_timestamp("") is None
    assert get_live_signal_timestamp(str(uuid4())) is None

    # Deliberately naive: this is the timestamp the normalisation under test
    # exists to stamp, so the fixture has to stay naive.
    naive_timestamp = datetime(2026, 7, 15, 10, 30)  # noqa: DTZ001
    naive_signal = LiveSignal(
        deployment_id="dep-naive",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=naive_timestamp,
        metadata={},
    )
    save_live_signal(naive_signal)
    assert get_live_signal_timestamp(str(naive_signal.id)) == naive_timestamp.replace(
        tzinfo=timezone.utc
    )

    plus_two = timezone(timedelta(hours=2))
    aware_signal = LiveSignal(
        deployment_id="dep-aware",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 12, 30, tzinfo=plus_two),
        metadata={},
    )
    save_live_signal(aware_signal)
    assert get_live_signal_timestamp(str(aware_signal.id)) == datetime(
        2026, 7, 15, 10, 30, tzinfo=timezone.utc
    )


def test_broker_order_id_roundtrip_and_missing_execution_lookup(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "ctrader")
    create_live_deployment(deployment)
    signal = LiveSignal(
        deployment_id=str(deployment.id), symbol="AAPL", action="buy",
        theoretical_price=100.0, timestamp=datetime.now(timezone.utc), metadata={},
    )
    save_live_signal(signal)

    assert set_live_signal_broker_order_id(str(signal.id), "bo-42") is True
    assert set_live_signal_broker_order_id(str(signal.id), "bo-42") is True
    assert set_live_signal_broker_order_id(str(signal.id), "bo-43") is False
    assert get_live_signal_broker_order_id(str(signal.id)) == "bo-42"
    assert find_live_signal_id_by_broker_order_id("acc-1", "bo-42") == str(signal.id)
    assert find_live_signal_id_by_broker_order_id("acc-1", "missing") is None

    # Signal has no execution yet -> reported for reconciliation.
    assert list_live_signal_ids_missing_executions() == [str(signal.id)]

    save_live_execution(
        LiveExecution(
            signal_id=signal.id,
            actual_price=100.0,
            filled_qty=1.0,
            commission=0.0,
            timestamp=datetime.now(timezone.utc),
            broker_order_id="bo-42",
            dedupe_key=None,
        )
    )
    assert list_live_signal_ids_missing_executions() == []


def test_live_execution_filled_qty_sum_tracks_partial_events(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "alpaca")
    create_live_deployment(deployment)
    signal = LiveSignal(
        deployment_id=str(deployment.id), symbol="AAPL", action="buy",
        theoretical_price=100.0, timestamp=datetime.now(timezone.utc), metadata={},
    )
    save_live_signal(signal)
    for index, qty in enumerate((1.0, 1.5), start=1):
        save_live_execution(
            LiveExecution(
                signal_id=signal.id,
                actual_price=100.0 + index,
                filled_qty=qty,
                commission=0.0,
                timestamp=datetime.now(timezone.utc),
                broker_order_id="bo-partial",
                dedupe_key=f"alpaca:exec:partial-{index}",
            )
        )

    assert get_live_signal_filled_qty(str(signal.id)) == pytest.approx(2.5)
    assert get_live_signal_filled_qty(str(uuid4())) == 0.0


def test_live_execution_cumulative_cap_rejects_delayed_duplicate_fill(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "alpaca")
    create_live_deployment(deployment)
    signal = LiveSignal(
        deployment_id=str(deployment.id), symbol="AAPL", action="buy",
        theoretical_price=100.0, timestamp=datetime.now(timezone.utc), metadata={},
    )
    save_live_signal(signal)
    reconciled = LiveExecution(
        signal_id=signal.id,
        actual_price=101.0,
        filled_qty=3.0,
        commission=0.0,
        timestamp=datetime.now(timezone.utc),
        broker_order_id="bo-capped",
        dedupe_key="alpaca:order:bo-capped:reconciled:3.0",
    )
    delayed_stream = LiveExecution(
        signal_id=signal.id,
        actual_price=100.0,
        filled_qty=1.0,
        commission=0.0,
        timestamp=datetime.now(timezone.utc),
        broker_order_id="bo-capped",
        dedupe_key="alpaca:exec:delayed-first-fill",
    )

    assert save_live_execution_up_to_cumulative(reconciled, 3.0) == pytest.approx(3.0)
    assert save_live_execution_up_to_cumulative(delayed_stream, 1.0) == 0.0
    assert save_live_execution_up_to_cumulative(delayed_stream, 3.0) == 0.0
    assert get_live_signal_filled_qty(str(signal.id)) == pytest.approx(3.0)


def test_live_execution_cumulative_propagates_unrelated_integrity_error(isolated_db, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    database = isolated_db
    signal = _persist_signal(database)
    execution = LiveExecution(
        signal_id=signal.id,
        actual_price=100.0,
        filled_qty=1.0,
        commission=0.0,
        timestamp=datetime.now(timezone.utc),
        broker_order_id="bo-integrity",
        dedupe_key="alpaca:exec:integrity",
    )

    def _raise(*_args, **_kwargs):
        raise IntegrityError("INSERT", {}, Exception("CHECK failed"))

    monkeypatch.setattr("live_runner.ledger.store._insert_live_execution_locked", _raise)
    with pytest.raises(IntegrityError):
        save_live_execution_up_to_cumulative(execution, 1.0)


def test_live_execution_cumulative_cap_serializes_concurrent_writers(isolated_db):
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "alpaca")
    create_live_deployment(deployment)
    signal = LiveSignal(
        deployment_id=str(deployment.id), symbol="AAPL", action="buy",
        theoretical_price=100.0, timestamp=datetime.now(timezone.utc), metadata={},
    )
    save_live_signal(signal)

    def _persist(index: int) -> float:
        return save_live_execution_up_to_cumulative(
            LiveExecution(
                signal_id=signal.id,
                actual_price=100.0 + index,
                filled_qty=3.0,
                commission=0.0,
                timestamp=datetime.now(timezone.utc),
                broker_order_id="bo-concurrent-cap",
                dedupe_key=f"alpaca:concurrent:{index}",
            ),
            3.0,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(_persist, (1, 2)))

    assert sorted(results) == [0.0, 3.0]
    assert get_live_signal_filled_qty(str(signal.id)) == pytest.approx(3.0)


def test_broker_order_id_lookup_is_scoped_to_account(isolated_db):
    _database = isolated_db
    deployment_a = _deployment()
    deployment_b = LiveDeploymentConfig(
        **{**deployment_a.model_dump(), "id": str(uuid4()), "account_id": "acc-2"}
    )
    ensure_live_account("acc-1", "ctrader")
    ensure_live_account("acc-2", "ctrader")
    create_live_deployment(deployment_a)
    create_live_deployment(deployment_b)
    signal_a = LiveSignal(
        deployment_id=str(deployment_a.id), symbol="EURUSD", action="buy",
        theoretical_price=1.1, timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={},
    )
    signal_b = LiveSignal(
        deployment_id=str(deployment_b.id), symbol="EURUSD", action="sell",
        theoretical_price=1.2, timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
        metadata={},
    )
    save_live_signal(signal_a)
    save_live_signal(signal_b)
    assert set_live_signal_broker_order_id(str(signal_a.id), "45678") is True
    assert set_live_signal_broker_order_id(str(signal_b.id), "45678") is True

    assert find_live_signal_id_by_broker_order_id("acc-1", "45678") == str(signal_a.id)
    assert find_live_signal_id_by_broker_order_id("acc-2", "45678") == str(signal_b.id)
    assert find_live_signal_id_by_broker_order_id("", "45678") is None


def test_broker_order_id_lookup_fails_closed_on_ambiguous_match(isolated_db):
    """``broker_order_id`` is indexed, not unique: two signals on one account
    can share it (a recovered duplicate, a broker-side id reuse). Picking the
    newest would attribute a fill to a possibly-wrong signal, so the lookup
    returns None and callers take their unresolved path instead."""
    _database = isolated_db
    deployment = _deployment()
    ensure_live_account("acc-1", "ctrader")
    create_live_deployment(deployment)
    signal_a = LiveSignal(
        deployment_id=str(deployment.id), symbol="EURUSD", action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={},
    )
    signal_b = LiveSignal(
        deployment_id=str(deployment.id), symbol="EURUSD", action="sell",
        theoretical_price=1.2,
        timestamp=datetime(2026, 7, 15, 10, 1, tzinfo=timezone.utc),
        metadata={},
    )
    save_live_signal(signal_a)
    save_live_signal(signal_b)
    assert set_live_signal_broker_order_id(str(signal_a.id), "99999") is True
    assert set_live_signal_broker_order_id(str(signal_b.id), "99999") is True

    assert find_live_signal_id_by_broker_order_id("acc-1", "99999") is None


def test_alpaca_partial_fill_persists_event_qty_not_cumulative(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    saved: list[tuple[LiveExecution, float]] = []

    def _capture(execution: LiveExecution, cumulative_qty: float) -> float:
        saved.append((execution, cumulative_qty))
        return execution.filled_qty

    monkeypatch.setattr(module, "save_live_execution_up_to_cumulative", _capture)
    # The fill pipeline is under test, not attribution: this UUID names no
    # persisted signal, so the stream's unknown-signal guard would flag it.
    monkeypatch.setattr(module, "get_live_signal_metadata", lambda _sid: {})
    monkeypatch.setattr(
        module, "get_live_signal_account_id", lambda _sid: adapter.account_id
    )

    signal_id = str(uuid4())
    update = _alpaca_stream_update(
        event="partial_fill",
        qty=100.0,  # per-event quantity
        price=50.0,
        execution_id="exec-9",
        order_id=_alpaca_order_id("partial-fill"),
        client_order_id=signal_id,
        filled_qty=3500.0,  # cumulative - must NOT be persisted
        filled_avg_price=49.9,
        order_qty=3600.0,  # the order's requested qty, distinct from cumulative
        status=OrderStatus.PARTIALLY_FILLED,
    )

    asyncio.run(adapter._on_trade_update(update))

    assert len(saved) == 1
    assert saved[0][0].filled_qty == 100.0
    assert saved[0][0].requested_qty == 3600.0
    assert saved[0][0].dedupe_key == "alpaca:exec:exec-9"
    assert saved[0][0].broker_order_id == _alpaca_order_id("partial-fill")
    assert saved[0][1] == 3500.0


@pytest.mark.parametrize("broker_order_id", [None, "", "   ", 0, "0", False])
def test_alpaca_stream_rejects_missing_or_nonpositive_order_id(
    monkeypatch, broker_order_id
) -> None:
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    update = _alpaca_stream_update(
        event="fill",
        qty=1.0,
        price=50.0,
        execution_id="exec-invalid-id",
        order_id=broker_order_id,
        client_order_id=str(uuid4()),
        filled_qty=1.0,
        filled_avg_price=50.0,
    )
    monkeypatch.setattr(
        module,
        "save_live_execution",
        lambda _execution: pytest.fail("invalid stream order id must not be persisted"),
    )
    monkeypatch.setattr(
        module,
        "save_live_execution_up_to_cumulative",
        lambda _execution, _cumulative: pytest.fail(
            "invalid stream order id must not be persisted"
        ),
    )

    asyncio.run(adapter._on_trade_update(update))


def test_alpaca_delayed_stream_fill_is_reported_as_duplicate(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    output = io.StringIO()
    stdout_handler = next(
        handler
        for handler in module.logger.handlers
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
    )
    monkeypatch.setattr(stdout_handler, "stream", output)
    monkeypatch.setattr(
        module, "save_live_execution_up_to_cumulative", lambda _execution, _cumulative: 0.0
    )
    # The fill pipeline is under test, not attribution: this UUID names no
    # persisted signal, so the stream's unknown-signal guard would flag it.
    monkeypatch.setattr(module, "get_live_signal_metadata", lambda _sid: {})
    monkeypatch.setattr(
        module, "get_live_signal_account_id", lambda _sid: adapter.account_id
    )
    update = _alpaca_stream_update(
        event="fill",
        qty=1.0,
        price=50.0,
        execution_id="exec-delayed",
        order_id=_alpaca_order_id("delayed"),
        client_order_id=str(uuid4()),
        filled_qty=3.0,
        filled_avg_price=50.0,
    )

    asyncio.run(adapter._on_trade_update(update))

    records = [
        json.loads(line)
        for line in output.getvalue().splitlines()
        if line.strip()
    ]
    assert any(
        record.get("message") == "Skipped duplicate Alpaca execution fill"
        for record in records
    )


def test_alpaca_partial_fill_without_event_qty_is_skipped(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    update = _alpaca_stream_update(
        event="partial_fill",
        order_id=_alpaca_order_id("no-event-qty"),
        client_order_id=str(uuid4()),
        filled_qty=3500.0,
        filled_avg_price=49.9,
        order_qty=3600.0,
        status=OrderStatus.PARTIALLY_FILLED,
    )

    asyncio.run(adapter._on_trade_update(update))

    assert saved == []


def test_alpaca_reconcile_backfills_missing_fill(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="alpaca-acc-1"
    )
    signal_id = str(uuid4())
    queried: list[tuple[str, int]] = []
    monkeypatch.setattr(
        module,
        "list_live_signal_ids_for_reconciliation",
        lambda account_id, limit: queried.append((account_id, limit)) or [signal_id],
    )
    monkeypatch.setattr(module, "get_live_signal_filled_qty", lambda _signal_id: 0.0)
    # The broker order id is persisted, so the reconcile fetches the parent
    # with ``GetOrderByIdRequest(nested=True)`` - the only read that reports
    # a bracket's legs (#144). The flat ``get_order_by_id`` would return the
    # parent legless and a silent switch to it must fail here.
    monkeypatch.setattr(
        module,
        "get_live_signal_broker_order_id",
        lambda _sid: _alpaca_order_id("reconcile-fill"),
    )
    saved: list[tuple[LiveExecution, float]] = []
    save_kwargs: list[dict] = []
    monkeypatch.setattr(
        module,
        "save_live_execution_up_to_cumulative",
        lambda e, cumulative, **kwargs: (
            saved.append((e, cumulative)) or save_kwargs.append(kwargs) or e.filled_qty
        ),
    )

    client = FakeAlpacaTradingClient(
        orders=[
            FakeAlpacaOrder(
                id=_alpaca_order_id("reconcile-fill"),
                client_order_id=signal_id,
                symbol="AAPL",
                side=OrderSide.BUY,
                qty=25.0,
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                submitted_at=datetime.now(timezone.utc),
                filled_at=datetime.now(timezone.utc),
                filled_qty=25.0,
                filled_avg_price=101.5,
            )
        ]
    )
    adapter._trading_client = client

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 1
    assert queried == [("alpaca-acc-1", 200)]
    (order_id, request), = client.order_by_id_calls
    assert order_id == _alpaca_order_id("reconcile-fill")
    assert request.nested is True
    assert saved[0][0].filled_qty == 25.0
    assert saved[0][0].broker_order_id == _alpaca_order_id("reconcile-fill")
    assert saved[0][0].dedupe_key == (
        f"alpaca:order:{_alpaca_order_id('reconcile-fill')}:reconciled:25.0"
    )
    assert str(saved[0][0].signal_id) == signal_id
    assert saved[0][1] == 25.0
    # #124: the broker's cumulative average goes to the save, which derives the remainder price.
    assert save_kwargs == [{"cumulative_avg_price": 101.5}]


def test_alpaca_reconcile_pages_past_candidate_limit(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="alpaca-acc-1"
    )
    signal_ids = [str(uuid4()) for _ in range(5)]
    cursors = {
        signal_id: (datetime(2026, 7, 15, 10, minute, tzinfo=timezone.utc), signal_id)
        for minute, signal_id in enumerate(signal_ids)
    }
    queried: list[tuple[str, int, tuple[datetime, str] | None]] = []

    def list_page(account_id, limit, *, before=None):
        queried.append((account_id, limit, before))
        if before is None:
            return signal_ids[:2]
        if before == cursors[signal_ids[1]]:
            return signal_ids[2:4]
        if before == cursors[signal_ids[3]]:
            return signal_ids[4:]
        return []

    monkeypatch.setattr(module, "list_live_signal_ids_for_reconciliation", list_page)
    monkeypatch.setattr(
        module,
        "get_live_signal_reconciliation_cursor",
        lambda signal_id: cursors[signal_id],
        raising=False,
    )
    monkeypatch.setattr(module, "get_live_signal_filled_qty", lambda _signal_id: 0.0)
    monkeypatch.setattr(
        module,
        "save_live_execution_up_to_cumulative",
        lambda execution, _cap, **_kwargs: execution.filled_qty,
    )
    client = FakeAlpacaTradingClient(
        orders=[
            FakeAlpacaOrder(
                id=_alpaca_order_id(signal_id),
                client_order_id=signal_id,
                symbol="AAPL",
                side=OrderSide.BUY,
                qty=1.0,
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                submitted_at=datetime.now(timezone.utc),
                filled_at=datetime.now(timezone.utc),
                filled_qty=1.0,
                filled_avg_price=200.0,
            )
            for signal_id in signal_ids
        ]
    )
    adapter._trading_client = client

    recovered = asyncio.run(adapter.reconcile_executions(max_signals=2))

    assert recovered == 5
    assert client.order_by_client_id_calls == signal_ids
    assert queried == [
        ("alpaca-acc-1", 2, None),
        ("alpaca-acc-1", 2, cursors[signal_ids[1]]),
        ("alpaca-acc-1", 2, cursors[signal_ids[3]]),
    ]


def test_alpaca_reconcile_backfills_only_missing_partial_fill_delta(monkeypatch):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="alpaca-acc-1"
    )
    signal_id = str(uuid4())
    queried: list[tuple[str, int]] = []
    monkeypatch.setattr(
        module,
        "list_live_signal_ids_for_reconciliation",
        lambda account_id, limit: queried.append((account_id, limit)) or [signal_id],
        raising=False,
    )
    monkeypatch.setattr(
        module, "get_live_signal_filled_qty", lambda _signal_id: 1.0, raising=False
    )
    saved: list[tuple[LiveExecution, float]] = []
    save_kwargs: list[dict] = []
    monkeypatch.setattr(
        module,
        "save_live_execution_up_to_cumulative",
        lambda e, cumulative, **kwargs: (
            saved.append((e, cumulative)) or save_kwargs.append(kwargs) or e.filled_qty
        ),
    )
    adapter._trading_client = FakeAlpacaTradingClient(
        orders=[
            FakeAlpacaOrder(
                id=_alpaca_order_id("partial-recovery"),
                client_order_id=signal_id,
                symbol="AAPL",
                side=OrderSide.BUY,
                qty=3.0,
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                submitted_at=datetime.now(timezone.utc),
                filled_at=datetime.now(timezone.utc),
                filled_qty=3.0,
                filled_avg_price=101.5,
            )
        ]
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert queried == [("alpaca-acc-1", 200)]
    assert recovered == 1
    assert len(saved) == 1
    assert saved[0][0].filled_qty == pytest.approx(2.0)
    assert saved[0][0].dedupe_key == (
        f"alpaca:order:{_alpaca_order_id('partial-recovery')}:reconciled:3.0"
    )
    assert saved[0][1] == 3.0
    assert save_kwargs == [{"cumulative_avg_price": 101.5}]


@pytest.mark.parametrize("local_filled_qty", [3.0, 4.0])
def test_alpaca_reconcile_skips_non_positive_partial_fill_delta(
    monkeypatch, local_filled_qty
):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(
        api_key="k", secret_key="s", paper=True, account_id="alpaca-acc-1"
    )
    signal_id = str(uuid4())
    monkeypatch.setattr(
        module,
        "list_live_signal_ids_for_reconciliation",
        lambda _account_id, _limit: [signal_id],
    )
    monkeypatch.setattr(
        module, "get_live_signal_filled_qty", lambda _signal_id: local_filled_qty
    )
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)
    adapter._trading_client = FakeAlpacaTradingClient(
        orders=[
            FakeAlpacaOrder(
                id=_alpaca_order_id("no-delta"),
                client_order_id=signal_id,
                symbol="AAPL",
                side=OrderSide.BUY,
                qty=3.0,
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                submitted_at=datetime.now(timezone.utc),
                filled_at=datetime.now(timezone.utc),
                filled_qty=3.0,
                filled_avg_price=101.5,
            )
        ]
    )

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 0
    assert saved == []


# ── cTrader adapter specific tests ──────────────────────────────────────────────


def test_ctrader_fill_fallback_lookup_uses_canonical_account_scope(monkeypatch):
    module, adapter = _make_ctrader_adapter()
    adapter.account_config_id = "local-account-123"
    _m, mm = _ctrader_messages()
    queried: list[tuple[str, str]] = []
    monkeypatch.setattr(
        module,
        "find_live_signal_id_by_broker_order_id",
        lambda account_id, order_id: queried.append((account_id, order_id)) or None,
    )
    event = _ctrader_exec_event(
        order=_ctrader_order_proto(order_id=45678),
        execution_type=mm.ProtoOAExecutionType.ORDER_FILLED,
    )

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(event))

    # The order-id fallback runs once to backfill an empty clientOrderId and
    # again for exit-signal attribution; every call must use the canonical
    # account scope, never a deployment-local id.
    assert queried
    assert set(queried) == {("local-account-123", "45678")}


def test_ctrader_reconcile_backfills_missing_fill(monkeypatch):
    """cTrader reconcile_executions backfills fills for signals with broker_order_id."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._authenticated = True
    signal_id = str(uuid4())

    queried_scopes: list[tuple[str, int]] = []
    monkeypatch.setattr(
        module,
        "list_live_signal_ids_for_reconciliation",
        lambda account_id, limit: queried_scopes.append((account_id, limit)) or [signal_id],
    )
    monkeypatch.setattr(
        module, "get_live_signal_broker_order_id", lambda _sid: "45678"
    )
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    # The broker's book holds the order and its fill; OrderDetails answers
    # both, exactly as the real API does for a known order id.
    adapter._symbol_name_to_id = {"EURUSD": 1}
    _m, mm = _ctrader_messages()
    broker = FakeCTraderBroker(
        account_id=123,
        symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
        mark_prices={"EURUSD": 1.1},
    )
    _seed_ctrader_order(
        broker,
        _ctrader_order_proto(order_id=45678, symbol_id=1),
        symbol_name="EURUSD",
        symbol_id=1,
    )
    broker.deals.append(
        _ctrader_deal_proto(
            deal_id=999,
            order_id=45678,
            symbol_id=1,
            filled_volume=5_000_000,
            execution_price=1.2345,
            execution_ms=1_700_000_000_000,
            deal_status=mm.ProtoOADealStatus.FILLED,
        )
    )

    async def _send(request: Any, **_kwargs: Any) -> Any:
        return broker.handle(request)

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]
    adapter._send_request = _send  # type: ignore[assignment]

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 1
    assert len(saved) == 1
    # Unit contract: filled_qty is persisted in qty units (broker volume / 1000).
    assert saved[0].filled_qty == pytest.approx(5000.0)
    assert saved[0].broker_order_id == "45678"
    assert saved[0].dedupe_key == "ctrader:deal:999"
    assert queried_scopes == [("123", 200)]


def test_ctrader_reconcile_pages_past_candidate_limit(monkeypatch):
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._authenticated = True
    signal_ids = [str(uuid4()) for _ in range(5)]
    cursors = {
        signal_id: (datetime(2026, 7, 15, 10, minute, tzinfo=timezone.utc), signal_id)
        for minute, signal_id in enumerate(signal_ids)
    }
    queried: list[tuple[str, int, tuple[datetime, str] | None]] = []

    def list_page(account_id, limit, *, before=None):
        queried.append((account_id, limit, before))
        if before is None:
            return signal_ids[:2]
        if before == cursors[signal_ids[1]]:
            return signal_ids[2:4]
        if before == cursors[signal_ids[3]]:
            return signal_ids[4:]
        return []

    monkeypatch.setattr(module, "list_live_signal_ids_for_reconciliation", list_page)
    monkeypatch.setattr(
        module,
        "get_live_signal_reconciliation_cursor",
        lambda signal_id: cursors[signal_id],
        raising=False,
    )
    order_ids = {signal_id: str(45000 + index) for index, signal_id in enumerate(signal_ids)}
    monkeypatch.setattr(
        module, "get_live_signal_broker_order_id", lambda signal_id: order_ids[signal_id]
    )

    _m, _mm = _ctrader_messages()
    broker = FakeCTraderBroker(
        account_id=123,
        symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
        mark_prices={"EURUSD": 1.1},
    )
    requested_order_ids: list[int] = []

    async def _send(request: Any, **_kwargs: Any) -> Any:
        if isinstance(request, _m.ProtoOAOrderDetailsReq):
            requested_order_ids.append(request.orderId)
        return broker.handle(request)

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]

    recovered = asyncio.run(adapter.reconcile_executions(max_signals=2))

    assert recovered == 0
    assert requested_order_ids == [int(order_ids[signal_id]) for signal_id in signal_ids]
    assert queried == [
        ("123", 2, None),
        ("123", 2, cursors[signal_ids[1]]),
        ("123", 2, cursors[signal_ids[3]]),
    ]


def test_ctrader_reconcile_recovers_accepted_order_before_local_id_persistence(monkeypatch):
    """Restart recovery finds an accepted order by the stable signal client id."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._authenticated = True
    signal_id = str(uuid4())
    signal_timestamp = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        module, "list_live_signal_ids_for_reconciliation", lambda _account_id, _limit: [signal_id]
    )
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(
        module,
        "get_live_signal_timestamp",
        lambda _sid: signal_timestamp,
        raising=False,
    )
    persisted_order_ids: list[tuple[str, str]] = []
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, *, submitted_at=None, acknowledged_at=None: (
            persisted_order_ids.append((sid, oid)) or True
        ),
    )
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    # The broker's book holds the accepted order inside the recovery window
    # and its fill deal; OrderList/OrderDetails answer them like the real API.
    # #80: fills scale per symbol — the fake deal carries its symbolId.
    adapter._symbol_name_to_id = {"EURUSD": 1}
    _m, mm = _ctrader_messages()
    open_ms = int(signal_timestamp.timestamp() * 1000)
    broker = FakeCTraderBroker(
        account_id=123,
        symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
        mark_prices={"EURUSD": 1.1},
    )
    _seed_ctrader_order(
        broker,
        _ctrader_order_proto(
            order_id=45678,
            client_order_id=signal_id,
            symbol_id=1,
            trade_side=mm.ProtoOATradeSide.BUY,
            order_status=mm.ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED,
            volume=5000,
            open_ms=open_ms,
        ),
        symbol_name="EURUSD",
        symbol_id=1,
    )
    broker.deals.append(
        _ctrader_deal_proto(
            deal_id=999,
            order_id=45678,
            symbol_id=1,
            filled_volume=5000,
            execution_price=1.2345,
            execution_ms=open_ms,
            deal_status=mm.ProtoOADealStatus.FILLED,
        )
    )

    requests: list[Any] = []

    async def _send(request: Any, **_kwargs: Any) -> Any:
        requests.append(request)
        return broker.handle(request)

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 1
    assert persisted_order_ids == [(signal_id, "45678")]
    assert adapter._order_id_to_signal_id == {45678: signal_id}
    order_requests = [
        request
        for request in requests
        if isinstance(request, (_m.ProtoOAOrderListReq, _m.ProtoOAOrderDetailsReq))
    ]
    assert len(order_requests) == 2
    lookup = order_requests[0]
    assert isinstance(lookup, _m.ProtoOAOrderListReq)
    assert lookup.ctidTraderAccountId == 123
    assert lookup.fromTimestamp < int(signal_timestamp.timestamp() * 1000)
    assert lookup.toTimestamp > int(signal_timestamp.timestamp() * 1000)
    assert saved[0].signal_id == UUID(signal_id)
    assert saved[0].broker_order_id == "45678"
    assert saved[0].dedupe_key == "ctrader:deal:999"
    # The old _send double refused any unexpected request type; keep that
    # guarantee explicit now that the fake answers every real request.
    assert not any(
        isinstance(request, (_m.ProtoOANewOrderReq, _m.ProtoOAClosePositionReq))
        for request in requests
    ), "reconcile must never submit or close orders"


def test_ctrader_discord_redelivery_uses_canonical_signal_without_resubmitting(monkeypatch):
    """A repeated Discord message with a new UUID must reuse the canonical order."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    canonical_signal_id = str(uuid4())
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0, "discord_message_id": "discord-123"},
    )

    async def _balance() -> tuple[float, float]:
        return 10_000.0, 10_000.0

    adapter.get_balance = _balance
    monkeypatch.setattr(
        module, "get_live_signal_broker_order_id",
        lambda sid: "45678" if sid == canonical_signal_id else "",
    )
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module, "save_live_signal", lambda _signal: (canonical_signal_id, False)
    )
    # The request build runs before the dedupe save; this test is about the
    # canonical-id recovery, not the wire request.
    monkeypatch.setattr(
        adapter,
        "_build_new_order_request",
        lambda _signal, *, symbol_id, volume, label=None: object(),
    )

    async def _unexpected_send(*_args, **_kwargs):
        raise AssertionError("Discord redelivery submitted a second broker order")

    adapter._send_request_with_refresh_retry = _unexpected_send

    assert asyncio.run(adapter.submit_order(signal, qty=1.0)) == "45678"
    assert adapter._order_id_to_signal_id == {45678: canonical_signal_id}


def test_ctrader_redelivery_with_persisted_order_id_needs_no_broker_connection(
    monkeypatch,
):
    """Local broker confirmation must short-circuit even while broker is unavailable."""
    module, adapter = _make_ctrader_adapter()
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0},
    )
    monkeypatch.setattr(
        module, "get_live_signal_broker_order_id", lambda _sid: "45678"
    )

    async def _unexpected_connect():
        raise AssertionError("persisted order redelivery attempted broker connection")

    adapter.connect = _unexpected_connect

    broker_order_id = asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert broker_order_id == "45678"
    assert adapter._order_id_to_signal_id == {45678: str(signal.id)}


def test_ctrader_redelivery_recovers_accepted_order_without_resubmitting(monkeypatch):
    """A persisted signal with an accepted broker order must not submit twice."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0},
    )

    async def _balance() -> tuple[float, float]:
        return 10_000.0, 10_000.0

    adapter.get_balance = _balance
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: None)
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(
        module,
        "get_live_signal_timestamp",
        lambda _sid: signal.timestamp,
        raising=False,
    )
    persisted_order_ids: list[tuple[str, str]] = []
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, *, submitted_at=None, acknowledged_at=None: (
            persisted_order_ids.append((sid, oid)) or True
        ),
    )

    # The broker's book holds the accepted order inside the recovery window;
    # OrderList answers it like the real API, and any NewOrderReq is a bug.
    _m, mm = _ctrader_messages()
    open_ms = int(signal.timestamp.timestamp() * 1000)
    broker = FakeCTraderBroker(
        account_id=123,
        symbols=[FakeCTraderSymbol.fx("EURUSD", 1)],
        mark_prices={"EURUSD": 1.1},
    )
    _seed_ctrader_order(
        broker,
        _ctrader_order_proto(
            order_id=45678,
            client_order_id=str(signal.id),
            symbol_id=1,
            trade_side=mm.ProtoOATradeSide.BUY,
            order_status=mm.ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED,
            volume=1000,
            open_ms=open_ms,
        ),
        symbol_name="EURUSD",
        symbol_id=1,
    )

    async def _send(request: Any, **_kwargs: Any) -> Any:
        if isinstance(request, _m.ProtoOANewOrderReq):
            raise AssertionError("redelivery submitted a duplicate broker order")
        return broker.handle(request)

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]

    broker_order_id = asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert broker_order_id == "45678"
    assert persisted_order_ids == [(str(signal.id), "45678")]
    assert adapter._order_id_to_signal_id == {45678: str(signal.id)}


def test_ctrader_submit_order_fails_closed_when_broker_id_is_missing(monkeypatch):
    """#77: an order response without a usable order id must raise, not
    return the success-shaped "" that downstream treats as accepted."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.15},
    )

    async def _balance() -> tuple[float, float]:
        return 10_000.0, 10_000.0

    adapter.get_balance = _balance
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: (str(signal.id), True))
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)

    _m, mm = _ctrader_messages()

    async def _send(request: Any, **_kwargs: Any) -> Any:
        assert isinstance(request, _m.ProtoOANewOrderReq)
        # An ack event that carries no order and no deal: no usable order id.
        return _ctrader_exec_event(
            execution_type=mm.ProtoOAExecutionType.ORDER_ACCEPTED
        )

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="no usable order id"):
        asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert adapter._order_id_to_signal_id == {}


def test_ctrader_submit_order_with_id_persists_and_returns_id(monkeypatch):
    """#77 companion: an order WITH an id still persists and returns it."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.15},
    )

    async def _balance() -> tuple[float, float]:
        return 10_000.0, 10_000.0

    adapter.get_balance = _balance
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: (str(signal.id), True))
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    persisted_order_ids: list[tuple[str, str]] = []
    persisted_stamps: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, *, submitted_at=None, acknowledged_at=None: (
            persisted_order_ids.append((sid, oid))
            or persisted_stamps.append((submitted_at, acknowledged_at))
            or True
        ),
    )

    _m, mm = _ctrader_messages()

    async def _send(request: Any, **_kwargs: Any) -> Any:
        assert isinstance(request, _m.ProtoOANewOrderReq)
        return _ctrader_exec_event(
            order=_ctrader_order_proto(
                order_id=45678, client_order_id=str(signal.id)
            ),
            execution_type=mm.ProtoOAExecutionType.ORDER_ACCEPTED,
        )

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]

    broker_order_id = asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert broker_order_id == "45678"
    assert persisted_order_ids == [(str(signal.id), "45678")]
    assert adapter._order_id_to_signal_id == {45678: str(signal.id)}
    assert all(
        isinstance(submitted, datetime) and isinstance(acknowledged, datetime)
        for submitted, acknowledged in persisted_stamps
    ), "submit/ack stamps must be real datetimes, not swallowed kwargs"


def test_ctrader_request_build_refusal_persists_no_signal_row(monkeypatch):
    """#337 cubic: a refusal while building the broker request (here: missing
    SL/TP) must happen BEFORE ``save_live_signal`` - a persisted row would read
    as "an order may exist" and route retries into recovery."""
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0},  # no stop_loss / take_profit
    )

    saved: list[LiveSignal] = []
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module,
        "save_live_signal",
        lambda saved_signal: saved.append(saved_signal) or (str(signal.id), True),
    )
    # Whole broker volume units, as the resolver always returns.
    monkeypatch.setattr(adapter, "_resolve_order_volume", lambda _signal: 1)

    with pytest.raises(ValueError, match="without"):
        asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert saved == []


def test_ctrader_accepted_order_fails_closed_when_local_id_persistence_fails(monkeypatch):
    """Broker acceptance must not be reported as durable when DB confirmation fails."""
    module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.2},
    )

    async def _balance() -> tuple[float, float]:
        return 10_000.0, 10_000.0

    adapter.get_balance = _balance
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: (str(signal.id), True))
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda _sid, _order_id, *, submitted_at=None, acknowledged_at=None: False,
    )

    _m, mm = _ctrader_messages()

    async def _send(request: Any, **_kwargs: Any) -> Any:
        assert isinstance(request, _m.ProtoOANewOrderReq)
        return _ctrader_exec_event(
            order=_ctrader_order_proto(
                order_id=45678, client_order_id=str(signal.id)
            ),
            execution_type=mm.ProtoOAExecutionType.ORDER_ACCEPTED,
        )

    adapter._send_request_with_refresh_retry = _send  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="persist cTrader broker order id"):
        asyncio.run(adapter.submit_order(signal, qty=1.0))

    assert adapter._order_id_to_signal_id == {}


def _seed_recovery_orders(
    broker: FakeCTraderBroker,
    specs: list[tuple[int, str, bool]],
) -> None:
    """Seed ``(order_id, client_order_id, closing)`` rows inside the window."""
    open_ms = int(datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
    for order_id, client_order_id, closing in specs:
        _seed_ctrader_order(
            broker,
            _ctrader_order_proto(
                order_id=order_id,
                client_order_id=client_order_id,
                closing=closing,
                open_ms=open_ms,
            ),
            symbol_name="EURUSD",
            symbol_id=1,
        )


@pytest.mark.parametrize(
    ("order_specs", "page_size"),
    [
        # No candidates at all.
        ([], 50),
        # Two orders claim the same client order id: ambiguous.
        ([(45678, "signal-1", False), (45679, "signal-1", False)], 50),
        # One match on a truncated page: the broker has more rows unseen.
        ([(45678, "signal-1", False), (45679, "other-signal", False)], 1),
    ],
)
def test_ctrader_order_recovery_fails_closed_when_match_is_not_unique(
    order_specs, page_size
):
    """Zero, duplicate, or incomplete broker results must never select an order."""
    _module, adapter, broker = _brokered_ctrader_adapter(page_size=page_size)
    _seed_recovery_orders(broker, order_specs)

    recovered = asyncio.run(
        adapter._recover_broker_order_id(
            "signal-1", datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
        )
    )

    assert recovered is None


def test_ctrader_order_recovery_ignores_echoing_closing_order():
    """#523: a broker-side SL/TP close order can echo the entry's clientOrderId.

    The closing order is never the signal's own order, so the clientOrderId
    branch must exclude ``closingOrder`` matches - otherwise recovery sees two
    candidates and refuses, leaving a fill unrecoverable.
    """
    _module, adapter, broker = _brokered_ctrader_adapter()
    _seed_recovery_orders(
        broker,
        [
            (45678, "signal-1", False),
            (45679, "signal-1", True),
        ],
    )

    recovered = asyncio.run(
        adapter._recover_broker_order_id(
            "signal-1", datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
        )
    )

    assert recovered == "45678"


def test_ctrader_order_recovery_recovers_lone_closing_order():
    """A lone ``closingOrder=True`` match must still recover its order id.

    On netted cTrader books a position-reducing entry can be flagged
    ``closingOrder``; dropping it outright would make a recoverable signal
    unrecoverable, so closing orders stay eligible as a fallback.
    """
    _module, adapter, broker = _brokered_ctrader_adapter()
    _seed_recovery_orders(broker, [(45679, "signal-1", True)])

    recovered = asyncio.run(
        adapter._recover_broker_order_id(
            "signal-1", datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
        )
    )

    assert recovered == "45679"


def test_ctrader_order_recovery_refuses_two_non_closing_matches():
    """Two non-closing matches are still ambiguous and must refuse recovery."""
    _module, adapter, broker = _brokered_ctrader_adapter()
    _seed_recovery_orders(
        broker,
        [
            (45678, "signal-1", False),
            (45679, "signal-1", False),
        ],
    )

    recovered = asyncio.run(
        adapter._recover_broker_order_id(
            "signal-1", datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
        )
    )

    assert recovered is None


def test_ctrader_reconcile_skips_signals_without_broker_order_id(monkeypatch):
    """cTrader reconcile must skip signals that have no broker_order_id persisted."""
    module, adapter, broker = _brokered_ctrader_adapter()
    signal_id = str(uuid4())
    looked_up: list[str] = []

    monkeypatch.setattr(
        module, "list_live_signal_ids_for_reconciliation", lambda _account_id, _limit: [signal_id]
    )
    # Return empty string for broker_order_id -> signal never reached broker
    monkeypatch.setattr(
        module,
        "get_live_signal_broker_order_id",
        lambda sid: looked_up.append(sid) or "",
    )
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 0
    assert saved == []
    assert looked_up == [signal_id], (
        "reconcile returned before the per-signal pass; the skip was never exercised"
    )
    _m, _mm = _ctrader_messages()
    assert not any(
        isinstance(request, _m.ProtoOAOrderDetailsReq) for request in broker.requests
    ), "a signal with no broker_order_id must not reach the order-details fetch"


def test_ctrader_reconcile_skips_non_numeric_broker_order_ids(monkeypatch):
    """cTrader reconcile must skip Alpaca-style UUID broker_order_ids (non-numeric)."""
    module, adapter, broker = _brokered_ctrader_adapter()
    signal_id = str(uuid4())
    looked_up: list[str] = []

    monkeypatch.setattr(
        module, "list_live_signal_ids_for_reconciliation", lambda _account_id, _limit: [signal_id]
    )
    # Alpaca UUID format - not numeric, should be skipped
    monkeypatch.setattr(
        module,
        "get_live_signal_broker_order_id",
        lambda sid: looked_up.append(sid) or "f47ac10b-58cc-4372-a567-0e02b2c3d479",
    )
    saved: list[LiveExecution] = []
    monkeypatch.setattr(module, "save_live_execution", lambda e: saved.append(e) or True)

    recovered = asyncio.run(adapter.reconcile_executions())

    assert recovered == 0
    assert saved == []
    assert looked_up == [signal_id], (
        "reconcile returned before the per-signal pass; the skip was never exercised"
    )
    _m, _mm = _ctrader_messages()
    assert not any(
        isinstance(request, _m.ProtoOAOrderDetailsReq) for request in broker.requests
    ), "a non-numeric broker_order_id must not reach the order-details fetch"


# ── Service restart semantics ──────────────────────────────────────────────────


def test_recover_failed_services_respects_paused_and_stopped(monkeypatch):
    """Restart must not resurrect services an operator paused or stopped."""
    from live_runner import daemon as module
    from shared.models import Service, ServiceStatus, ServiceType

    def _service(name: str, status: ServiceStatus) -> Service:
        return Service(
            name=name,
            type=ServiceType.SCHEDULED_JOB,
            status=status,
            config={},
            created_at=datetime.now(timezone.utc),
        )

    services = [
        _service("paused-bot", ServiceStatus.PAUSED),
        _service("stopped-bot", ServiceStatus.STOPPED),
        _service("failed-bot", ServiceStatus.FAILED),
        _service("running-bot", ServiceStatus.RUNNING),
    ]
    updated: list[tuple[str, ServiceStatus, dict]] = []

    def _record(service_id, status, **kwargs):
        updated.append((service_id, status, kwargs))
        return services[2].model_copy(update={"status": status})

    monkeypatch.setattr(module, "list_services", lambda: services)
    monkeypatch.setattr(module, "update_service_status", _record)

    module._recover_failed_services()

    assert len(updated) == 1
    assert updated[0][0] == str(services[2].id)
    assert updated[0][1] == ServiceStatus.RUNNING
    # The daemon is the automated caller: it must opt into the PAUSED floor
    # explicitly, because the default belongs to the operator's own writes.
    assert updated[0][2] == {"respect_operator_intent": True}


# ── Cleanup 15-A: unknown signal actions must never become SELL ────────────────


def _live_signal_with_action(action: str) -> LiveSignal:
    """Build a signal whose action bypasses the pydantic Literal gate.

    The model already rejects unknown actions at construction time; the adapter
    guard exists for defense in depth (e.g. signals loaded from persisted
    metadata, future model changes, or in-memory copies with relaxed typing).
    """
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 95.0, "take_profit": 110.0},
    )
    object.__setattr__(signal, "__dict__", {**signal.__dict__, "action": action})
    return signal


def _seed_ctrader_fixture_scale(adapter, symbol: str = "AAPL") -> None:
    """Seed an FX-equivalent fixture scale for synthetic test symbols (#80).

    Fixture symbols like AAPL match no fallback class; seeding declares the
    test scale explicitly instead of relying on a guessed default.
    """
    from live_runner import ctrader_adapter as module

    adapter._symbol_props[str(symbol).upper()] = module.SymbolScale(
        volume_per_qty=1000.0,
        price_digits=5,
        min_volume=1000,
        lot_size=100_000.0,
        source="test",
    )


def _make_ctrader_request_builder_adapter():
    """Return (module, adapter) for ``_build_new_order_request`` tests.

    The adapter already carries the real OpenAPI types, so the request it
    builds IS the wire proto - ``HasField`` presence on the optional
    ``relativeStopLoss``/``relativeTakeProfit`` fields is the broker truth.
    """
    module, adapter = _make_ctrader_adapter()
    _seed_ctrader_fixture_scale(adapter)
    return module, adapter


def _submit_resolved_volume(adapter, signal: LiveSignal) -> int:
    """The broker volume ``submit_order`` resolves once and passes down.

    ``_build_new_order_request`` receives that volume instead of resolving it
    again, so a direct caller hands it the same value the submit path would -
    which keeps these tests honest about the volume the request carries.
    """
    return adapter._resolve_order_volume(signal)


def test_alpaca_rejects_unknown_signal_action_instead_of_selling():
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    adapter.get_balance = lambda: asyncio.sleep(0, (100_000.0, 100_000.0))
    client = FakeAlpacaTradingClient()
    adapter._trading_client = client

    bad_signal = _live_signal_with_action("close")
    submission = adapter.submit_order(bad_signal)
    with pytest.raises(ValueError, match=r"[Uu]nsupported .*action 'close'"):
        asyncio.run(submission)
    assert client.submissions == []


def test_alpaca_build_order_request_rejects_unknown_signal_action():
    """The request-builder guard must hold even when submit_order is bypassed."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    bad_signal = _live_signal_with_action("close")

    builder = adapter._build_order_request
    kwargs = dict(
        qty=1.0,
        order_side=OrderSide,
        time_in_force=TimeInForce,
        market_request_cls=lambda **kw: ("market", kw),
        client_order_id="cid-unknown-action",
    )
    with pytest.raises(ValueError, match=r"[Uu]nsupported .*action: close"):
        builder(bad_signal, **kwargs)


def test_ctrader_rejects_unknown_signal_action_instead_of_selling():
    _module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"AAPL": 1}

    async def _forbidden_send(request, *, timeout_seconds=20, _depth=0):
        raise AssertionError(
            f"unknown action submitted a broker order: {type(request).__name__}"
        )

    adapter._send_request_with_refresh_retry = _forbidden_send

    async def _balance() -> tuple[float, float]:
        return 10_000.0, 10_000.0

    adapter.get_balance = _balance

    bad_signal = _live_signal_with_action("close")
    submission = adapter.submit_order(bad_signal)
    with pytest.raises(ValueError, match=r"[Uu]nsupported .*action 'close'"):
        asyncio.run(submission)


def test_ctrader_new_order_request_carries_sl_tp_prices():
    """The computed SL/TP must land on the broker request, not just metadata."""
    _module, adapter = _make_ctrader_request_builder_adapter()

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.2},
    )

    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=_submit_resolved_volume(adapter, signal)
    )

    assert request.symbolId == 7
    # MARKET orders ignore the absolute stopLoss/takeProfit fields; the
    # distances must arrive via the relative int64 fields (1/100000 units):
    # BUY stop = entry - relativeStopLoss, take = entry + relativeTakeProfit.
    assert request.relativeStopLoss == round(abs(1.1 - 1.05) * 100_000)
    assert request.relativeTakeProfit == round(abs(1.2 - 1.1) * 100_000)


def _pending_ctrader_request_builder():
    """The request-builder adapter with the pending-order enum members."""
    _module, adapter = _make_ctrader_request_builder_adapter()
    adapter._ProtoOAOrderType = SimpleNamespace(
        MARKET=1, LIMIT=2, STOP=3
    )
    adapter._ProtoOATimeInForce = SimpleNamespace(
        GOOD_TILL_DATE=1, GOOD_TILL_CANCEL=2, IMMEDIATE_OR_CANCEL=3
    )
    return adapter


def _pending_live_signal(metadata_extra: dict, *, theoretical_price: float = 105.0):
    return LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=theoretical_price,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 1.0,
            "stop_loss": 95.0,
            "take_profit": 110.0,
            **metadata_extra,
        },
    )


def test_ctrader_pending_stop_request_carries_level_and_protection():
    """#527: a pending stop entry is a STOP order resting at the level, GTC
    when no wall-clock expiry, with the same relative SL/TP distances a
    market entry gets."""
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal(
        {"pending_entry_order_type": "stop", "pending_entry_level": 105.0}
    )

    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=1000
    )

    assert request.orderType == 3  # STOP
    assert request.stopPrice == pytest.approx(105.0)
    assert request.timeInForce == 2  # GOOD_TILL_CANCEL — runner sweeps expiry
    assert request.clientOrderId == str(signal.id)
    # SL/TP distances are measured from the resting level (the resolved
    # entry), exactly like the engine measures them from the pending fill.
    assert request.relativeStopLoss == round(abs(105.0 - 95.0) * 100_000)
    assert request.relativeTakeProfit == round(abs(110.0 - 105.0) * 100_000)


def test_ctrader_pending_limit_request_uses_limit_price():
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal(
        {"pending_entry_order_type": "limit", "pending_entry_level": 99.0},
        theoretical_price=99.0,
    )
    signal = signal.model_copy(
        update={"metadata": {**signal.metadata, "stop_loss": 90.0, "take_profit": 115.0}}
    )

    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=1000
    )

    assert request.orderType == 2  # LIMIT
    assert request.limitPrice == pytest.approx(99.0)
    assert request.timeInForce == 2


def test_ctrader_pending_expiry_time_maps_to_good_till_date():
    """A wall-clock ``entry_expiry_time`` rides the broker's own
    GOOD_TILL_DATE + expirationTimestamp so the order dies on time even if
    the runner is down. The instant is in the future: an expiry the runner's
    clock already passed is refused before the wire (see
    ``test_ctrader_pending_expiry_that_already_passed_refuses_before_the_wire``)."""
    adapter = _pending_ctrader_request_builder()
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    signal = _pending_live_signal(
        {
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": expiry.isoformat(),
        }
    )

    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=1000
    )

    assert request.timeInForce == 1  # GOOD_TILL_DATE
    assert request.expirationTimestamp == int(expiry.timestamp() * 1000)


def test_ctrader_pending_expiry_that_already_passed_refuses_before_the_wire():
    """An absolute expiry at or before the moment the request is built died on
    the runner's clock already (a delayed submission, a clock skew, a replayed
    stale signal). The broker can only reject an already-expired
    GOOD_TILL_DATE with a generic error, so the wire is refused here instead."""
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal(
        {
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": "2020-01-01T00:00:00+00:00",
        }
    )

    with pytest.raises(ValueError, match="expired at"):
        adapter._build_new_order_request(signal, symbol_id=7, volume=1000)


def test_ctrader_pending_sl_tp_are_measured_from_the_resting_trigger() -> None:
    """#562 pre-mortem/`code-review` blocker: the resting trigger is the
    distance reference, not the strategy's resolved level.

    The gate rounds a pending trigger onto the instrument's tick and keeps
    the strategy's *unrounded* level in ``theoretical_price`` as the sizing
    reference. cTrader sends SL/TP as relative distances from a reference
    price, so measuring them from the unrounded level puts the broker's stop
    further from the REAL fill than the sized and validated distance: a stop
    resting at 100.00 with a stop at 95.00 must send 5.00 (500000 units),
    not the 5.004 a 100.004 reference would produce.
    """
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal(
        {
            "pending_entry_order_type": "stop",
            # The rounded trigger the gate persisted ...
            "pending_entry_level": 100.00,
        },
        theoretical_price=100.004,
    )

    request = adapter._build_new_order_request(signal, symbol_id=7, volume=1000)

    assert request.stopPrice == pytest.approx(100.0)
    assert request.relativeStopLoss == 500_000
    assert request.relativeTakeProfit == 1_000_000


def test_ctrader_wire_builder_refuses_an_undeclared_pending_type() -> None:
    """Mutation guard (#562): cTrader's wire-builder capability check.

    The entry gate and the runner both refuse an unsupported pending type
    before the adapter is reached, so the builder's own refusal is defence in
    depth and nothing else drives it. It must stay: a cTrader adapter that
    declared no pending capability at all (or a type its bracket classes
    cannot protect) would otherwise have a STOP/LIMIT request built straight
    onto the wire with the resting trigger as a stop or limit price and no
    SL/TP leg behind it.
    """
    from live_runner import ctrader_adapter as module
    from live_runner.pending_entries import pending_entry_spec

    signal = _pending_live_signal(
        {"pending_entry_order_type": "stop", "pending_entry_level": 105.0}
    )

    class _NoPendingCapability(module.CTraderLiveAdapter):
        @property
        def pending_entry_order_types(self) -> frozenset[str]:
            return frozenset()

    _module, adapter = _make_ctrader_request_builder_adapter()
    adapter.__class__ = _NoPendingCapability

    with pytest.raises(ValueError, match="cannot carry protective SL/TP"):
        adapter._apply_pending_order_type(
            SimpleNamespace(), signal, pending_entry_spec(signal.metadata)
        )


def test_ctrader_pending_entry_request_carries_the_deployment_label() -> None:
    """#422 + #527: a resting stop/limit entry is still an entry order, so the
    deployment tag rides the wire exactly like a market entry's."""
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal(
        {"pending_entry_order_type": "stop", "pending_entry_level": 105.0}
    )

    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=1000, label="dep12345-grid-scalper"
    )

    assert request.orderType == 3  # STOP
    assert request.label == "dep12345-grid-scalper"


def test_ctrader_pending_entry_rejects_malformed_spec():
    """A pending marker the contract cannot parse refuses before the wire —
    never a MARKET fallback."""
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal({"pending_entry_order_type": "stop"})

    with pytest.raises(ValueError, match="pending_entry_level"):
        adapter._build_new_order_request(signal, symbol_id=7, volume=1000)


@pytest.mark.parametrize(
    "alias", ["stop_loss", "sl_price", "stop_price", "resolved_stop_loss"]
)
def test_ctrader_rejects_malformed_stop_alias(alias: str) -> None:
    _module, adapter = _make_ctrader_request_builder_adapter()
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, alias: "not-a-price", "take_profit": 1.2},
    )

    volume = _submit_resolved_volume(adapter, signal)
    with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
        adapter._build_new_order_request(signal, symbol_id=7, volume=volume)


def test_ctrader_relative_sl_tp_direction_and_rejections():
    """Relative distances are signed by trade side at the protocol level; the
    sent magnitude must be the positive distance in 1/100000 price units, and
    wrong-side/non-finite/zero-distance prices must fail closed."""
    _module, adapter = _make_ctrader_request_builder_adapter()

    def _signal(action, stop_loss, take_profit, theoretical_price=1.1):
        return LiveSignal(
            deployment_id="dep-1",
            symbol="EURUSD",
            action=action,
            theoretical_price=theoretical_price,
            timestamp=datetime.now(timezone.utc),
            metadata={"qty": 1.0, "stop_loss": stop_loss, "take_profit": take_profit},
        )

    buy_request = adapter._build_new_order_request(
        _signal("buy", 1.05, 1.2), symbol_id=7, volume=1000
    )
    assert buy_request.relativeStopLoss == round(0.05 * 100_000)
    assert buy_request.relativeTakeProfit == round(0.1 * 100_000)

    sell_request = adapter._build_new_order_request(
        _signal("sell", 1.2, 1.0), symbol_id=7, volume=1000
    )
    assert sell_request.relativeStopLoss == round(0.1 * 100_000)
    assert sell_request.relativeTakeProfit == round(0.1 * 100_000)

    wrong_side = adapter._build_new_order_request
    wrong_side_signal = _signal("buy", 1.2, 1.05)
    with pytest.raises(ValueError, match="wrong side of the reference price"):
        wrong_side(wrong_side_signal, symbol_id=7, volume=1000)
    nan_signal = _signal("buy", float("nan"), 1.2)
    with pytest.raises(ValueError, match="stop_loss: non-finite money value"):
        wrong_side(nan_signal, symbol_id=7, volume=1000)
    zero_distance_signal = _signal("buy", 1.1, 1.2)
    with pytest.raises(ValueError, match="wrong side of the reference price"):
        wrong_side(zero_distance_signal, symbol_id=7, volume=1000)
    sub_unit_signal = _signal("buy", 1.099995, 1.2)
    with pytest.raises(ValueError, match="below one 1/100000 price unit"):
        wrong_side(sub_unit_signal, symbol_id=7, volume=1000)


def test_ctrader_new_order_request_fails_closed_without_sl_tp():
    _module, adapter = _make_ctrader_request_builder_adapter()

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0},
    )

    volume = _submit_resolved_volume(adapter, signal)
    request = adapter._build_new_order_request
    with pytest.raises(ValueError, match="without stop_loss"):
        request(signal, symbol_id=7, volume=volume)


def test_ctrader_build_new_order_request_rejects_unknown_signal_action():
    """The request-builder guard must hold even when submit_order is bypassed."""
    _module, adapter = _make_ctrader_request_builder_adapter()
    bad_signal = _live_signal_with_action("close")
    volume = _submit_resolved_volume(adapter, bad_signal)

    with pytest.raises(ValueError, match=r"[Uu]nsupported .*action: close"):
        adapter._build_new_order_request(bad_signal, symbol_id=7, volume=volume)


@pytest.mark.parametrize(
    "key",
    [
        "position_id",
        "requested_position_id",
        "exit_target_signal_id",
        "exit_only",
        "broker_position_id",
    ],
)
def test_ctrader_resolved_volume_ignores_exit_position_metadata(key: str) -> None:
    """The exit path no longer re-resolves its volume after ``position_id`` is
    written into the signal, and that is only safe because the resolver reads
    no position metadata: adding the keys a close carries cannot change the
    volume it resolves. A resolver that started reading them would size the
    close from something other than the normalized qty - silently, because the
    submit-level idempotency guard compares against this same resolver. This
    test is what makes that a visible change instead.
    """
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    _module, adapter = _make_ctrader_adapter()
    base = _ctrader_signal(
        "EURUSD", {"qty": 1.3336, "risk_sizing_mode": EXIT_ONLY_RISK_SIZING_MODE}
    )
    addressed = base.model_copy(
        update={"metadata": {**base.metadata, key: "position-7"}}
    )

    assert adapter._resolve_order_volume(addressed) == adapter._resolve_order_volume(base)


@pytest.mark.parametrize(
    "volume", [0, -1, False, float("nan"), 1.5, 1000.5, 0.5, "1000", 1000.0, 1.0]
)
def test_ctrader_new_order_request_fails_closed_on_an_unusable_volume(volume) -> None:
    """The volume reaches this seam from the submit path, so it must be
    validated here: a non-positive volume is a broker rejection at best and a
    wrong-size order at worst, and a fractional or non-int one is a unit
    confusion (qty, or a scaled value handed over as broker units) whose
    rounding or coercion would put a size on the wire that nobody decided on.
    None of them may be silently turned into an order."""
    _module, adapter = _make_ctrader_request_builder_adapter()
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.2},
    )

    with pytest.raises(ValueError, match="volume"):
        adapter._build_new_order_request(signal, symbol_id=7, volume=volume)


def test_ctrader_new_order_request_carries_the_deployment_label() -> None:
    """#422: the wire request carries ``label`` - the deployment tag - and a
    label longer than the broker's 100-char limit is truncated, never sent
    oversized."""
    _module, adapter = _make_ctrader_request_builder_adapter()
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.2},
    )
    volume = _submit_resolved_volume(adapter, signal)

    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=volume, label="dep12345-grid-scalper"
    )
    assert request.label == "dep12345-grid-scalper"

    oversized = adapter._build_new_order_request(
        signal, symbol_id=7, volume=volume, label="x" * 150
    )
    assert oversized.label == "x" * 100

    unsafe = adapter._build_new_order_request(
        signal, symbol_id=7, volume=volume, label="bad label!"
    )
    assert unsafe.label == "bad_label_"

    unlabeled = adapter._build_new_order_request(signal, symbol_id=7, volume=volume)
    assert getattr(unlabeled, "label", "") in ("", None)


@pytest.mark.parametrize(
    "volume", [0, -1, False, float("nan"), 1.5, 1000.5, 0.5, "3000", 3000.0, 1.0]
)
def test_ctrader_close_position_request_fails_closed_on_an_unusable_volume(
    volume,
) -> None:
    """The same contract on the close seam, because the two builders must not
    disagree: the close builder used to round a fractional volume, which a
    future edit "aligning" the two would reintroduce into the entry path.
    """
    _module, adapter = _make_ctrader_request_builder_adapter()

    class _CloseReq:
        def __init__(self) -> None:
            self.volume = 0

    adapter._ProtoOAClosePositionReq = _CloseReq

    with pytest.raises(ValueError, match="close volume"):
        adapter._build_close_position_request(position_id=77, volume=volume)


def test_alpaca_rejects_non_finite_sl_tp_prices():
    """NaN/inf prices must fail closed like missing ones — a NaN stop_price
    reaches the broker as an unvalidatable order and blocks the position."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    for bad in (float("nan"), float("inf"), float("-inf")):
        signal = LiveSignal(
            deployment_id="dep-1",
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"stop_loss": bad, "take_profit": 110.0},
        )
        with pytest.raises(ValueError, match="stop_loss: non-finite money value"):
            adapter._resolve_broker_sl_tp(signal)


def test_alpaca_rejects_zero_sl_tp_prices():
    """A zero bracket price is not a price: it must fail closed, not submit.

    The guard is ``value <= 0``, not ``< 0``: a zero stop or take-profit is a
    level at the fill's own price, which the broker accepts as an unbounded
    position instead of a bounded one.
    """
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    for name in ("stop_loss", "take_profit"):
        metadata = {"stop_loss": 95.0, "take_profit": 110.0}
        metadata[name] = 0.0
        signal = LiveSignal(
            deployment_id="dep-1",
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata=metadata,
        )
        with pytest.raises(ValueError, match=f"Invalid {name} price"):
            adapter._resolve_broker_sl_tp(signal)


@pytest.mark.parametrize(
    "alias", ["stop_loss", "sl_price", "stop_price", "resolved_stop_loss"]
)
def test_alpaca_rejects_malformed_stop_alias(alias: str) -> None:
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={alias: "not-a-price", "take_profit": 110.0},
    )

    with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
        adapter._resolve_broker_sl_tp(signal)


def test_alpaca_exit_only_order_skips_level_parsing() -> None:
    """An exit-only close carries no bracket legs, so a stray level must not
    refuse the exit (N03 follow-up, defense in depth).

    ``_build_order_request`` submits exit-only orders as SIMPLE with
    ``stop_loss=None``/``take_profit=None`` — the resolved prices are never
    used. Today the daemon strips every SL/TP alias before an exit reaches
    the adapter, but nothing at the adapter pins that: a boolean or
    malformed level that survived into the payload would raise inside
    ``resolve_signal_level`` and block the close. The resolver now returns
    the no-level pair for exit-only orders before parsing anything.
    """
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "risk_sizing_mode": "exit_only",
            "stop_loss": True,
            "take_profit": "not-a-price",
        },
    )

    stop_loss, take_profit = adapter._resolve_broker_sl_tp(signal)

    assert math.isnan(stop_loss)
    assert math.isnan(take_profit)


def test_alpaca_build_order_request_carries_bracket_legs():
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 2.0, "stop_loss": 95.0, "take_profit": 110.0},
    )

    request = adapter._build_order_request(
        signal,
        qty=2.0,
        order_side=OrderSide,
        time_in_force=TimeInForce,
        market_request_cls=lambda **kwargs: ("market", kwargs),
        client_order_id="cid-bracket",
    )

    kind, kwargs = request
    assert kind == "market"
    assert kwargs["side"] == "buy"
    assert kwargs["order_class"] is module.OrderClass.BRACKET
    assert kwargs["take_profit"].limit_price == pytest.approx(110.0)
    assert kwargs["stop_loss"].stop_price == pytest.approx(95.0)


def _alpaca_pending_signal(metadata_extra: dict, *, symbol: str = "AAPL"):
    return LiveSignal(
        deployment_id="dep-1",
        symbol=symbol,
        action="buy",
        theoretical_price=99.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 2.0,
            "stop_loss": 95.0,
            "take_profit": 110.0,
            **metadata_extra,
        },
    )


def _alpaca_request_kwargs():
    return dict(
        qty=2.0,
        order_side=SimpleNamespace(BUY="buy", SELL="sell"),
        time_in_force=SimpleNamespace(DAY="day", GTC="gtc"),
        market_request_cls=lambda **kwargs: ("market", kwargs),
        client_order_id="cid-pending",
    )


def test_alpaca_pending_limit_builds_limit_parent_with_bracket():
    """#527: a pending LIMIT entry rests at its level as a bracket parent —
    the same protective legs a market entry gets."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = _alpaca_pending_signal(
        {"pending_entry_order_type": "limit", "pending_entry_level": 99.0}
    )

    request = adapter._build_order_request(signal, **_alpaca_request_kwargs())

    assert request.limit_price == pytest.approx(99.0)
    assert request.order_class is module.OrderClass.BRACKET
    assert request.stop_loss.stop_price == pytest.approx(95.0)
    assert request.take_profit.limit_price == pytest.approx(110.0)
    assert request.time_in_force == "gtc"
    assert request.client_order_id == "cid-pending"


def test_alpaca_pending_stop_is_refused_loudly():
    """Alpaca's bracket/OTO classes reject stop parents, so a pending STOP
    entry would open unprotected — the adapter refuses instead."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = _alpaca_pending_signal(
        {"pending_entry_order_type": "stop", "pending_entry_level": 105.0},
        symbol="AAPL",
    )

    kwargs = _alpaca_request_kwargs()
    with pytest.raises(ValueError, match="cannot carry protective SL/TP"):
        adapter._build_order_request(signal, **kwargs)


def test_alpaca_pending_entry_refuses_non_equity_symbol():
    """The #241 crypto split still holds for pending entries: a crypto
    pending limit cannot carry bracket legs, so it is refused."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = _alpaca_pending_signal(
        {"pending_entry_order_type": "limit", "pending_entry_level": 99000.0},
        symbol="BTCUSD",
    )

    kwargs = _alpaca_request_kwargs()
    with pytest.raises(ValueError, match="US-equity"):
        adapter._build_order_request(signal, **kwargs)


def test_alpaca_pending_expiry_that_already_passed_refuses():
    """#562 pre-mortem (moderate): Alpaca's GTC parent carries no broker-side
    wall-clock expiry, so a pending whose absolute expiry the runner's clock
    already passed (a delayed submission, a clock skew, a replayed stale
    signal) must be refused at the wire instead of resting until the next
    pass's sweep. The cTrader builder already refuses this case; the two
    adapters must not disagree."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = _alpaca_pending_signal(
        {
            "pending_entry_order_type": "limit",
            "pending_entry_level": 99.0,
            "pending_entry_expiry_time": "2020-01-01T00:00:00+00:00",
        }
    )

    with pytest.raises(ValueError, match="expired at"):
        adapter._build_order_request(signal, **_alpaca_request_kwargs())


def test_alpaca_pending_order_types_declares_limit_only():
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)

    assert adapter.pending_entry_order_types == frozenset({"limit"})


def test_ctrader_pending_order_types_declares_stop_and_limit():
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)

    assert adapter.pending_entry_order_types == frozenset({"stop", "limit"})


def test_alpaca_build_order_request_fails_closed_without_sl_tp():
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    naked_signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 2.0},
    )

    resolve = adapter._resolve_broker_sl_tp
    with pytest.raises(ValueError, match="without stop_loss"):
        resolve(naked_signal)


def test_exit_only_orders_still_bypass_sizing_but_close_exact_position(monkeypatch):
    """Exit-only must keep its exact-qty path (no risk sizing) and must not be
    blocked by the entry SL/TP guard."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, 3.0)
    adapter = _PositionsAdapter(
        positions=[{"symbol": "EURUSD", "qty": 3.0}]
    )
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True},
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted_signal is not None
    assert adapter.submitted_signal.metadata["explicit_qty"] == pytest.approx(3.0)
    assert adapter.submitted_signal.metadata["risk_sizing_mode"] == "exit_only"
    # Net-long book: the close stays a SELL.
    assert adapter.submitted_signal.action == "sell"


def test_exit_only_metadata_discards_untrusted_close_volume(monkeypatch) -> None:
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, 3.0)
    adapter = _PositionsAdapter(positions=[{"symbol": "EURUSD", "qty": 3.0}])
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, "ctrader_volume": 999_999, "volume": 888_888},
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted_signal is not None
    assert adapter.submitted_qty == pytest.approx(3.0)
    assert adapter.submitted_signal.metadata["explicit_qty"] == pytest.approx(3.0)
    assert "ctrader_volume" not in adapter.submitted_signal.metadata
    assert "volume" not in adapter.submitted_signal.metadata


def test_entry_metadata_discards_raw_broker_volume_but_keeps_risk_qty() -> None:
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])
    signal = _live_signal(deployment)
    signal = signal.model_copy(
        update={
            "metadata": {
                **signal.metadata,
                "volume": 999_999,
                "ctrader_volume": 888_888,
            }
        }
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted_qty == pytest.approx(200.0)
    assert adapter.submitted_signal is not None
    assert adapter.submitted_signal.metadata["qty"] == pytest.approx(200.0)
    assert "volume" not in adapter.submitted_signal.metadata
    assert "ctrader_volume" not in adapter.submitted_signal.metadata


def test_exit_only_orders_close_short_positions_with_a_buy(monkeypatch):
    """#76: an exit-only signal on a net-short book must submit a BUY that
    flattens the short magnitude instead of raising 'no long position'."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, -3.0)
    adapter = _PositionsAdapter(
        positions=[{"symbol": "EURUSD", "qty": -3.0}]
    )
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True},
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted_signal is not None
    assert adapter.submitted_signal.action == "buy"
    assert adapter.submitted_signal.metadata["explicit_qty"] == pytest.approx(3.0)
    assert adapter.submitted_signal.metadata["risk_sizing_mode"] == "exit_only"


def test_trade_signal_conversion_rejects_unknown_action_instead_of_selling():
    """The daemon-side conversion site must whitelist, not default: an action
    outside {buy, long, sell, short} is rejected rather than mapped to SELL."""
    from live_runner.daemon import trade_signal_to_live_signal

    deployment = _deployment()
    base = TradeSignal(
        action="sell", symbol="AAPL", entry_price=100.0, stop_loss=None,
        take_profit=None, timeframe="1h", metadata={},
    )
    close = object.__new__(TradeSignal)
    for field_name, value in (
        ("action", "close"),
        ("symbol", "AAPL"),
        ("entry_price", 100.0),
        ("stop_loss", None),
        ("take_profit", None),
        ("timeframe", "1h"),
        ("metadata", {}),
    ):
        object.__setattr__(close, field_name, value)

    with pytest.raises(ValueError, match=r"Unsupported (signal )?action"):
        trade_signal_to_live_signal(close, deployment)

    converted = trade_signal_to_live_signal(base, deployment)
    assert converted.action == "sell"


def test_conversion_mints_key_only_with_producer_stamp():
    """CodeRabbit round: timestamp-less signals must not share a minted key."""
    from live_runner.daemon import trade_signal_to_live_signal

    deployment = _deployment()

    def _signal(metadata: dict) -> TradeSignal:
        return TradeSignal(
            action="buy",
            symbol="AAPL",
            entry_price=100.0,
            stop_loss=98.0,
            take_profit=104.0,
            timeframe="1h",
            metadata=metadata,
        )

    naked = trade_signal_to_live_signal(_signal({}), deployment)
    assert "idempotency_key" not in naked.metadata

    stamped = trade_signal_to_live_signal(
        _signal({"signal_timestamp": "2026-07-15T10:00:00+00:00"}), deployment
    )
    restamped = trade_signal_to_live_signal(
        _signal({"signal_timestamp": "2026-07-15T10:00:00+00:00"}), deployment
    )
    assert stamped.metadata["idempotency_key"]
    assert restamped.metadata["idempotency_key"] == stamped.metadata["idempotency_key"]


def test_alpaca_exit_only_orders_bypass_entry_sl_tp_guard():
    """Exit-only closes reduce exposure and carry no SL/TP; the adapter's
    entry guard must not block them, and the order must go out as a plain
    market order without bracket legs."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 3.0, "risk_sizing_mode": "exit_only"},
    )

    request = adapter._build_order_request(
        signal,
        qty=3.0,
        order_side=OrderSide,
        time_in_force=TimeInForce,
        market_request_cls=lambda **kwargs: ("market", kwargs),
        client_order_id="cid-exit",
    )

    kind, kwargs = request
    assert kind == "market"
    assert kwargs["qty"] == pytest.approx(3.0)
    assert kwargs["order_class"] is module.OrderClass.SIMPLE
    assert kwargs["take_profit"] is None
    assert kwargs["stop_loss"] is None


def test_alpaca_entry_guard_still_blocks_naked_non_exit_orders():
    """The exit-only bypass must not open a hole: a plain entry without SL/TP
    is still refused."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 2.0},
    )

    resolve = adapter._resolve_broker_sl_tp
    with pytest.raises(ValueError, match="without stop_loss"):
        resolve(signal)


def test_alpaca_unbounded_tp_rejects_invalid_stop() -> None:
    """CodeRabbit round: the unbounded early-return must validate the stop."""
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)

    def _signal(stop: object) -> LiveSignal:
        return LiveSignal(
            deployment_id="dep-1",
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={
                "stop_loss": stop,
                "take_profit_policy": "unbounded_exit_on_opposite_signal",
            },
        )

    stop, _ = adapter._resolve_broker_sl_tp(_signal(95.0))
    assert stop == pytest.approx(95.0)
    # Non-finite levels are refused by the money parser at resolve time; the
    # finite-but-illegal ones still reach the adapter's own price guard.
    for bad in (float("nan"), float("inf")):
        signal = _signal(bad)
        with pytest.raises(ValueError, match="stop_loss: non-finite money value"):
            adapter._resolve_broker_sl_tp(signal)
    for bad in (-5.0, 0.0):
        signal = _signal(bad)
        with pytest.raises(ValueError, match="Invalid stop_loss"):
            adapter._resolve_broker_sl_tp(signal)


def test_ctrader_exit_only_uses_position_addressed_close():
    _module, adapter = _make_ctrader_request_builder_adapter()

    class _CloseReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0
            self.positionId = 0
            self.volume = 0

    adapter._ProtoOAClosePositionReq = _CloseReq
    request = adapter._build_close_position_request(position_id=77, volume=3000)

    assert request.positionId == 77
    assert request.volume == 3000
    for invalid_position_id in (0, -1, False):
        with pytest.raises(ValueError, match="position id must be positive"):
            adapter._build_close_position_request(
                position_id=invalid_position_id, volume=3000
            )
    for invalid_volume in (0, -1, False, float("nan")):
        with pytest.raises(ValueError, match="close volume"):
            adapter._build_close_position_request(
                position_id=77, volume=invalid_volume
            )
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"ctrader_volume": 3000, "risk_sizing_mode": "exit_only"},
    )
    with pytest.raises(ValueError, match="position-addressed"):
        # The raw-volume override key makes this signal unresolvable by
        # design; the exit-only guard must refuse it before any volume is used.
        adapter._build_new_order_request(signal, symbol_id=7, volume=3000)


def test_ctrader_submit_exit_only_uses_broker_position_request(monkeypatch) -> None:
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._position_ids_by_symbol["EURUSD"] = (77,)
    signal_id = str(uuid4())
    signal = LiveSignal(
        id=UUID(signal_id),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 3.0, "risk_sizing_mode": "exit_only"},
    )

    _m, mm = _ctrader_messages()
    requests: list[Any] = []
    saved_signals: list[LiveSignal] = []

    async def _submit(request):
        requests.append(request)
        return _ctrader_exec_event(
            order=_ctrader_order_proto(order_id=901),
            execution_type=mm.ProtoOAExecutionType.ORDER_ACCEPTED,
        )

    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module,
        "save_live_signal",
        lambda saved_signal: (
            saved_signals.append(saved_signal) or (signal_id, True)
        ),
    )
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda _sid, _oid, *, submitted_at=None, acknowledged_at=None: True,
    )
    adapter._submit_new_order_request = _submit

    assert asyncio.run(adapter.submit_order(signal, qty=3.0)) == "901"
    assert len(requests) == 1
    assert requests[0].positionId == 77
    assert requests[0].volume == 3000
    assert saved_signals[0].metadata["position_id"] == 77
    assert not hasattr(requests[0], "relativeStopLoss")


def test_ctrader_persisted_close_recovers_by_position_before_broker_requery(
    monkeypatch,
) -> None:
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal_id = str(uuid4())
    timestamp = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
    signal = LiveSignal(
        id=UUID(signal_id),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=timestamp,
        metadata={"qty": 3.0, "risk_sizing_mode": "exit_only"},
    )
    recovery_calls: list[tuple[str, int | None]] = []

    async def _recover(recovery_signal_id, _timestamp, *, position_id):
        recovery_calls.append((recovery_signal_id, position_id))
        return "901"

    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: timestamp)
    monkeypatch.setattr(
        module,
        "get_live_signal_metadata",
        lambda _sid: {"risk_sizing_mode": "exit_only", "position_id": 77},
    )
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda _sid, _oid, *, submitted_at=None, acknowledged_at=None: True,
    )
    monkeypatch.setattr(
        module,
        "save_live_signal",
        lambda _signal: pytest.fail("persisted close must not be resubmitted"),
    )
    monkeypatch.setattr(adapter, "_recover_broker_order_id", _recover)

    assert asyncio.run(adapter.submit_order(signal, qty=3.0)) == "901"
    assert recovery_calls == [(signal_id, 77)]
    assert adapter._position_ids_by_symbol == {}


def test_ctrader_exit_only_without_position_id_fails_closed() -> None:
    _module, adapter = _make_ctrader_adapter()
    with pytest.raises(ValueError, match="no broker position id"):
        adapter._position_id_for_exit("EURUSD")
    with pytest.raises(ValueError, match="no broker position id"):
        adapter._position_id_for_exit("EURUSD", 77)


def test_ctrader_exit_only_with_multiple_position_ids_fails_closed() -> None:
    _module, adapter = _make_ctrader_adapter()
    adapter._position_ids_by_symbol["EURUSD"] = (77, 78)
    with pytest.raises(ValueError, match="multiple broker positions"):
        adapter._position_id_for_exit("EURUSD")


def test_ctrader_entry_guard_still_blocks_naked_non_exit_orders():
    """The exit-only bypass must not open a hole on cTrader either."""
    _module, adapter = _make_ctrader_request_builder_adapter()
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 2.0},
    )

    volume = _submit_resolved_volume(adapter, signal)
    builder = adapter._build_new_order_request
    with pytest.raises(ValueError, match="without stop_loss"):
        builder(signal, symbol_id=7, volume=volume)


def test_submit_order_with_risk_resolves_fallback_sl_tp_into_metadata():
    """A signal without explicit SL gets the risk engine's resolved stop; the
    TP must be explicit (C1: the old 1:1-derived TP is removed)."""
    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"take_profit": 112.0},
    )

    asyncio.run(submit_order_with_risk(adapter, deployment, signal, pip_value=1.0))

    assert adapter.submitted_signal is not None
    metadata = adapter.submitted_signal.metadata
    stop_loss = float(metadata["stop_loss"])
    take_profit = float(metadata["take_profit"])
    assert stop_loss == pytest.approx(98.0)  # fallback: entry * (1 - 0.02)
    assert take_profit == pytest.approx(112.0)
    assert adapter.submitted_qty == pytest.approx(float(metadata["qty"]))


# ── #78: Alpaca stream subscribe-once + no reconnect spin ─────────────────────

class _FakeAlpacaStream:
    """Minimal TradingStream double: records subscriptions, scripted run."""

    instances: list["_FakeAlpacaStream"] = []

    def __init__(self, behaviours: list[str | BaseException | None]):
        self.behaviours = list(behaviours)
        self.subscribe_calls = 0
        self.stop_calls = 0
        self.handler = None
        _FakeAlpacaStream.instances.append(self)

    def subscribe_trade_updates(self, handler):
        self.subscribe_calls += 1
        self.handler = handler

    def run(self):
        if not self.behaviours:
            raise asyncio.CancelledError()
        behaviour = self.behaviours.pop(0)
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour

    def stop_ws(self):
        self.stop_calls += 1


def _patch_alpaca_listen_env(monkeypatch, module):
    """Make listen_executions deterministic: inline to_thread, recording sleep."""
    real_sleep = module.asyncio.sleep
    sleeps: list[float] = []

    async def _sleep(seconds):
        sleeps.append(float(seconds))
        await real_sleep(0)

    async def _inline_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(module.asyncio, "to_thread", _inline_to_thread)
    monkeypatch.setattr(module.asyncio, "sleep", _sleep)
    return sleeps


def test_alpaca_listen_subscribes_once_across_reconnects(monkeypatch):
    """#78: reconnect must not duplicate subscribe_trade_updates callbacks."""
    import alpaca.trading.stream as alpaca_stream_module

    from live_runner import alpaca_adapter as module

    _FakeAlpacaStream.instances.clear()
    first = _FakeAlpacaStream([RuntimeError("boom")])
    second = _FakeAlpacaStream([asyncio.CancelledError()])
    monkeypatch.setattr(alpaca_stream_module, "TradingStream", lambda *a, **k: second)

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    adapter._trading_stream = first
    sleeps = _patch_alpaca_listen_env(monkeypatch, module)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.listen_executions())

    assert first.subscribe_calls == 1
    assert first.stop_calls == 1
    assert second.subscribe_calls == 1
    # First retry backs off 2s; the CancelledError propagates without sleep.
    assert sleeps == [2]


def test_alpaca_listen_clean_return_backs_off_instead_of_spinning(monkeypatch):
    """#78: a clean run() return must sleep before re-subscribing."""
    from live_runner import alpaca_adapter as module

    _FakeAlpacaStream.instances.clear()
    stream = _FakeAlpacaStream([None, asyncio.CancelledError()])

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    adapter._trading_stream = stream
    sleeps = _patch_alpaca_listen_env(monkeypatch, module)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.listen_executions())

    assert stream.subscribe_calls == 1
    assert sleeps and sleeps[0] == 2


# ── #80: per-symbol cTrader volume + SL/TP scales ─────────────────────────────

#: Volumes spanning the low range, a mid range and the whole int32 upper
#: bound the protocol can express.
_ROUND_TRIP_VOLUMES = [1, 999, 2_001, 123_457, 999_999, 2_147_483_000, 2_147_483_647]


@pytest.mark.parametrize("symbol", ["EURUSD", "USDJPY", "XAUUSD", "XAGUSD", "US500"])
@pytest.mark.parametrize("volume", _ROUND_TRIP_VOLUMES)
def test_ctrader_volume_qty_round_trip_is_exact_for_every_fallback_scale(
    symbol: str, volume: int
) -> None:
    """The submit path's exact-int idempotency guard rests on this round trip.

    ``submit_order`` normalizes the signal qty from the resolved volume and
    fails closed when resolving that qty again does not reproduce the volume,
    so ``volume -> qty -> volume`` must be exact for every volume the cTrader
    protocol can express (int32) *and every scale a submit can resolve
    against*. A scale whose conversion did not round-trip would make the guard
    refuse every valid submit for that symbol - a silent failure that only a
    pin across the scales can surface. It is the decimal lot-grid floor that
    makes the round trip exact; a change to ``_broker_volume_to_qty``,
    ``_qty_to_broker_volume`` or the floor's noise band would otherwise make
    the guard false-positive (refusing valid submits) or false-negative (wire
    volume and persisted qty diverging silently).
    """
    from live_runner import ctrader_adapter as module

    volume_per_qty = module._fallback_symbol_scale(symbol).volume_per_qty

    qty = module._broker_volume_to_qty(volume, volume_per_qty)

    assert module._qty_to_broker_volume(qty, volume_per_qty) == volume


@pytest.mark.parametrize(
    "volume_per_qty", [100_000.0, 10.0, 1.0]
)
@pytest.mark.parametrize("volume", _ROUND_TRIP_VOLUMES)
def test_ctrader_volume_qty_round_trip_is_exact_for_broker_scales(
    volume_per_qty: float, volume: int
) -> None:
    """Same bound on broker scales: entries are only sized from a broker-sent
    lotSize, and the demo's EURUSD scale (``lotSize`` 10_000_000 -> 100_000
    units per qty) is the one every real submit resolves against."""
    from live_runner import ctrader_adapter as module

    qty = module._broker_volume_to_qty(volume, volume_per_qty)

    assert module._qty_to_broker_volume(qty, volume_per_qty) == volume


def _ctrader_signal(symbol: str, metadata: dict) -> "LiveSignal":
    return LiveSignal(
        deployment_id="dep-1",
        symbol=symbol,
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata=metadata,
    )


def test_ctrader_fx_and_jpy_volume_scales_match_lots() -> None:
    """FX/JPY: 1 lot = 100_000 broker units = 100 qty units (0.01 lots)."""
    from live_runner import ctrader_adapter as module

    assert module._fallback_symbol_scale("EURUSD").volume_per_qty == 1000.0
    assert module._fallback_symbol_scale("USDJPY").volume_per_qty == 1000.0
    assert module._fallback_symbol_scale("EURUSD").price_digits == 5
    assert module._fallback_symbol_scale("USDJPY").price_digits == 3


def test_ctrader_xau_volume_scale_is_ounces() -> None:
    """XAU: 1 lot = 100 oz; one qty unit (0.01 lots) = 1 broker unit."""
    from live_runner import ctrader_adapter as module

    scale = module._fallback_symbol_scale("XAUUSD")
    assert scale.volume_per_qty == 1.0
    assert scale.price_digits == 2


def test_ctrader_index_fallback_class() -> None:
    from live_runner import ctrader_adapter as module

    scale = module._fallback_symbol_scale("US30")
    assert scale.price_digits == 2
    assert scale.source == "fallback"


def test_ctrader_unknown_symbol_fails_closed() -> None:
    """No broker props + no fallback class = no trade, never a guessed size."""
    _module, adapter = _make_ctrader_adapter()
    with pytest.raises(ValueError, match=r"[Uu]nknown cTrader symbol"):
        adapter._resolve_order_volume(_ctrader_signal("NOTASYMBOLXYZ", {"qty": 5.0}))


def test_ctrader_broker_props_cache_symbol_without_static_fallback() -> None:
    protobuf = pytest.importorskip("ctrader_open_api.messages.OpenApiMessages_pb2")
    model = pytest.importorskip("ctrader_open_api.messages.OpenApiModelMessages_pb2")
    response = protobuf.ProtoOASymbolByIdRes()
    symbol = model.ProtoOASymbol()
    symbol.symbolId = 42
    symbol.digits = 2
    symbol.lotSize = 100
    symbol.minVolume = 1
    response.symbol.append(symbol)

    _module, adapter = _make_ctrader_adapter()

    async def _send_request(_request, *, timeout_seconds=15):
        return response

    adapter._send_request_with_refresh_retry = _send_request
    asyncio.run(adapter._load_symbol_props_into_cache({"WTIUSD": 42}))

    assert adapter._scale_for("WTIUSD").source == "broker"
    assert adapter._resolve_order_volume(_ctrader_signal("WTIUSD", {"qty": 5.0})) == 5


def test_ctrader_broker_props_win_over_fallback() -> None:
    """Broker digits/lotSize are the source of truth when cached."""
    from live_runner import ctrader_adapter as module

    _module, adapter = _make_ctrader_adapter()
    adapter._symbol_props["XAUUSD"] = module.SymbolScale(
        volume_per_qty=2.0,
        price_digits=3,
        min_volume=2,
        lot_size=200.0,
        source="broker",
    )
    assert adapter._scale_for("XAUUSD").source == "broker"
    assert adapter._resolve_order_volume(_ctrader_signal("XAUUSD", {"qty": 5.0})) == 10


def test_ctrader_jpy_relative_sl_tp_uses_fixed_protocol_divisor() -> None:
    """cTrader relative distances always use 1/100000 price units."""
    _module, adapter = _make_ctrader_request_builder_adapter()
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="USDJPY",
        action="buy",
        theoretical_price=150.00,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 149.95, "take_profit": 150.10},
    )
    adapter._symbol_name_to_id = {"USDJPY": 9}
    request = adapter._build_new_order_request(
        signal, symbol_id=9, volume=_submit_resolved_volume(adapter, signal)
    )
    assert request.relativeStopLoss == 5000
    assert request.relativeTakeProfit == 10000


@pytest.mark.parametrize(
    ("digits", "grid"),
    [(2, 1000), (3, 100), (4, 10), (5, 1)],
)
def test_ctrader_relative_sl_tp_snaps_to_symbol_price_grid(digits: int, grid: int) -> None:
    """cTrader rejects a relative distance that is finer than the symbol's price digits
    (``Relative stop loss has invalid precision``, seen on a demo ETHUSD order), so the
    sent distance is snapped to the symbol grid: 1000 units at 2 digits, 100 at 3, ..."""
    module, adapter = _make_ctrader_request_builder_adapter()
    adapter._symbol_props["ETHUSD"] = module.SymbolScale(
        volume_per_qty=1.0,
        price_digits=digits,
        min_volume=1,
        lot_size=100.0,
        source="broker",
    )
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="ETHUSD",
        action="buy",
        theoretical_price=1925.50,
        timestamp=datetime.now(timezone.utc),
        # 9.62751 below / 9.62749 above: both off-grid below 5 digits.
        metadata={"qty": 1.0, "stop_loss": 1925.50 - 9.62751, "take_profit": 1925.50 + 9.62749},
    )
    request = adapter._build_new_order_request(
        signal, symbol_id=9, volume=_submit_resolved_volume(adapter, signal)
    )
    assert request.relativeStopLoss % grid == 0
    assert request.relativeTakeProfit % grid == 0
    # Snapping floors toward the entry: never beyond the requested distance, and by
    # less than one tick short of it.
    assert 0 <= 962_751 - request.relativeStopLoss < grid
    assert 0 <= 962_749 - request.relativeTakeProfit < grid


def _ethusd_signal(stop_loss: float, take_profit: float | None) -> LiveSignal:
    metadata: dict = {"qty": 1.0, "stop_loss": stop_loss}
    if take_profit is not None:
        metadata["take_profit"] = take_profit
    else:  # stop-only orders need the explicit unbounded policy
        metadata["take_profit_policy"] = "unbounded_exit_on_opposite_signal"
    return LiveSignal(
        deployment_id="dep-1",
        symbol="ETHUSD",
        action="buy",
        theoretical_price=1925.50,
        timestamp=datetime.now(timezone.utc),
        metadata=metadata,
    )


def _seed_digits(module, adapter, digits: int) -> None:
    adapter._symbol_props["ETHUSD"] = module.SymbolScale(
        volume_per_qty=1.0, price_digits=digits, min_volume=1, lot_size=100.0, source="broker"
    )


def test_ctrader_sub_tick_take_profit_is_sent_as_one_tick_never_zero() -> None:
    """A TP under one tick is sent as one tick, not 0 (0 means 'no TP'). Widening a
    take-profit does not add risk."""
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, 2)
    request = adapter._build_new_order_request(
        _ethusd_signal(1925.50 - 5.0, 1925.504), symbol_id=9, volume=1
    )
    assert request.relativeTakeProfit == 1000


def test_ctrader_sub_tick_stop_loss_is_refused_not_widened() -> None:
    """The risk engine sized qty from the requested stop distance; widening a sub-tick
    stop to a full tick would exceed the per-trade risk, so it fails closed."""
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, 2)
    with pytest.raises(ValueError, match=r"SL distance .* below one tick"):
        adapter._build_new_order_request(
            _ethusd_signal(1925.496, 1925.50 + 5.0), symbol_id=9, volume=1
        )
    # Exactly one tick is accepted.
    request = adapter._build_new_order_request(
        _ethusd_signal(1925.49, 1925.60), symbol_id=9, volume=1
    )
    assert request.relativeStopLoss == 1000


@pytest.mark.parametrize("stop", [1925.496, 1925.50 - 0.009])
def test_ctrader_sub_tick_stop_loss_is_refused_for_each_sub_tick_price(stop: float) -> None:
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, 2)
    with pytest.raises(ValueError, match="below one tick"):
        adapter._build_new_order_request(
            _ethusd_signal(stop, 1925.50 + 5.0), symbol_id=9, volume=1
        )


def test_ctrader_sub_tick_stop_loss_is_refused_on_stop_only_order() -> None:
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, 2)
    with pytest.raises(ValueError, match=r"SL distance .* below one tick"):
        adapter._build_new_order_request(
            _ethusd_signal(1925.50 - 0.004, None), symbol_id=9, volume=1
        )
    request = adapter._build_new_order_request(_ethusd_signal(1925.49, None), symbol_id=9, volume=1)
    assert request.relativeStopLoss == 1000
    # "No take profit" is an ABSENT field, never a present zero: the broker
    # rejects a present relativeTakeProfit <= 0 ("SL/TP have to be positive").
    assert not request.HasField("relativeTakeProfit")


@pytest.mark.parametrize(
    ("stop_ticks", "take_ticks", "expected_stop", "expected_take"),
    [
        (1.6, 1.6, 1000, 1000),  # floored toward entry, never widened to 2 ticks
        (2.5, 2.5, 2000, 2000),
        (1.0, 1.0, 1000, 1000),  # exactly one tick accepted
        (2.0, 0.4, 2000, 1000),  # sub-tick TP -> one tick, never 0
    ],
)
def test_ctrader_relative_distances_floor_toward_entry(
    stop_ticks: float, take_ticks: float, expected_stop: int, expected_take: int
) -> None:
    """Rounding must never widen a stop beyond the sized risk (docs/live-risk-consistency.md)."""
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, 2)
    request = adapter._build_new_order_request(
        _ethusd_signal(1925.50 - 0.01 * stop_ticks, 1925.50 + 0.01 * take_ticks),
        symbol_id=9,
        volume=1,
    )
    assert request.relativeStopLoss == expected_stop
    assert request.relativeTakeProfit == expected_take


def test_ctrader_relative_distance_error_names_the_leg() -> None:
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, 2)
    signal = _ethusd_signal(1925.50 - 5.0, float("nan"))
    with pytest.raises(ValueError, match="take_profit: non-finite money value"):
        adapter._build_new_order_request(signal, symbol_id=9, volume=1)


@pytest.mark.parametrize(("scale", "exp"), [(100_000, 5), (10, 1), (1, 0)])
def test_ctrader_price_grid_exponent_requires_power_of_ten(scale: int, exp: int) -> None:
    from live_runner import ctrader_adapter as module

    assert module._power_of_ten_exponent(scale) == exp


@pytest.mark.parametrize("scale", [0, -10, 50_000, 12])
def test_ctrader_price_grid_exponent_rejects_non_power_of_ten(scale: int) -> None:
    from live_runner import ctrader_adapter as module

    with pytest.raises(ValueError, match="power of ten"):
        module._power_of_ten_exponent(scale)


@pytest.mark.parametrize("digits", [6, 8, 10])
def test_ctrader_relative_sl_tp_handles_price_digits_above_five(digits: int) -> None:
    """Symbols finer than the 1/100000 protocol unit keep grid 1 and int64 fields."""
    module, adapter = _make_ctrader_request_builder_adapter()
    _seed_digits(module, adapter, digits)
    request = adapter._build_new_order_request(
        _ethusd_signal(1925.50 - 9.62751, 1925.50 + 9.62749), symbol_id=9, volume=1
    )
    assert isinstance(request.relativeStopLoss, int)
    assert isinstance(request.relativeTakeProfit, int)
    assert request.relativeStopLoss == 962_751
    assert request.relativeTakeProfit == 962_749


def test_ctrader_xau_order_volume_uses_ounce_scale() -> None:
    """XAU qty 5.0 (0.05 lots = 5 oz) resolves to volume 5, not 5000."""
    _module, adapter = _make_ctrader_adapter()
    assert adapter._resolve_order_volume(_ctrader_signal("XAUUSD", {"qty": 5.0})) == 5


@pytest.mark.parametrize("symbol", ["WTIUSD", "XPTUSD", "XPDUSD", "BRENTUSD", "ABCDEF"])
def test_ctrader_non_fx_six_letter_symbols_fail_closed(symbol: str) -> None:
    from live_runner import ctrader_adapter as module

    assert module._fallback_scale_class(symbol) is None
    with pytest.raises(ValueError, match=r"[Uu]nknown cTrader symbol"):
        module._fallback_symbol_scale(symbol)


def test_ctrader_crypto_symbols_fail_closed_not_fx() -> None:
    """Six-letter crypto pairs must not fall into the FX branch."""
    from live_runner import ctrader_adapter as module

    assert module._fallback_scale_class("BTCUSD") is None
    assert module._fallback_scale_class("ETHUSD") is None
    with pytest.raises(ValueError, match=r"[Uu]nknown cTrader symbol"):
        module._fallback_symbol_scale("BTCUSD")


def test_ctrader_disconnect_clears_symbol_session_state() -> None:
    """Reconnects re-fetch broker props; order-symbol map stays bounded."""
    _module, adapter = _make_ctrader_adapter()
    adapter._symbol_props["EURUSD"] = adapter._scale_for("EURUSD")
    adapter._order_id_to_symbol[123] = "EURUSD"
    asyncio.run(adapter.disconnect())
    assert adapter._symbol_props == {}
    assert adapter._order_id_to_symbol == {}


def test_exit_only_metadata_flows_through_adapter_volume_gate(monkeypatch) -> None:
    """Pre-mortem PM1: daemon exit-only metadata must satisfy the adapter's
    volume gate — producer and consumer share one constant, not two
    spellings."""
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    assert EXIT_ONLY_RISK_SIZING_MODE == "exit_only"

    prepared, _qty = _prepare_exit_only(
        monkeypatch, [{"symbol": "EURUSD", "qty": 2.0}], ledger_qty=2.0
    )
    metadata = prepared.metadata
    assert metadata["risk_sizing_mode"] == EXIT_ONLY_RISK_SIZING_MODE
    assert metadata["qty"] == pytest.approx(2.0)
    assert metadata["explicit_qty"] == pytest.approx(2.0)

    _module, adapter = _make_ctrader_adapter()
    assert adapter._resolve_order_volume(prepared) == 2000


def test_unbounded_tp_policy_passes_daemon_guard_with_warning(caplog) -> None:
    """C1: explicit unbounded flag (no invented bracket) passes the daemon."""
    import logging

    from live_runner.daemon import submit_order_with_risk

    deployment = _deployment()
    adapter = _PositionsAdapter(positions=[])
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "stop_loss": 95.0,
            "take_profit_policy": "unbounded_exit_on_opposite_signal",
        },
    )
    with caplog.at_level(logging.WARNING, logger="live_runner.daemon"):
        asyncio.run(submit_order_with_risk(adapter, deployment, signal, pip_value=1.0))
    assert adapter.submitted_signal is not None
    assert "take_profit" not in adapter.submitted_signal.metadata
    assert any("unbounded" in record.message for record in caplog.records)


def test_unbounded_tp_policy_builds_stop_only_requests() -> None:
    """C1: stop-only orders carry a stop leg and no TP leg on both brokers."""
    from live_runner import alpaca_adapter as alpaca_module

    alpaca = alpaca_module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "stop_loss": 95.0,
            "take_profit_policy": "unbounded_exit_on_opposite_signal",
        },
    )
    captured: dict[str, Any] = {}

    def _market_request_cls(**kwargs):
        captured.update(kwargs)
        return ("market", kwargs)

    alpaca._build_order_request(
        signal,
        qty=1.0,
        order_side=OrderSide,
        time_in_force=TimeInForce,
        market_request_cls=_market_request_cls,
        client_order_id="cid-unbounded",
    )
    assert captured["take_profit"] is None
    assert captured["stop_loss"] is not None
    assert str(captured["order_class"]).endswith("OTO")

    _module, cadapter = _make_ctrader_request_builder_adapter()
    csignal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 1.0,
            "stop_loss": 1.05,
            "take_profit_policy": "unbounded_exit_on_opposite_signal",
        },
    )
    request = cadapter._build_new_order_request(
        csignal, symbol_id=7, volume=_submit_resolved_volume(cadapter, csignal)
    )
    assert request.relativeStopLoss == 5000
    # Absent, not zero: a present relativeTakeProfit of 0 is a broker rejection.
    assert not request.HasField("relativeTakeProfit")


def test_ctrader_unbounded_tp_leaves_relative_take_profit_unset_on_the_wire() -> None:
    """Live soak regression (2026-11-25): cTrader rejected the order with
    INVALID_REQUEST "SL/TP have to be positive" because the builder assigned
    ``relativeTakeProfit = 0``. On the proto2 optional int64 field a present
    zero is a VALUE, not "no TP" - the field must be absent. This test uses
    the real generated message so ``HasField`` is the wire truth, not a fake.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAOrderType,
        ProtoOATimeInForce,
        ProtoOATradeSide,
    )

    _module, adapter = _make_ctrader_request_builder_adapter()
    adapter._ProtoOANewOrderReq = ProtoOANewOrderReq
    adapter._ProtoOAOrderType = ProtoOAOrderType
    adapter._ProtoOATradeSide = ProtoOATradeSide
    adapter._ProtoOATimeInForce = ProtoOATimeInForce

    unbounded = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 1.0,
            "stop_loss": 1.05,
            "take_profit_policy": "unbounded_exit_on_opposite_signal",
        },
    )
    request = adapter._build_new_order_request(
        unbounded, symbol_id=7, volume=_submit_resolved_volume(adapter, unbounded)
    )
    assert request.HasField("relativeStopLoss")
    assert request.relativeStopLoss == 5000
    assert not request.HasField("relativeTakeProfit")

    bounded = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.0, "stop_loss": 1.05, "take_profit": 1.2},
    )
    bounded_request = adapter._build_new_order_request(
        bounded, symbol_id=7, volume=_submit_resolved_volume(adapter, bounded)
    )
    assert bounded_request.HasField("relativeTakeProfit")
    assert bounded_request.relativeTakeProfit == 10_000


def test_is_unbounded_tp_rejects_non_dict_metadata() -> None:
    """C1: the unbounded-TP guard never blows up on malformed metadata."""
    from risk.models import UNBOUNDED_TP_POLICY, is_unbounded_tp

    assert is_unbounded_tp(None) is False
    assert is_unbounded_tp("unbounded_exit_on_opposite_signal") is False
    assert is_unbounded_tp({"take_profit_policy": UNBOUNDED_TP_POLICY}) is True
    assert is_unbounded_tp({"take_profit_policy": "bounded"}) is False


def test_non_duplicate_integrity_error_propagates(isolated_db) -> None:
    """C1/CodeRabbit: only a real dedupe_key conflict counts as duplicate."""
    import pytest
    from sqlalchemy.exc import IntegrityError


    signal = _persist_signal(isolated_db)
    execution = LiveExecution(
        signal_id=signal.id,
        actual_price=100.5,
        filled_qty=10.0,
        commission=0.0,
        timestamp=datetime.now(timezone.utc),
        broker_order_id="bo-1",
        dedupe_key="alpaca:exec:conflict-check",
    )
    record = LiveExecutionModel.from_live_execution(execution)

    class _ExplodingSession:
        def exec(self, *args, **kwargs):
            class _Empty:
                def first(self):
                    return None

            return _Empty()

        def add(self, *args, **kwargs):
            return None

        def commit(self):
            raise IntegrityError("INSERT", {}, Exception("CHECK failed"))

        def rollback(self):
            return None

    with pytest.raises(IntegrityError):
        _insert_live_execution_locked(_ExplodingSession(), record)


def test_processor_signal_price_attribution_is_explicit() -> None:
    """C1: processors always stamp signal_price + visible slippage."""
    import pandas as pd

    from signal_bots.ramjet.processor import RamJetSignalProcessor
    from signal_bots.rocketfuel.processor import RocketFuelSignalProcessor

    frame = pd.DataFrame(
        {
            "open": [100.0] * 60,
            "high": [101.0] * 60,
            "low": [99.0] * 60,
            "close": [100.0] * 60,
            "volume": [1000.0] * 60,
        }
    )
    raw = {"symbol": "AAPL", "action": "buy", "signal_price": 99.5}
    ramjet = RamJetSignalProcessor({"ram_jet": {"candle_timeframe": "5Min"}}).process_signal(
        raw, frame
    )
    assert ramjet.metadata["signal_price"] == pytest.approx(99.5)
    assert ramjet.metadata["slippage_vs_signal"] == pytest.approx(0.5)

    rocket = RocketFuelSignalProcessor(
        {"rocket_fuel": {"candle_timeframe": "5Min", "variant": "longsonly"}}
    ).process_signal(raw, frame)
    assert rocket.metadata["signal_price"] == pytest.approx(99.5)
    assert rocket.metadata["slippage_vs_signal"] == pytest.approx(0.5)
    assert rocket.take_profit is None
    assert (
        rocket.metadata["take_profit_policy"] == "unbounded_exit_on_opposite_signal"
    )


def test_save_live_signal_dedups_non_discord_redelivery_by_idempotency_key(isolated_db):
    """C1: internal/replay redeliveries with a stable key return canonical."""
    _database = isolated_db

    def _signal():
        return LiveSignal(
            deployment_id="dep-1",
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
            metadata={"idempotency_key": "replay-abc-123"},
        )

    first_id, first_created = save_live_signal(_signal())
    second_id, second_created = save_live_signal(_signal())

    assert first_created is True
    assert second_created is False
    assert second_id == first_id


def test_save_live_signal_distinct_keys_persist_separately(isolated_db):
    """Different idempotency keys must not collapse distinct signals."""
    _database = isolated_db

    def _signal(key: str):
        return LiveSignal(
            deployment_id="dep-1",
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
            metadata={"idempotency_key": key},
        )

    assert save_live_signal(_signal("k-1"))[1] is True
    assert save_live_signal(_signal("k-2"))[1] is True


def test_save_live_execution_derives_stable_key_without_dedupe_key(isolated_db):
    """C1: key-less fills get a deterministic key — redelivery skips."""
    _database = isolated_db
    parent = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        metadata={},
    )
    save_live_signal(parent)
    signal_id = parent.id
    execution = LiveExecution(
        signal_id=signal_id,
        actual_price=50.0,
        filled_qty=10.0,
        commission=0.0,
        timestamp=datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc),
        broker_order_id="bo-1",
        dedupe_key=None,
    )
    assert save_live_execution(execution) is True
    assert save_live_execution(execution) is False


def test_ctrader_adapter_treats_incoming_qty_as_binding(monkeypatch) -> None:
    """B2/C1: size exactly once upstream — submit trades the passed qty,
    never a metadata self-declaration."""
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "qty": 999_999.0,
            "stop_loss": 1.05,
            "take_profit": 1.2,
        },
    )
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: (str(signal.id), True))
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda _sid, _oid, *, submitted_at=None, acknowledged_at=None: True,
    )
    volumes: list[int] = []
    _m, mm = _ctrader_messages()

    async def _send(request, **_kwargs):
        volumes.append(request.volume)
        return _ctrader_exec_event(
            order=_ctrader_order_proto(order_id=777),
            execution_type=mm.ProtoOAExecutionType.ORDER_ACCEPTED,
        )

    adapter._submit_new_order_request = _send
    adapter._extract_order_id_from_payload = lambda _payload: 777

    assert asyncio.run(adapter.submit_order(signal, qty=2.0)) == "777"
    assert volumes == [2000]


def _ctrader_submit_harness(monkeypatch):
    """A connected cTrader adapter with the broker boundary stubbed out.

    Returns ``(module, adapter, saved, volumes)``: ``saved`` collects the
    signals handed to ``save_live_signal`` and ``volumes`` the order volumes
    the wire request carried.
    """
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    saved: list[LiveSignal] = []
    volumes: list[int] = []

    monkeypatch.setattr(
        module,
        "save_live_signal",
        lambda persisted: saved.append(persisted) or (str(persisted.id), True),
    )
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda _sid, _oid, *, submitted_at=None, acknowledged_at=None: True,
    )

    _m, mm = _ctrader_messages()

    async def _send(request, **_kwargs):
        volumes.append(request.volume)
        return _ctrader_exec_event(
            order=_ctrader_order_proto(order_id=777),
            execution_type=mm.ProtoOAExecutionType.ORDER_ACCEPTED,
        )

    adapter._submit_new_order_request = _send
    adapter._extract_order_id_from_payload = lambda _payload: 777
    return module, adapter, saved, volumes


def _recording_close_request_builder(adapter, close_volumes: list[int]):
    """A ``_build_close_position_request`` stand-in returning the real proto.

    Records the resolved broker volume and stamps ``positionId``/``volume``
    on a genuine ``ProtoOAClosePositionReq`` so the submit path sees the wire
    shape a broker would (``isinstance`` close-request checks included).
    """

    def _build(*, position_id: int, volume: int):
        close_volumes.append(volume)
        request = adapter._ProtoOAClosePositionReq()
        request.positionId = position_id
        request.volume = volume
        return request

    return _build


def test_ctrader_submit_persists_the_normalized_qty_it_sends(monkeypatch) -> None:
    """The persisted requested qty is the volume-grid quantity actually sent,
    not the unrounded risk-sized qty.

    Live repro (cTrader demo 49714635, 2026-11-26): an entry sized 1174.9875
    was floored onto the broker volume grid and filled 1174; the persisted
    ``qty``/``explicit_qty`` kept the unrounded size, so broker reconciliation
    expected a working order for the sub-step remainder forever.
    """
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    # EURUSD fallback scale: volume_per_qty 1000, step_volume 1 -> one qty
    # unit is 1000 broker volume units and the grid step is 0.001 qty.
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 1.05, "take_profit": 1.2},
    )

    assert asyncio.run(adapter.submit_order(signal, qty=2.0007)) == "777"

    # 2.0007 qty -> 2000.7 volume units -> floored to 2000 -> 2.0 qty units.
    assert volumes == [2000]
    assert saved[0].metadata["qty"] == pytest.approx(2.0)
    assert saved[0].metadata["explicit_qty"] == pytest.approx(2.0)
    # Idempotent: the request builders re-resolve the volume from the
    # normalized signal, and it must still be the volume actually sent.
    assert adapter._resolve_order_volume(saved[0]) == volumes[0]


def test_ctrader_exit_submit_persists_the_floored_qty_it_sends(monkeypatch) -> None:
    """Same invariant on the exit path: the close's persisted qty is the
    floored volume-grid quantity, matching the close request's volume."""
    _module, adapter, saved, _volumes = _ctrader_submit_harness(monkeypatch)
    adapter._position_ids_by_symbol = {"EURUSD": (7,)}
    close_volumes: list[int] = []

    monkeypatch.setattr(
        adapter,
        "_build_close_position_request",
        _recording_close_request_builder(adapter, close_volumes),
    )
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, "risk_sizing_mode": "exit_only"},
    )

    assert asyncio.run(adapter.submit_order(signal, qty=1.3336)) == "777"

    # 1.3336 qty -> 1333.6 volume units -> floored to the 0.001-qty grid: 1333.
    assert close_volumes == [1333]
    assert saved[0].metadata["qty"] == pytest.approx(1.333)
    assert saved[0].metadata["explicit_qty"] == pytest.approx(1.333)
    # Same idempotency invariant on the exit path.
    assert adapter._resolve_order_volume(saved[0]) == close_volumes[0]


def test_ctrader_submit_refuses_a_normalized_qty_above_the_binding_qty(
    monkeypatch,
) -> None:
    """If volume resolution ever produced a qty above the risk-sized binding
    qty (a future round-up), persisting it would both place an oversized
    order and hide the excess from reconciliation. The overshoot guard must
    refuse before the send, marked as provably not submitted."""
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    # EURUSD fallback scale: volume_per_qty 1000, so 2500 units is 2.5 qty -
    # well above the 2.0007 binding qty and far outside the noise band.
    monkeypatch.setattr(adapter, "_resolve_order_volume", lambda _signal: 2_500)
    submit = adapter.submit_order(_ctrader_entry_signal(), qty=2.0007)

    with pytest.raises(ValueError, match="exceeds the binding qty") as excinfo:
        asyncio.run(submit)

    assert is_order_not_submitted(excinfo.value)
    assert saved == []
    assert volumes == []


def test_ctrader_submit_accepts_a_binding_qty_within_float_noise_below_a_grid_point(
    monkeypatch,
) -> None:
    """The overshoot guard's tolerance band must admit float noise: a
    risk-sized qty a hair below a grid point (2.0 - 1e-10) lands on that grid
    point and is a legitimate submit, not an overshoot to refuse."""
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)

    assert (
        asyncio.run(adapter.submit_order(_ctrader_entry_signal(), qty=2.0 - 1e-10))
        == "777"
    )

    assert volumes == [2000]
    assert saved[0].metadata["qty"] == pytest.approx(2.0)


def test_ctrader_submit_refuses_a_sub_step_overshoot_of_the_binding_qty(
    monkeypatch,
) -> None:
    """The tolerance band must stay far below one grid step: a resolution one
    step (0.001 qty) above the grid floor of the binding qty overshoots it by
    less than a step (2.001 vs 2.0007) and must still be refused before the
    send, marked as provably not submitted."""
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    monkeypatch.setattr(adapter, "_resolve_order_volume", lambda _signal: 2_001)
    submit = adapter.submit_order(_ctrader_entry_signal(), qty=2.0007)

    with pytest.raises(ValueError, match="exceeds the binding qty") as excinfo:
        asyncio.run(submit)

    assert is_order_not_submitted(excinfo.value)
    assert saved == []
    assert volumes == []


def test_ctrader_submit_refuses_when_qty_normalization_is_not_idempotent(
    monkeypatch,
) -> None:
    """The request builders re-resolve the volume from the normalized signal;
    if that disagrees with the volume resolved from the binding qty, the wire
    request and the persisted qty would diverge. Refuse before the send,
    marked as provably not submitted."""
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    resolutions = {"n": 0}

    def _resolve(_signal):
        resolutions["n"] += 1
        # The binding-qty resolution is the real floored volume; every later
        # resolution disagrees, as a non-idempotent resolution would.
        return 2_000 if resolutions["n"] == 1 else 2_001

    monkeypatch.setattr(adapter, "_resolve_order_volume", _resolve)
    submit = adapter.submit_order(_ctrader_entry_signal(), qty=2.0007)

    with pytest.raises(RuntimeError, match="not idempotent") as excinfo:
        asyncio.run(submit)

    assert is_order_not_submitted(excinfo.value)
    assert saved == []
    assert volumes == []


def test_ctrader_exit_submit_refuses_when_qty_normalization_is_not_idempotent(
    monkeypatch,
) -> None:
    """Same fail-closed invariant on the exit path: the close request's
    volume is re-resolved from the normalized signal, so a non-idempotent
    resolution must refuse before the send, marked as not submitted."""
    _module, adapter, saved, _volumes = _ctrader_submit_harness(monkeypatch)
    adapter._position_ids_by_symbol = {"EURUSD": (7,)}
    resolutions = {"n": 0}

    def _resolve(_signal):
        resolutions["n"] += 1
        return 1_333 if resolutions["n"] == 1 else 1_334

    monkeypatch.setattr(adapter, "_resolve_order_volume", _resolve)
    monkeypatch.setattr(
        adapter,
        "_build_close_position_request",
        _recording_close_request_builder(adapter, []),
    )
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, "risk_sizing_mode": "exit_only"},
    )
    submit = adapter.submit_order(signal, qty=1.3336)

    with pytest.raises(RuntimeError, match="not idempotent") as excinfo:
        asyncio.run(submit)

    assert is_order_not_submitted(excinfo.value)
    assert saved == []


def _ctrader_volume_resolution_spy(adapter, monkeypatch, seen_qty: list[float]):
    """Count and record every ``_resolve_order_volume`` call of one submit.

    Wraps the real resolver so the recorded volumes and the qty each call read
    are the genuine ones: the call COUNT is what the single-resolution
    invariant pins, and the recorded qty is what shows which signal state each
    call resolved from.
    """
    resolver = adapter._resolve_order_volume

    def _spy(signal):
        seen_qty.append(float((signal.metadata or {}).get("qty")))
        return resolver(signal)

    monkeypatch.setattr(adapter, "_resolve_order_volume", _spy)


def test_ctrader_submit_resolves_order_volume_once_and_sends_that_volume(
    monkeypatch,
) -> None:
    """The entry path resolves the broker volume ONCE and hands that value to
    the request builder.

    Resolution is deliberate exactly twice: the binding qty (what the risk
    engine sized upstream), then the volume-grid quantity the submit persists -
    the qty CHANGED between the two, so the second call is the idempotency
    guard, not a duplicate. Anything else (a third resolution for the wire
    request) would let a symbol scale that moved during an intervening await
    put a different size on the wire than the persisted qty describes.
    """
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    seen_qty: list[float] = []
    _ctrader_volume_resolution_spy(adapter, monkeypatch, seen_qty)

    assert asyncio.run(adapter.submit_order(_ctrader_entry_signal(), qty=2.0007)) == "777"

    assert len(seen_qty) == 2
    # First from the binding qty, second from the normalized one the submit
    # persists - the state the guard re-resolves.
    assert seen_qty[0] == pytest.approx(2.0007)
    assert seen_qty[1] == pytest.approx(2.0)
    # The wire volume is the once-resolved volume (2000.7 floored to 2000) and
    # the persisted qty is exactly the quantity that volume represents.
    assert volumes == [2000]
    assert saved[0].metadata["qty"] == pytest.approx(2.0)
    assert saved[0].metadata["explicit_qty"] == pytest.approx(2.0)


def test_ctrader_exit_submit_resolves_order_volume_once_and_sends_that_volume(
    monkeypatch,
) -> None:
    """Same invariant on the exit path: one resolution, one idempotency guard,
    and the close request carries the resolved volume. A second resolution for
    the close is a duplicate - nothing the close needs changes in between.
    """
    _module, adapter, saved, _volumes = _ctrader_submit_harness(monkeypatch)
    adapter._position_ids_by_symbol = {"EURUSD": (7,)}
    close_volumes: list[int] = []

    monkeypatch.setattr(
        adapter,
        "_build_close_position_request",
        _recording_close_request_builder(adapter, close_volumes),
    )
    seen_qty: list[float] = []
    _ctrader_volume_resolution_spy(adapter, monkeypatch, seen_qty)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, "risk_sizing_mode": "exit_only"},
    )

    assert asyncio.run(adapter.submit_order(signal, qty=1.3336)) == "777"

    assert len(seen_qty) == 2
    assert seen_qty[0] == pytest.approx(1.3336)
    assert seen_qty[1] == pytest.approx(1.333)
    assert close_volumes == [1333]
    assert saved[0].metadata["qty"] == pytest.approx(1.333)


def test_ctrader_exit_submit_keeps_the_resolved_close_volume_when_the_scale_moves(
    monkeypatch,
) -> None:
    """The exit variant of the mid-submit scale move - and the live one.

    The daemon strips every pip-value key from an exit (``_PIP_VALUE_METADATA_KEYS``
    in ``live_runner/daemon.py``: a close is sized from the broker book, so no
    pip value can describe it), so a close is units-less and cannot fail closed on
    a scale move. It must also not be resized by one. On main the close request
    re-resolved its volume and read the moved scale, sending 200 broker units
    against a position holding 2000 - closing a tenth of it; the close now carries
    the volume resolved once, which is the position's own broker volume.
    """
    from live_runner import ctrader_adapter as module

    _module, adapter, saved, _volumes = _ctrader_submit_harness(monkeypatch)
    adapter._position_ids_by_symbol = {"EURUSD": (7,)}
    close_volumes: list[int] = []

    monkeypatch.setattr(
        adapter,
        "_build_close_position_request",
        _recording_close_request_builder(adapter, close_volumes),
    )

    async def _refresh_then_resolve(symbol: str) -> int:
        # A concurrent reconnect/props refresh lands during the submit's await:
        # the cached scale moves from 1000 to 100 units per qty.
        adapter._symbol_props["EURUSD"] = module.SymbolScale(
            volume_per_qty=100.0,
            price_digits=5,
            min_volume=1,
            lot_size=10_000.0,
            source="broker",
        )
        return 1

    monkeypatch.setattr(adapter, "_resolve_symbol_id", _refresh_then_resolve)
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True, "risk_sizing_mode": "exit_only"},
    )

    assert asyncio.run(adapter.submit_order(signal, qty=2.0)) == "777"

    # The position's own broker volume (qty 2.0 at 1000 units per qty), NOT the
    # 200 a re-resolution against the moved scale would have produced.
    assert close_volumes == [2000]
    assert saved[0].metadata["qty"] == pytest.approx(2.0)


def test_ctrader_submit_refuses_a_volume_input_that_changes_after_normalization(
    monkeypatch,
) -> None:
    """The one re-resolution is the guard for a state change between the two
    calls: the symbol scale moves (a props refresh landing between the binding
    resolution and the normalized one), so the volume the normalized qty
    resolves to no longer reproduces the volume the submit normalized to. The
    submit must refuse instead of persisting a qty that describes a different
    order than the one sent.
    """
    from live_runner import ctrader_adapter as module

    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    resolutions = {"n": 0}
    resolver = adapter._resolve_order_volume

    def _move_scale_then_resolve(signal):
        resolutions["n"] += 1
        if resolutions["n"] == 2:
            # A reconnect's props fetch replaces the cached scale mid-submit.
            adapter._symbol_props["EURUSD"] = module.SymbolScale(
                volume_per_qty=100.0,
                price_digits=5,
                min_volume=1,
                lot_size=10_000.0,
                source="broker",
            )
        return resolver(signal)

    monkeypatch.setattr(adapter, "_resolve_order_volume", _move_scale_then_resolve)
    submit = adapter.submit_order(_ctrader_entry_signal(), qty=2.0007)

    with pytest.raises(RuntimeError, match="not idempotent") as excinfo:
        asyncio.run(submit)

    assert is_order_not_submitted(excinfo.value)
    assert saved == []
    assert volumes == []


def test_ctrader_submit_keeps_the_resolved_volume_when_the_scale_moves_mid_submit(
    monkeypatch,
) -> None:
    """A scale change AFTER the normalization guard must not reach the wire.

    The persisted qty has already been normalized to the volume resolved once;
    resolving again for the request build would read the moved scale and send a
    different size than the signal records. The submit therefore hands the
    request builder the volume it resolved and validated, so wire volume and
    persisted qty cannot diverge.
    """
    from live_runner import ctrader_adapter as module

    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)

    async def _refresh_then_resolve(symbol: str) -> int:
        # A concurrent reconnect/props refresh lands during the submit's await:
        # the cached scale moves from 1000 to 100 units per qty.
        adapter._symbol_props["EURUSD"] = module.SymbolScale(
            volume_per_qty=100.0,
            price_digits=5,
            min_volume=1,
            lot_size=10_000.0,
            source="broker",
        )
        return 1

    monkeypatch.setattr(adapter, "_resolve_symbol_id", _refresh_then_resolve)

    assert asyncio.run(adapter.submit_order(_ctrader_entry_signal(), qty=2.0007)) == "777"

    # 2000 units (the volume resolved once from the binding qty), NOT the 200 a
    # re-resolution against the moved scale would have produced.
    assert volumes == [2000]
    assert saved[0].metadata["qty"] == pytest.approx(2.0)


def test_ctrader_submit_keeps_the_sizing_pip_value_through_normalization(
    monkeypatch,
) -> None:
    """The pre-build #146 re-check reads ``pip_value_units_per_qty`` off the
    normalized signal, so normalization must not strip it.

    A broader metadata cleanup that dropped the key would leave the re-check
    with no units and silently skip - sending a pre-move volume on a daemon
    entry, with nothing on the wire to show the scale moved. This pins that the
    key the refusal rests on survives to the persisted signal.
    """
    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)
    entry_metadata = dict(_ctrader_entry_signal().metadata or {})
    entry_metadata.update(
        {"pip_value_units_per_qty": 10.0, "pip_value_source": "broker"}
    )
    daemon_signal = _ctrader_entry_signal().model_copy(
        update={"metadata": entry_metadata}
    )

    assert asyncio.run(adapter.submit_order(daemon_signal, qty=2.0007)) == "777"

    assert volumes == [2000]
    assert saved[0].metadata["pip_value_units_per_qty"] == 10.0
    assert saved[0].metadata["pip_value_source"] == "broker"


def test_ctrader_submit_refuses_a_daemon_entry_whose_scale_moved_mid_submit(
    monkeypatch,
) -> None:
    """#146: a scale move in that same window must still refuse a daemon entry.

    Daemon entries carry ``pip_value_units_per_qty`` (``live_runner/daemon.py``
    writes it), and the builder's own resolution used to re-run the "scale
    changed since sizing" check after ``submit_order``'s awaits - so on main a
    scale refresh landing in this window refused the order instead of sending
    it. The builder no longer re-resolves, so the check is re-run explicitly
    before the request is built: the size the risk engine covered was computed
    against the old scale, so the submit must fail closed rather than send the
    pre-move volume.

    This is the daemon variant of
    ``test_ctrader_submit_keeps_the_resolved_volume_when_the_scale_moves_mid_submit``,
    which pins the units-less variant that main sent.
    """
    from live_runner import ctrader_adapter as module

    _module, adapter, saved, volumes = _ctrader_submit_harness(monkeypatch)

    async def _refresh_then_resolve(symbol: str) -> int:
        # A concurrent reconnect/props refresh lands during the submit's await:
        # the cached scale moves from 1000 to 100 units per qty, i.e. from 10.0
        # to 1.0 pip-value units per qty.
        adapter._symbol_props["EURUSD"] = module.SymbolScale(
            volume_per_qty=100.0,
            price_digits=5,
            min_volume=1,
            lot_size=10_000.0,
            source="broker",
        )
        return 1

    monkeypatch.setattr(adapter, "_resolve_symbol_id", _refresh_then_resolve)
    daemon_signal = _ctrader_entry_signal().model_copy(
        update={
            "metadata": {
                "pip_value_units_per_qty": 10.0,
                "pip_value_source": "broker",
            }
        }
    )
    submit = adapter.submit_order(daemon_signal, qty=2.0007)

    with pytest.raises(ValueError, match="changed since sizing") as excinfo:
        asyncio.run(submit)

    assert "10.0 -> 1.0" in str(excinfo.value)
    assert is_order_not_submitted(excinfo.value)
    assert saved == []
    assert volumes == []


def test_ctrader_volume_resolution_is_idempotent_at_the_int32_bound(
    monkeypatch,
) -> None:
    """The submit path's exact-int idempotency compare must hold for every
    volume the cTrader protocol can express (int32): the volume -> qty ->
    volume float round-trip error stays near 1e-7 units at INT32_MAX, far
    inside the lot-grid floor's 1e-6-unit noise band, so re-resolving from
    the normalized qty cannot land one unit off and false-positive the
    guard."""
    _module, adapter, _saved, _volumes = _ctrader_submit_harness(monkeypatch)
    # EURUSD fallback scale: volume_per_qty 1000, step_volume 1. The largest
    # whole-qty volume below INT32_MAX (2147483647) is 2_147_483_000 units.
    volume = 2_147_483_000
    signal = _ctrader_entry_signal().model_copy(
        update={"metadata": {"qty": volume / 1000.0}}
    )

    assert adapter._resolve_order_volume(signal) == volume


def _ctrader_entry_signal() -> LiveSignal:
    return LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 1.09, "take_profit": 1.12},
    )


def test_ctrader_pre_submit_refusal_is_marked_as_not_submitted(monkeypatch) -> None:
    """A local refusal proves nothing reached the broker.

    The submission lease may be released on this, because retrying cannot
    duplicate an order that was never sent.
    """
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: None)
    monkeypatch.setattr(adapter, "_validate_pre_persistence", lambda _signal: None)

    with pytest.raises(ValueError, match="finite and positive") as raised:
        asyncio.run(adapter.submit_order(_ctrader_entry_signal(), qty=0.0))

    assert is_order_not_submitted(raised.value) is True


def test_ctrader_broker_write_failure_is_not_marked_as_not_submitted(
    monkeypatch,
) -> None:
    """A failure of the send itself may still have reached the broker."""
    module, adapter = _make_ctrader_adapter()
    adapter._connected = True
    adapter._authenticated = True
    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: None)
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(module, "save_live_signal", lambda _signal: ("sig-1", True))
    monkeypatch.setattr(adapter, "_validate_pre_persistence", lambda _signal: None)
    monkeypatch.setattr(adapter, "_resolve_order_volume", lambda _signal: 1.0)
    monkeypatch.setattr(
        adapter,
        "_build_new_order_request",
        lambda signal, *, symbol_id, volume, label=None: object(),
    )

    async def _resolve_symbol_id(_symbol: str) -> int:
        return 1

    async def _send(_request):
        raise RuntimeError("connection lost after send")

    monkeypatch.setattr(adapter, "_resolve_symbol_id", _resolve_symbol_id)
    monkeypatch.setattr(adapter, "_submit_new_order_request", _send)

    with pytest.raises(RuntimeError, match="connection lost") as raised:
        asyncio.run(adapter.submit_order(_ctrader_entry_signal(), qty=1.0))

    assert is_order_not_submitted(raised.value) is False



def test_create_live_deployment_validates_against_the_broker_identity(
    isolated_db, monkeypatch
) -> None:
    """A Discord deployment is validated against its account's broker number.

    The check compares the account's *broker-reported* identity with the number
    configured for the route. If the caller passes an empty identity, every
    correctly routed deployment is rejected; if it skips the accounts-env, the
    route resolves to the stale static table instead of the configured label.
    """
    _database = isolated_db
    monkeypatch.setattr(
        "live_runner.accounts_env.load",
        lambda *_args, **_kwargs: {
            "ALPACA_ACCOUNT_NAME_ACC1": "RamJet",
            "ALPACA_ACCOUNT_NUMBER_ACC1": "PA-LABELLED-RAMJET",
        },
    )
    from shared.models import STORED_ROW_CONTEXT

    # Discord ingestion is retired, so the source only exists on stored rows;
    # the route check in create_live_deployment still guards them.
    deployment = LiveDeploymentConfig.model_validate(
        {
            "id": str(uuid4()),
            "strategy_name": "discord::ramjet",
            "account_id": "acc-1",
            "symbols": ["AAPL"],
            "timeframe": "1h",
            "status": "ACTIVE",
            "signal_source": "discord",
            "signal_source_type": "discord",
            "signal_source_id": "RAMJET",
            "signal_config": {
                "service_name": "ramjet",
                "channel_id": "100000000000000002",
            },
            "settings": {"max_risk_per_trade": 0.01, "max_total_exposure": 0.05},
        },
        context={STORED_ROW_CONTEXT: True},
    )

    ensure_live_account("acc-1", "alpaca", broker_login="PA-LABELLED-RAMJET")
    created = create_live_deployment(deployment)
    assert str(created.id) == str(deployment.id)

    # An account on a different broker number must be refused, not stored.
    ensure_live_account("acc-2", "alpaca", broker_login="PA-SOMEONE-ELSE")
    with pytest.raises(ValueError, match="must route to Alpaca account"):
        create_live_deployment(
            deployment.model_copy(update={"id": str(uuid4()), "account_id": "acc-2"})
        )


# ── cTrader volume step: risk-sized volume must land on the broker grid ───────


def _load_eurusd_demo_props(adapter, *, step_volume: int | None) -> None:
    """Load EURUSD props as the cTrader demo reports them (2026-11-13).

    lotSize 10_000_000 and minVolume/stepVolume 100_000 are broker volume units
    (cents of the base currency): one lot is 100_000 EUR, the minimum and the
    grid are 1_000 EUR.
    """
    protobuf = pytest.importorskip("ctrader_open_api.messages.OpenApiMessages_pb2")
    model = pytest.importorskip("ctrader_open_api.messages.OpenApiModelMessages_pb2")
    response = protobuf.ProtoOASymbolByIdRes()
    symbol = model.ProtoOASymbol()
    symbol.symbolId = 1
    symbol.digits = 5
    symbol.pipPosition = 4
    symbol.lotSize = 10_000_000
    symbol.minVolume = 100_000
    if step_volume is not None:
        symbol.stepVolume = step_volume
    response.symbol.append(symbol)

    async def _send_request(_request, *, timeout_seconds=15):
        return response

    adapter._send_request_with_refresh_retry = _send_request
    asyncio.run(adapter._load_symbol_props_into_cache({"EURUSD": 1}))


def test_ctrader_broker_step_volume_is_cached() -> None:
    _module, adapter = _make_ctrader_adapter()
    _load_eurusd_demo_props(adapter, step_volume=100_000)

    scale = adapter._scale_for("EURUSD")
    assert scale.source == "broker"
    assert scale.step_volume == 100_000


@pytest.mark.parametrize(
    ("qty", "expected_volume"),
    [
        # Demo repro: qty 18.088... sized to volume 1_808_803, which cTrader
        # rejected with TRADING_BAD_VOLUME ("must be multiple of volume step").
        (18.08803, 1_800_000),
        # Exactly the broker minimum is accepted (refusal is strictly below).
        (1.0, 100_000),
        (1.0499, 100_000),
        (1.9999, 100_000),
        (2.0, 200_000),
    ],
)
def test_ctrader_order_volume_is_floored_to_broker_step(
    qty: float, expected_volume: int
) -> None:
    _module, adapter = _make_ctrader_adapter()
    _load_eurusd_demo_props(adapter, step_volume=100_000)

    volume = adapter._resolve_order_volume(_ctrader_signal("EURUSD", {"qty": qty}))

    assert volume == expected_volume
    assert volume % 100_000 == 0
    # Never rounded up past the risk-sized volume.
    assert volume <= qty * adapter._scale_for("EURUSD").volume_per_qty


def test_ctrader_volume_floored_below_minimum_is_refused_not_upsized() -> None:
    _module, adapter = _make_ctrader_adapter()
    _load_eurusd_demo_props(adapter, step_volume=100_000)

    signal = _ctrader_signal("EURUSD", {"qty": 0.9994})
    with pytest.raises(ValueError, match="below the broker minimum"):
        adapter._resolve_order_volume(signal)


def test_ctrader_new_order_request_volume_is_on_broker_step() -> None:
    _module, adapter = _make_ctrader_request_builder_adapter()
    _load_eurusd_demo_props(adapter, step_volume=100_000)
    adapter._symbol_name_to_id = {"EURUSD": 1}
    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.10504,
        timestamp=datetime.now(timezone.utc),
        metadata={"qty": 1.4, "stop_loss": 1.10304, "take_profit": 1.10904},
    )

    # The submit path resolves the volume once (1.4 qty floored onto the
    # 100_000-unit broker grid) and hands that value to the request builder,
    # which must put exactly it on the wire.
    resolved_volume = _submit_resolved_volume(adapter, signal)
    assert resolved_volume == 100_000

    request = adapter._build_new_order_request(signal, symbol_id=1, volume=resolved_volume)

    assert request.volume == 100_000


def test_ctrader_missing_step_volume_keeps_unrounded_volume() -> None:
    """No broker grid and no fallback grid: the volume is not altered."""
    _module, adapter = _make_ctrader_adapter()
    _load_eurusd_demo_props(adapter, step_volume=None)

    assert adapter._scale_for("EURUSD").step_volume == 1
    assert adapter._resolve_order_volume(_ctrader_signal("EURUSD", {"qty": 1.23456})) == 123_456


@pytest.mark.parametrize(
    ("qty", "volume_per_qty", "step", "expected"),
    [
        # Demo finding (#184): qty 34.66 rounded UP to 35 and lost $10.09 at the
        # stop on a $10 risk budget.
        (34.66, 1.0, 1, 34),
        (34.66, 1.0, 5, 30),
        (0.5, 1.0, 1, None),  # floors to 0 -> refused, not rounded up to 1
        (5.9999, 1000.0, 1, 5999),
        (5.9999, 1000.0, 1000, 5000),
        (0.29, 100.0, 1, 29),  # float error must not floor 28.999... to 28
        (2.0, 1000.0, 1, 2000),
    ],
)
def test_ctrader_entry_volume_never_rounds_risk_up(
    qty: float, volume_per_qty: float, step: int, expected: int | None
) -> None:
    module, _adapter = _make_ctrader_adapter()
    if expected is None:
        with pytest.raises(ValueError, match="past the risk budget"):
            module._qty_to_broker_volume(qty, volume_per_qty)
        return
    volume = module._floor_to_volume_step(
        module._qty_to_broker_volume(qty, volume_per_qty), step
    )
    assert volume == expected
    assert volume <= qty * volume_per_qty * (1 + 1e-9)
    # Risk at the stop (loss per volume unit * volume) stays within budget.
    loss_per_unit = 10.0 / (qty * volume_per_qty)
    assert loss_per_unit * volume <= 10.0 + 1e-9


def test_ctrader_sub_unit_qty_with_unit_step_is_refused_not_upsized() -> None:
    _module, adapter = _make_ctrader_adapter()
    _load_eurusd_demo_props(adapter, step_volume=None)  # step falls back to 1
    signal = _ctrader_signal("EURUSD", {"qty": 0.0004})

    with pytest.raises(ValueError):
        adapter._resolve_order_volume(signal)


def test_ctrader_close_all_sends_full_unfloored_position_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, adapter = _make_ctrader_adapter()
    # The fake book never empties, so the close would poll it for the full settle
    # window. The volume that was sent is known after the first read.
    monkeypatch.setattr(module, "_CLOSE_CONFIRM_SETTLE_SECONDS", 0.0)
    _load_eurusd_demo_props(adapter, step_volume=100_000)
    sent: list[tuple[int, int]] = []
    _m, mm = _ctrader_messages()

    async def _fetch():
        # 1_234_567 is off the step grid: a close must still send it whole.
        position = mm.ProtoOAPosition()
        position.positionId = 7
        position.tradeData.volume = 1_234_567
        return [position]

    async def _send(request, *, timeout_seconds=15):
        sent.append((request.positionId, request.volume))
        return _ctrader_exec_event()

    adapter._fetch_open_positions = _fetch
    adapter.ctid_trader_account_id = 1
    adapter._send_request_with_refresh_retry = _send
    adapter._raise_for_refused_control_response = lambda _r: None

    asyncio.run(adapter.close_all_positions())

    assert sent == [(7, 1_234_567)]


# ── Alpaca bracket entries: whole shares and penny-grid SL/TP ─────────────────
#
# Reproduced on Alpaca paper (2026-11-13) through daemon.prepare_order_with_risk:
#   - TP 369.04400000000004 -> HTTP 422 "sub-penny increment does not fulfill
#     minimum pricing criteria"
#   - qty 7.0422 (risk-sized) -> HTTP 422 "fractional orders must have
#     order_class=simple"
# With qty 7 and SL/TP 347.75 / 369.04 the same bracket was accepted.


def _alpaca_bracket_adapter(monkeypatch, **broker_kwargs):
    from live_runner import alpaca_adapter as module

    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    adapter._connected = True
    client = FakeAlpacaTradingClient(**broker_kwargs)
    adapter._trading_client = client
    saved: list[LiveSignal] = []

    def _save(signal):
        saved.append(signal)
        return str(signal.id), True

    monkeypatch.setattr(module, "save_live_signal", _save)
    monkeypatch.setattr(
        module,
        "set_live_signal_broker_order_id",
        lambda sid, oid, *, submitted_at=None, acknowledged_at=None: True,
    )
    return adapter, client, saved


def _alpaca_entry(action: str, price: float, sl: float, tp: float) -> LiveSignal:
    return LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action=action,
        theoretical_price=price,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": sl, "take_profit": tp},
    )


def test_alpaca_bracket_entry_floors_qty_and_rounds_levels_toward_entry(monkeypatch):
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 354.85, 347.75300000000004, 369.04400000000004)

    asyncio.run(adapter.submit_order(signal, qty=7.045195857404557))

    request = client.submission_requests[0]
    assert float(request.qty) == 7.0
    # Buy: the stop rounds UP (toward the entry, less risk than sized), the
    # target rounds DOWN (never beyond the requested level).
    assert float(request.stop_loss.stop_price) == 347.76
    assert float(request.take_profit.limit_price) == 369.04
    # The persisted signal records exactly what was submitted.
    assert saved[0].metadata["qty"] == 7.0
    assert saved[0].metadata["explicit_qty"] == 7.0
    assert saved[0].metadata["stop_loss"] == 347.76
    assert saved[0].metadata["take_profit"] == 369.04


def test_alpaca_short_bracket_entry_rounds_levels_toward_entry(monkeypatch):
    # A long-only account can sell only what it holds: seed the position the
    # bracket entry is exiting, or the broker refuses the short at submit.
    adapter, client, _saved = _alpaca_bracket_adapter(
        monkeypatch,
        positions=[FakeAlpacaPositionRow(symbol="AAPL", qty="10", avg_entry_price="100")],
    )
    signal = _alpaca_entry("sell", 100.0, 102.0049, 95.0051)

    asyncio.run(adapter.submit_order(signal, qty=3.9))

    request = client.submission_requests[0]
    assert float(request.qty) == 3.0
    assert float(request.stop_loss.stop_price) == 102.0
    assert float(request.take_profit.limit_price) == 95.01


def test_alpaca_sub_dollar_bracket_uses_four_decimal_tick(monkeypatch):
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 0.5, 0.480012345, 0.540098765)

    asyncio.run(adapter.submit_order(signal, qty=1000.4))

    request = client.submission_requests[0]
    assert saved[0].metadata["explicit_qty"] == 1000.0
    assert float(request.stop_loss.stop_price) == 0.4801
    assert float(request.take_profit.limit_price) == 0.5400


def test_alpaca_bracket_entry_below_one_share_is_refused_before_persistence(monkeypatch):
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 354.85, 347.75, 369.04)

    submission = adapter.submit_order(signal, qty=0.7)
    with pytest.raises(ValueError, match="below one whole share"):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


def test_alpaca_bracket_level_within_one_tick_of_entry_is_refused(monkeypatch):
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 100.0, 99.996, 110.0)

    submission = adapter.submit_order(signal, qty=5.0)
    with pytest.raises(ValueError, match="within one tick"):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


def test_alpaca_whole_share_on_grid_entry_is_unchanged(monkeypatch):
    adapter, client, _saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 354.85, 347.75, 369.04)

    asyncio.run(adapter.submit_order(signal, qty=7.0))

    request = client.submission_requests[0]
    assert float(request.qty) == 7.0
    assert float(request.stop_loss.stop_price) == 347.75
    assert float(request.take_profit.limit_price) == 369.04


@pytest.mark.parametrize(
    ("action", "stop", "take"),
    [
        ("buy", 98.0, 95.0),  # take profit below a buy's entry
        ("buy", 101.0, 110.0),  # stop above a buy's entry
        ("sell", 102.0, 105.0),  # take profit above a sell's entry
        ("sell", 99.0, 95.0),  # stop below a sell's entry
        ("buy", 98.0, 100.0),  # take profit exactly at the entry
    ],
)
def test_alpaca_bracket_level_on_wrong_side_is_refused_before_persistence(
    monkeypatch, action, stop, take
):
    # A wrong-side leg is an instantly marketable order (or a broker 422 after the
    # signal row was saved, which wedges redelivery); refuse it before either.
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry(action, 100.0, stop, take)

    submission = adapter.submit_order(signal, qty=5.0)
    with pytest.raises(ValueError, match="wrong side of the entry"):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


@pytest.mark.parametrize(
    "metadata",
    [
        {"take_profit": 110.0},  # missing stop
        {"stop_loss": 95.0},  # missing take profit
        {"stop_loss": float("nan"), "take_profit": 110.0},
        {"stop_loss": 95.0, "take_profit": float("inf")},
        {"stop_loss": -1.0, "take_profit": 110.0},
    ],
)
def test_alpaca_missing_or_invalid_sl_tp_is_refused_before_persistence(monkeypatch, metadata):
    # Refusing after save_live_signal would wedge redelivery (B-8).
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 100.0, 95.0, 110.0).model_copy(update={"metadata": metadata})

    submission = adapter.submit_order(signal, qty=5.0)
    with pytest.raises(ValueError):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


def test_alpaca_extended_hours_bracket_is_refused_before_persistence(monkeypatch):
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 100.0, 95.0, 110.0)
    signal = signal.model_copy(update={"metadata": {**signal.metadata, "extended_hours": True}})

    submission = adapter.submit_order(signal, qty=5.0)
    with pytest.raises(ValueError, match="Extended-hours"):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


@pytest.mark.parametrize("symbol", ["BTC/USD", "ETHUSD", "BTC-USD", "ETH-USDT"])
def test_alpaca_crypto_bracket_entry_is_refused_before_persistence(monkeypatch, symbol):
    # Alpaca crypto has no bracket/OTO orders; refuse instead of a post-persist 422.
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 3000.0, 2900.0, 3200.0).model_copy(update={"symbol": symbol})

    submission = adapter.submit_order(signal, qty=11.4)
    with pytest.raises(ValueError, match="crypto"):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


@pytest.mark.parametrize("symbol", ["BTC-EUR", "BTC-GBP", "AAPL261120C00200000", "AAPL!"])
def test_alpaca_unclassifiable_bracket_entry_is_refused_before_persistence(monkeypatch, symbol):
    # Fail closed: only a provable US equity may reach a BRACKET submit. A non-CRYPTO_QUOTES
    # hyphen pair (BTC-EUR) or an option must not persist and then 422 at the broker (B-8).
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 3000.0, 2900.0, 3200.0).model_copy(update={"symbol": symbol})

    submission = adapter.submit_order(signal, qty=11.4)
    with pytest.raises(ValueError, match="US equity"):
        asyncio.run(submission)

    assert client.submission_requests == []
    assert saved == []


def test_alpaca_unbounded_tp_entry_rounds_stop_and_submits_stop_only_oto(monkeypatch):
    adapter, client, saved = _alpaca_bracket_adapter(monkeypatch)
    signal = _alpaca_entry("buy", 100.0, 95.003, 110.0).model_copy(
        update={
            "metadata": {
                "stop_loss": 95.003,
                "take_profit_policy": "unbounded_exit_on_opposite_signal",
            }
        }
    )

    asyncio.run(adapter.submit_order(signal, qty=2.7))

    request = client.submission_requests[0]
    assert str(getattr(request.order_class, "value", request.order_class)).lower() == "oto"
    assert float(request.qty) == 2.0
    assert float(request.stop_loss.stop_price) == 95.01
    assert getattr(request, "take_profit", None) is None
    assert saved[0].metadata["stop_loss"] == 95.01
    assert saved[0].metadata["explicit_qty"] == 2.0
    assert "take_profit" not in saved[0].metadata


def test_alpaca_exit_only_entry_passes_through_normalization_unchanged(monkeypatch):
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    adapter, client, saved = _alpaca_bracket_adapter(
        monkeypatch,
        positions=[FakeAlpacaPositionRow(symbol="AAPL", qty="10", avg_entry_price="100")],
    )

    async def _positions():
        return [{"symbol": "AAPL", "qty": "10"}]

    monkeypatch.setattr(adapter, "get_positions", _positions)
    signal = _alpaca_entry("sell", 100.0, 95.0, 110.0).model_copy(
        update={"metadata": {"risk_sizing_mode": EXIT_ONLY_RISK_SIZING_MODE}}
    )

    asyncio.run(adapter.submit_order(signal, qty=3.9))

    request = client.submission_requests[0]
    assert float(request.qty) == 3.9
    assert getattr(request, "stop_loss", None) is None
    # No bracket levels and no whole-share floor; only the submitted qty is stamped (#578).
    assert saved[0].metadata == {
        "risk_sizing_mode": EXIT_ONLY_RISK_SIZING_MODE,
        "qty": 3.9,
        "explicit_qty": 3.9,
    }


def _record_ledger_alerts(monkeypatch) -> list:
    """Replace ``_alert_ledger_mismatch`` with a recorder; returns the list."""
    import live_runner.daemon as daemon

    alerts: list = []

    async def _record(*args, **kwargs):
        alerts.append((args, kwargs))

    monkeypatch.setattr(daemon, "_alert_ledger_mismatch", _record)
    return alerts


def test_targeted_full_exit_sizes_off_the_resolved_position(monkeypatch):
    """#382 hedging: a resolved FULL_EXIT closes the broker position's own
    quantity - the lot *is* the position - while the ledger residual stays
    the sanity check that alerts on divergence."""
    alerts = _record_ledger_alerts(monkeypatch)
    prepared, qty = _prepare_targeted_exit(
        monkeypatch,
        [
            {"symbol": "EURUSD", "qty": 5.0, "position_id": 10},
            {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
        ],
        ledger_qty=8.0,
        lots=[_lot("entry-1", qty=2.0), _lot("entry-2", qty=3.0)],
        target="entry-1",
        resolved_position_id=10,
    )

    assert qty == pytest.approx(5.0)
    assert prepared.metadata["position_id"] == 10
    assert prepared.metadata["exit_ledger_qty"] == pytest.approx(2.0)
    # Exactly one alert: the lot residual (2.0) disagrees with the resolved
    # position (5.0). The aggregate ledger check stays quiet (8.0 == 8.0).
    assert len(alerts) == 1


def test_targeted_full_exit_matching_residual_does_not_alert(monkeypatch):
    """#382: when the lot residual agrees with the resolved position the
    broker-sized exit raises no ledger alert at all - this pins the
    ``_broker_symbol_qty_total`` fix a surviving mutant removed."""
    alerts = _record_ledger_alerts(monkeypatch)
    _prepared, qty = _prepare_targeted_exit(
        monkeypatch,
        [
            {"symbol": "EURUSD", "qty": 2.0, "position_id": 10},
            {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
        ],
        ledger_qty=5.0,
        lots=[_lot("entry-1", qty=2.0), _lot("entry-2", qty=3.0)],
        target="entry-1",
        resolved_position_id=10,
    )

    assert qty == pytest.approx(2.0)
    assert alerts == []


def test_targeted_partial_exit_keeps_lot_residual_sizing(monkeypatch):
    """#382: a partial (fraction < 1) targeted exit still sizes off the lot
    residual - broker-position sizing applies to full exits only."""
    alerts = _record_ledger_alerts(monkeypatch)
    import live_runner.daemon as daemon
    from live_runner.exit_signals import ExitInstruction

    class _Adapter(FakeLiveAdapter):
        async def get_positions(self):
            return [
                {"symbol": "EURUSD", "qty": 5.0, "position_id": 10},
                {"symbol": "EURUSD", "qty": 3.0, "position_id": 11},
            ]

        async def working_order_ids(self):
            return set()

        async def resolve_exit_position_target(self, symbol, entry_signal_id):
            return 10

    deployment = _deployment()
    _patch_exit_ledger(monkeypatch, deployment, 8.0)
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_open_position_lots",
        lambda _d, _s: [_lot("entry-1", qty=2.0), _lot("entry-2", qty=3.0)],
        raising=False,
    )
    signal = _exit_only_sell(str(deployment.id), exit_target_signal_id="entry-1")
    # A partial instruction: half of the named lot.
    prepared, qty = asyncio.run(
        daemon.prepare_exit_intent_order(
            _Adapter(),
            deployment,
            signal,
            instruction=ExitInstruction(fraction=0.5),
        )
    )

    assert qty == pytest.approx(1.0)
    assert prepared.metadata["exit_ledger_qty"] == pytest.approx(2.0)
    assert alerts == []


def test_netted_shared_position_exits_size_off_lot_residuals(monkeypatch):
    """#382 maintainer decision, composed: on a netted cTrader book the
    resolver cannot pin a lot to the shared position (its opener set is not
    exclusive, so ``resolve_exit_position_target`` returns ``None``), and
    each targeted exit then sizes off its own lot residual. The fan-out
    closes exactly the broker volume - 5 + 3 = 8 - with no ledger-mismatch
    alert and no position pinning."""
    import live_runner.daemon as daemon

    alerts: list[Any] = []

    async def _alert(*args: Any, **kwargs: Any) -> None:
        alerts.append((args, kwargs))

    monkeypatch.setattr(daemon, "_alert_ledger_mismatch", _alert)

    positions = [{"symbol": "EURUSD", "qty": 8.0, "position_id": 10}]
    lots = [_lot("entry-1", qty=5.0), _lot("entry-2", qty=3.0)]

    prepared_a, qty_a = _prepare_targeted_exit(
        monkeypatch,
        positions,
        ledger_qty=8.0,
        lots=lots,
        target="entry-1",
        resolved_position_id=None,
    )
    prepared_b, qty_b = _prepare_targeted_exit(
        monkeypatch,
        positions,
        ledger_qty=8.0,
        lots=lots,
        target="entry-2",
        resolved_position_id=None,
    )

    assert qty_a == pytest.approx(5.0)
    assert qty_b == pytest.approx(3.0)
    assert qty_a + qty_b == pytest.approx(8.0)
    # The single netted row is still addressed - but at the LOT residual,
    # never the whole position: that is what the failed exclusivity proof
    # used to get wrong (qty 8 for lot A).
    assert prepared_a.metadata["position_id"] == 10
    assert prepared_b.metadata["position_id"] == 10
    assert alerts == []


def test_exit_intent_refuses_an_adapter_without_position_support() -> None:
    """G01: ``get_positions`` on the ``BaseLiveAdapter`` default cannot prove
    the book, so the exit is refused up front - the base implementation is
    never called."""
    import live_runner.daemon as daemon
    from live_runner.exit_signals import ExitInstruction

    deployment = _deployment()
    signal = _exit_only_sell(str(deployment.id))

    with pytest.raises(ValueError, match="get_positions"):
        asyncio.run(
            daemon.prepare_exit_intent_order(
                FakeLiveAdapter(),
                deployment,
                signal,
                instruction=ExitInstruction(fraction=1.0),
            )
        )


def test_broker_exposure_estimate_fails_closed_on_a_none_positions_read():
    """G01 review B1: ``get_positions`` returning ``None`` is a contract
    violation, not "flat" - the count must raise so the entry is refused,
    exactly as the missing-member probe did on main."""
    from live_runner.daemon import _broker_exposure_estimate

    class _NonePositionsAdapter(_PositionsAdapter):
        async def get_positions(self):
            return None

    deployment = _deployment()
    adapter = _NonePositionsAdapter()

    with pytest.raises(TypeError):
        asyncio.run(_broker_exposure_estimate(adapter, deployment))


def test_ensure_no_exit_in_flight_fails_closed_without_working_order_ids(
    monkeypatch,
):
    """G01: an adapter on the base ``working_order_ids`` default cannot prove
    an earlier exit finished, so the in-flight check refuses with the
    cannot-list message rather than the generic read-failure one."""
    import live_runner.daemon as daemon
    from live_runner.daemon import ExitInFlightError, _ensure_no_exit_in_flight

    deployment = _deployment()
    pending = [
        {
            "signal_id": "exit-1",
            "broker_order_id": "bo-exit-1",
            "requested_qty": 1.0,
            "filled_qty": 0.0,
            "action": "sell",
            "metadata": {},
        }
    ]
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda _d, _s: [{**row, "deployment_id": str(_d)} for row in pending],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_account_unfilled_exit_orders",
        lambda _a, _s, **_k: [],
        raising=False,
    )

    with pytest.raises(ExitInFlightError, match="cannot list its working orders"):
        asyncio.run(_ensure_no_exit_in_flight(FakeLiveAdapter(), deployment, "AAPL"))


def test_ctrader_pending_entry_expired_at_the_exact_instant_is_refused(
    monkeypatch: pytest.MonkeyPatch,
):
    """#562 mutation pin (mutate #13): the boundary instants.

    The builder refuses an expiry at or before the moment it builds the
    request. Clock resolution is microseconds, so "at the exact instant" is
    reachable (a submission racing its own clock read, a replayed signal
    whose expiry stamp is the runner's now), and dropping ``<=`` to ``<``
    quietly lets that instant through: the broker then refuses the
    GOOD_TILL_DATE with a generic error instead of a named reason. Frozen
    clock so the boundary is deterministic.
    """
    from live_runner import ctrader_adapter as module

    wire_instant = datetime(2026, 12, 6, 9, 30, 0, tzinfo=timezone.utc)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return wire_instant

    monkeypatch.setattr(module, "datetime", _FrozenDatetime)
    adapter = _pending_ctrader_request_builder()
    signal = _pending_live_signal(
        {
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": wire_instant.isoformat(),
        }
    )

    with pytest.raises(ValueError, match="expired at"):
        adapter._build_new_order_request(signal, symbol_id=7, volume=1000)


def test_alpaca_pending_entry_expired_at_the_exact_instant_is_refused(
    monkeypatch: pytest.MonkeyPatch,
):
    """#562 mutation pin (mutate #14): the same boundary instants as cTrader.

    An Alpaca GTC parent rides no broker-side expiry, so an expiry the
    runner's clock reaches at the exact instant the request is built must be
    refused here rather than resting until the next sweep - and a ``<``
    comparison would let that one instant through on both adapters.
    """
    from live_runner import alpaca_adapter as module

    wire_instant = datetime(2026, 12, 6, 9, 30, 0, tzinfo=timezone.utc)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return wire_instant

    monkeypatch.setattr(module, "datetime", _FrozenDatetime)
    adapter = module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    signal = _alpaca_pending_signal(
        {
            "pending_entry_order_type": "limit",
            "pending_entry_level": 99.0,
            "pending_entry_expiry_time": wire_instant.isoformat(),
        }
    )

    with pytest.raises(ValueError, match="expired at"):
        adapter._build_order_request(signal, **_alpaca_request_kwargs())


def test_dead_unfilled_entries_do_not_occupy_an_account_cap_slot(isolated_db):
    """#562 mutation pin (mutate #22): the broker's working-order list decides
    which ledger candidates count.

    The cap's pending count must name only entries the broker still works:
    an entry the ledger still shows as unfilled but the broker no longer
    lists (cancelled, filled, expired) commits nothing and cannot keep a slot
    blocked - otherwise a deployment whose entries all died while the ledger
    kept their rows could never place another entry at all. The earlier
    sibling test proved the count stays under a cap of 2 with two dead rows,
    which two dead rows would satisfy either way; a cap of 1 is what tells
    "excluded" from "counted but tolerated"."""
    from live_runner.daemon import (
        _account_working_pending_entries,
        submit_order_with_risk,
    )

    database = isolated_db
    deployment = _deployment(max_positions=1)
    _seed_account_deployments(database, deployment)
    signal_id = _persist_pending_entry(
        database, str(deployment.id), broker_order_id="broker-order-1"
    )
    adapter = _PositionsAdapter(working=set())

    by_deployment = asyncio.run(
        _account_working_pending_entries(adapter, deployment)
    )
    assert by_deployment[str(deployment.id)] == []

    asyncio.run(submit_order_with_risk(adapter, deployment, _live_signal(deployment)))
    assert adapter.submitted_signal is not None
    # Resting again at the broker, the same row counts.
    adapter.working = {signal_id, "broker-order-1"}
    by_deployment = asyncio.run(
        _account_working_pending_entries(adapter, deployment)
    )
    assert [order.signal_id for order in by_deployment[str(deployment.id)]] == [
        signal_id
    ]


def _seed_order(
    deployment, minute, *, order_id, fills=(), requested=1.0, fill_order_id=None
) -> str:
    """One persisted cTrader signal with ``fills`` booked against its order.

    ``requested`` is the volume every fill states, or one value per fill.
    """
    volumes = requested if isinstance(requested, tuple) else (requested,) * len(fills)
    timestamp = datetime(2026, 7, 15, 10, minute, tzinfo=timezone.utc)
    signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=timestamp,
    )
    save_live_signal(signal)
    if order_id is not None:
        set_live_signal_broker_order_id(str(signal.id), order_id)
    for index, (qty, volume) in enumerate(zip(fills, volumes, strict=True)):
        save_live_execution(
            LiveExecution(
                signal_id=signal.id,
                actual_price=1.1,
                filled_qty=qty,
                commission=0.0,
                timestamp=timestamp,
                broker_order_id=fill_order_id or order_id,
                dedupe_key=f"ctrader:deal:{minute}-{index}",
                requested_qty=volume,
            )
        )
    return str(signal.id)


def test_ctrader_reconnect_asks_the_broker_only_about_orders_that_can_still_miss_a_fill(
    isolated_db, monkeypatch
):
    """Every connect used to fetch every order the account ever sent, one by one: 24 minutes
    for 1,430 orders, during which no account of the daemon got its listener."""
    _module, adapter = _make_ctrader_adapter()
    adapter._client = object()
    adapter._authenticated = True
    deployment = LiveDeploymentConfig(
        **{**_deployment().model_dump(), "account_id": adapter.account_config_id}
    )
    ensure_live_account(adapter.account_config_id, "ctrader")
    create_live_deployment(deployment)

    _seed_order(deployment, 1, order_id="101", fills=(1.0,))
    _seed_order(deployment, 2, order_id="102", fills=(0.1,) * 10)
    _seed_order(deployment, 3, order_id="103", fills=(0.4,))
    _seed_order(deployment, 4, order_id="104")
    _seed_order(deployment, 5, order_id="105", fills=(1.0,), requested=None)
    _seed_order(deployment, 6, order_id="106", fills=(1.0,), requested=0.0)
    # Filled under another order id: says nothing about order 107.
    _seed_order(deployment, 7, order_id="107", fills=(1.0,), fill_order_id="999")

    # One of the two fills does not say how much was ordered.
    _seed_order(deployment, 8, order_id="108", fills=(0.5, 0.5), requested=(1.0, None))

    requested_order_ids: list[int] = []

    async def _details(*, order_id, **_kwargs):
        requested_order_ids.append(order_id)

    async def _no_broker_closes(**_kwargs):
        return 0

    monkeypatch.setattr(adapter, "_fetch_reconciliation_order_details", _details)
    monkeypatch.setattr(adapter, "_reconcile_broker_side_closes", _no_broker_closes)

    asyncio.run(adapter.reconcile_executions(max_signals=2))

    assert requested_order_ids == [108, 107, 106, 105, 104, 103]


def test_fully_filled_signals_are_scoped_to_the_account(isolated_db):
    from live_runner.ledger.store import list_fully_filled_live_signal_ids

    deployment = _deployment()
    ensure_live_account("acc-1", "ctrader")
    create_live_deployment(deployment)
    filled = _seed_order(deployment, 1, order_id="101", fills=(1.0,))
    _seed_order(deployment, 2, order_id="102", fills=(0.999,))

    assert list_fully_filled_live_signal_ids("acc-1") == {filled}
    assert list_fully_filled_live_signal_ids("acc-2") == set()
    assert list_fully_filled_live_signal_ids("") == set()
