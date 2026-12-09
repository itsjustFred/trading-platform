"""Shared live-ledger fixtures for the live_runner tests (#527).

``persist_pending_entry`` writes the rows a resting stop/limit pending
entry leaves behind — the signal row, its broker-order-id ack and,
optionally, a partial fill — so the cap/supersede/expiry tests in
``test_internal_strategy_runner.py`` and ``test_loss_breaker.py`` share one
double instead of copy-pasting the scaffolding.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from shared.models import LiveExecution


def persist_pending_entry(
    database,
    deployment_id: str,
    *,
    account_id: str,
    action: str,
    timestamp: datetime,
    symbol: str = "AAPL",
    price: float = 99.0,
    order_type: str = "stop",
    level: float = 99.0,
    broker_order_id: str = "old-bo",
    requested_qty: float | None = None,
    filled_qty: float = 0.0,
    expiry_time: str | None = None,
    acknowledge: bool = True,
) -> str:
    """Persist a pending entry signal, ack its broker order id, and record
    ``filled_qty`` of a fill against it when non-zero. Returns the signal id.

    ``acknowledge=False`` writes the row WITHOUT the broker-side ack, the
    shape a placement whose response was lost leaves behind: the broker id
    never reached the ledger, so only the broker's working list can say
    whether the order still rests.
    """
    from tests.builders import make_live_signal
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, [deployment_id], account_id=account_id)
    metadata: dict[str, Any] = {
        "idempotency_key": uuid4().hex,
        "broker_order_id": broker_order_id,
        "pending_entry_order_type": order_type,
        "pending_entry_level": level,
    }
    if requested_qty is not None:
        metadata["qty"] = requested_qty
        metadata["explicit_qty"] = requested_qty
    if expiry_time is not None:
        metadata["pending_entry_expiry_time"] = expiry_time
    signal = make_live_signal(
        id=uuid4(),
        deployment_id=deployment_id,
        symbol=symbol,
        action=action,  # type: ignore[arg-type]
        theoretical_price=price,
        timestamp=timestamp,
        metadata=metadata,
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    if acknowledge:
        assert database.set_live_signal_broker_order_id(signal_id, broker_order_id)
    if filled_qty:
        database.save_live_execution(
            LiveExecution(
                signal_id=UUID(signal_id),
                actual_price=price,
                filled_qty=filled_qty,
                commission=0.0,
                timestamp=timestamp + timedelta(minutes=1),
                broker_order_id=broker_order_id,
            )
        )
    return signal_id
