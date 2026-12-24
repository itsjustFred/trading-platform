"""A minimal concrete :class:`BaseLiveAdapter` for tests.

``BaseLiveAdapter`` declares the full broker capability surface; most of it
has ``NotImplementedError`` defaults so an unsupported capability fails
closed. This fake implements only the four abstract methods and records
submissions, so a test can hand it to daemon / runner / reconciliation code
without simulating a broker. Tests that need a capability override it on a
subclass (or assign a stub), exactly like a real adapter would.
"""

from __future__ import annotations

import pandas as pd

from live_runner.base_adapter import BaseLiveAdapter, ControlOutcome
from shared.models import LiveSignal


class FakeLiveAdapter(BaseLiveAdapter):
    """Concrete adapter with no broker behind it.

    Every optional capability inherits the base default: unsupported methods
    raise ``NotImplementedError``, ``account_type`` returns ``None`` and
    ``supports_market_data_timeframe`` returns ``False``. ``disconnect``
    is a required lifecycle member (abstract on the base), so the fake
    implements it as a no-op; a test that needs a failing disconnect
    overrides it, exactly like a real adapter would.
    ``get_balance`` returns ``(balance, equity)`` from the constructor.
    """

    # Class-level default so a subclass that skips ``super().__init__`` still
    # reads as "no pending-entry capability" rather than AttributeError.
    _pending_entry_order_types: frozenset[str] = frozenset()

    def __init__(
        self,
        balance: float = 0.0,
        equity: float | None = None,
        pending_entry_order_types: frozenset[str] = frozenset(),
    ) -> None:
        self._balance = float(balance)
        self._equity = float(equity) if equity is not None else float(balance)
        self.submitted: list[tuple[LiveSignal, float | None]] = []
        if pending_entry_order_types:
            self._pending_entry_order_types = frozenset(pending_entry_order_types)

    @property
    def pending_entry_order_types(self) -> frozenset[str]:
        return self._pending_entry_order_types

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        self.submitted.append((signal, qty))
        return f"fake-order-{len(self.submitted)}"

    async def listen_executions(self) -> None:
        return None

    async def get_balance(self) -> tuple[float, float]:
        return (self._balance, self._equity)


class PendingCancelRecordingAdapter(FakeLiveAdapter):
    """FakeLiveAdapter that answers the working-order/cancel probes.

    ``working`` seeds the broker-side working id set (signal ids and broker
    order ids); ``cancel_orders`` records each call, removes the refs from
    the working set and returns a clean ``ControlOutcome``. ``frame`` opts
    into bar serving for runner tests. Tests for the pending-entry sweeps
    (kill switch, loss breaker, runner supersede) share this double.
    """

    demo = True

    def __init__(
        self,
        working: set[str] | frozenset[str] | None = None,
        *,
        pending_entry_order_types: frozenset[str] = frozenset(),
        frame: pd.DataFrame | None = None,
    ) -> None:
        super().__init__(pending_entry_order_types=pending_entry_order_types)
        self.working = set(working or ())
        self.cancelled: list[set[str]] = []
        self.frame = frame

    async def working_order_ids(self) -> set[str]:
        return set(self.working)

    async def cancel_orders(self, order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        self.cancelled.append(refs)
        self.working -= refs
        return ControlOutcome(completed=len(refs))

    async def get_positions(self) -> list[dict[str, object]]:
        return []

    def supports_market_data_timeframe(self, timeframe: str) -> bool:
        return self.frame is not None

    async def get_market_data(
        self, symbol: str, *, timeframe: str, limit: int = 200
    ) -> pd.DataFrame:
        if self.frame is None:
            raise NotImplementedError(
                f"{type(self).__name__} cannot serve market data"
            )
        return self.frame.tail(limit).reset_index(drop=True)
