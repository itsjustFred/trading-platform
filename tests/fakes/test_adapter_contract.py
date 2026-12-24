"""Contract test for the declared ``BaseLiveAdapter`` surface (G01).

Every member the base class declares must be implemented or explicitly
inherited by both real adapters, with a compatible signature: a caller that
type-checks against ``BaseLiveAdapter`` must be able to call the same member
on ``AlpacaLiveAdapter`` or ``CTraderLiveAdapter``. This is what makes the
``getattr`` probes unnecessary - mypy now sees the whole contract.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.base_adapter import BaseLiveAdapter, ProtectiveStop
from live_runner.ctrader_adapter import CTraderLiveAdapter
from tests.helpers.adapter import FakeLiveAdapter

REAL_ADAPTERS = [AlpacaLiveAdapter, CTraderLiveAdapter]

_STOP = ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)


def _declared_public_members() -> frozenset[str]:
    """Every public attribute ``BaseLiveAdapter`` declares.

    Derived from the class itself so a newly declared capability fails the
    coverage test below until it is classified as overridden or deliberately
    inherited for each real adapter.
    """
    names: set[str] = set()
    for klass in BaseLiveAdapter.__mro__:
        if klass is object:
            continue
        names.update(vars(klass))
    return frozenset(
        name
        for name in names
        if not name.startswith("_")
        and not (name.startswith("__") and name.endswith("__"))
    )


#: Members each real adapter MUST override: inheriting the base default would
#: silently substitute "not supported" (or a wrong "cannot say" value) for a
#: capability the broker actually has. ``inspect.getattr_static`` identity is
#: the check, so a renamed, removed or mis-MRO'd implementation - e.g. a
#: capability that drifted into a mixin placed after the base - fails here.
ALPACA_OVERRIDES = frozenset(
    {
        "amend_protective_stop",
        "backfill_commissions",
        "broker_name",
        "cancel_open_orders",
        "cancel_orders",
        "cancel_orphaned_protections",
        "close_all_positions",
        "connect",
        "disconnect",
        "exit_qty_step",
        "flatten_symbols",
        "get_balance",
        "get_market_data",
        "get_max_leverage",
        "get_order_state",
        "get_pip_value",
        "get_positions",
        "get_quote",
        "get_used_margin",
        "instrument_spec",
        "list_protective_stops",
        "list_reconciliation_orders",
        "listen_executions",
        "pending_entry_order_types",
        "position_qty_tolerance",
        "resize_protective_stop",
        "round_pending_entry_level",
        "round_stop_price",
        "submit_order",
        "supports_cancel_orders",
        "supports_flatten",
        "supports_market_data_timeframe",
        "supports_protective_stop_resize",
        "supports_stop_amendment",
        "working_order_ids",
    }
)

#: Members Alpaca deliberately INHERITS: the base default is the correct
#: answer for this broker (``account_type``/``resolve_exit_position_target``
#: return the "not proven"/``None`` fail-closed values; ``get_equity`` falls
#: back to the balance tuple's equity slot, which Alpaca already fills with
#: true equity). The scoped-STOPPED members ``close_positions`` and
#: ``resolve_owned_positions`` keep their ``NotImplementedError`` defaults:
#: only the cTrader adapter can name a deployment's own positions.
#: ``cancel_orders_by_symbol`` keeps its default too: the scoped sweep falls
#: back to the per-symbol ``cancel_orders`` this adapter does implement.
#: ``reports_late_pending_fills`` is off by default; the daemon sets it (#580).
ALPACA_INHERITED = frozenset(
    {
        "account_type",
        "cancel_orders_by_symbol",
        "close_positions",
        "get_equity",
        "is_demo",
        "order_placement_account_id",
        "order_placement_lock",
        "reports_late_pending_fills",
        "resolve_exit_position_target",
        "resolve_owned_positions",
    }
)

CTRADER_OVERRIDES = frozenset(
    {
        "account_type",
        "broker_name",
        "cancel_open_orders",
        "cancel_orders",
        "cancel_orders_by_symbol",
        "cancel_orphaned_protections",
        "close_all_positions",
        "close_positions",
        "connect",
        "disconnect",
        "exit_qty_step",
        "flatten_symbols",
        "get_balance",
        "get_equity",
        "get_market_data",
        "get_max_leverage",
        "get_order_state",
        "get_pip_value",
        "get_positions",
        "get_quote",
        "get_used_margin",
        "instrument_spec",
        "list_reconciliation_orders",
        "listen_executions",
        "pending_entry_order_types",
        "position_qty_tolerance",
        "resolve_exit_position_target",
        "resolve_owned_positions",
        "round_pending_entry_level",
        "submit_order",
        "supports_cancel_orders",
        "supports_flatten",
        "supports_market_data_timeframe",
        "working_order_ids",
    }
)

#: Members cTrader deliberately INHERITS: it cannot amend broker-side stops
#: (``supports_stop_amendment`` stays ``False`` and the amendment/listing
#: methods keep their ``NotImplementedError`` defaults, and so does the #258
#: resize of a stop that covers more than the position holds), stop prices need no
#: rounding hook, ``backfill_commissions`` is a no-op, and the order-lock
#: members keep the base implementation. ``reports_late_pending_fills`` has no
#: effect here: the broker itself enforces the expiry.
CTRADER_INHERITED = frozenset(
    {
        "amend_protective_stop",
        "backfill_commissions",
        "is_demo",
        "list_protective_stops",
        "order_placement_account_id",
        "order_placement_lock",
        "reports_late_pending_fills",
        "resize_protective_stop",
        "round_stop_price",
        "supports_protective_stop_resize",
        "supports_stop_amendment",
    }
)

_OVERRIDE_MATRIX = {
    AlpacaLiveAdapter: (ALPACA_OVERRIDES, ALPACA_INHERITED),
    CTraderLiveAdapter: (CTRADER_OVERRIDES, CTRADER_INHERITED),
}


@pytest.mark.parametrize("adapter_cls", REAL_ADAPTERS, ids=lambda c: c.__name__)
def test_override_matrix_covers_every_declared_member(
    adapter_cls: type[BaseLiveAdapter],
) -> None:
    """Every public ``BaseLiveAdapter`` member is classified for this adapter.

    A member in neither list means the matrix went stale - the new capability
    is unpinned and could silently inherit a base default.
    """
    overrides, inherited = _OVERRIDE_MATRIX[adapter_cls]
    declared = _declared_public_members()

    assert overrides | inherited == declared
    assert not (overrides & inherited)


@pytest.mark.parametrize("adapter_cls", REAL_ADAPTERS, ids=lambda c: c.__name__)
@pytest.mark.parametrize("member", sorted(_declared_public_members()))
def test_real_adapter_member_matches_the_declared_default_matrix(
    member: str, adapter_cls: type[BaseLiveAdapter]
) -> None:
    """``getattr_static`` identity, not ``hasattr``: ``hasattr`` on a subclass
    is vacuous (every base member is inherited), while identity fails when a
    real implementation is renamed away, removed or shadowed by the MRO."""
    overrides, inherited = _OVERRIDE_MATRIX[adapter_cls]
    base_attr = inspect.getattr_static(BaseLiveAdapter, member)
    adapter_attr = inspect.getattr_static(adapter_cls, member)

    if member in overrides:
        assert adapter_attr is not base_attr, (
            f"{adapter_cls.__name__}.{member} must override the base default"
        )
    else:
        assert member in inherited, (
            f"{adapter_cls.__name__}.{member} is in neither matrix list"
        )
        assert adapter_attr is base_attr, (
            f"{adapter_cls.__name__}.{member} must keep the base default"
        )


# ── Base defaults: the fail-closed contract ─────────────────────────────────
#
# ``FakeLiveAdapter`` implements only the four abstract methods, so every
# optional capability below IS the ``BaseLiveAdapter`` default. These pin the
# documented not-supported behaviour every caller relies on: unsupported
# calls raise ``NotImplementedError`` (each caller maps that to its
# fail-closed branch) and queries return their "cannot say" value.


@pytest.mark.parametrize(
    "call",
    [
        lambda a: a.get_positions(),
        lambda a: a.working_order_ids(),
        lambda a: a.get_market_data("AAPL", timeframe="1m"),
        lambda a: a.get_quote("AAPL"),
        lambda a: a.get_pip_value("AAPL"),
        lambda a: a.get_used_margin(),
        lambda a: a.list_protective_stops(),
        lambda a: a.list_reconciliation_orders(),
        lambda a: a.get_order_state("ord-1"),
        lambda a: a.amend_protective_stop(_STOP, 90.0),
        lambda a: a.resize_protective_stop(_STOP),
        lambda a: a.flatten_symbols(["AAPL"]),
    ],
    ids=[
        "get_positions",
        "working_order_ids",
        "get_market_data",
        "get_quote",
        "get_pip_value",
        "get_used_margin",
        "list_protective_stops",
        "list_reconciliation_orders",
        "get_order_state",
        "amend_protective_stop",
        "resize_protective_stop",
        "flatten_symbols",
    ],
)
def test_base_default_async_capability_raises_not_implemented(call: Any) -> None:
    with pytest.raises(NotImplementedError):
        asyncio.run(call(FakeLiveAdapter()))


@pytest.mark.parametrize(
    "call",
    [
        lambda a: a.exit_qty_step("AAPL"),
        lambda a: a.position_qty_tolerance("AAPL"),
        lambda a: a.instrument_spec("AAPL"),
        lambda a: a.round_stop_price(_STOP, 90.0),
    ],
    ids=[
        "exit_qty_step",
        "position_qty_tolerance",
        "instrument_spec",
        "round_stop_price",
    ],
)
def test_base_default_sync_capability_raises_not_implemented(call: Any) -> None:
    with pytest.raises(NotImplementedError):
        call(FakeLiveAdapter())


def test_base_default_queries_return_cannot_say_values() -> None:
    adapter = FakeLiveAdapter()

    assert adapter.supports_market_data_timeframe("1m") is False
    assert adapter.supports_stop_amendment is False
    assert adapter.supports_protective_stop_resize is False
    assert asyncio.run(adapter.account_type()) is None
    assert asyncio.run(adapter.resolve_exit_position_target("AAPL", "sig-1")) is None
    assert asyncio.run(adapter.get_max_leverage("AAPL")) is None


def test_base_get_equity_falls_back_to_the_balance_equity_slot() -> None:
    adapter = FakeLiveAdapter(balance=100.0, equity=250.0)

    assert asyncio.run(adapter.get_equity()) == pytest.approx(250.0)


def test_disconnect_is_required_lifecycle_surface() -> None:
    """``disconnect`` is abstract like ``connect``: a subclass that skips it
    cannot be instantiated, so no adapter can reach the daemon's disconnect
    phase without a real implementation."""
    assert getattr(BaseLiveAdapter.disconnect, "__isabstractmethod__", False)

    class _MissingDisconnect(BaseLiveAdapter):
        demo = True

        async def connect(self) -> None:
            return None

        async def submit_order(self, signal: Any, *, qty: float | None = None) -> str:
            return ""

        async def listen_executions(self) -> None:
            return None

        async def get_balance(self) -> tuple[float, float]:
            return (0.0, 0.0)

    with pytest.raises(TypeError):
        _MissingDisconnect()


def test_base_disconnect_body_still_raises_not_implemented() -> None:
    """``@abstractmethod`` stops instantiation, but a subclass that calls
    ``super().disconnect()`` still lands on the base body - which must raise
    ``NotImplementedError`` so the daemon counts it as a failed disconnect,
    never a silent no-op."""
    with pytest.raises(NotImplementedError):
        asyncio.run(BaseLiveAdapter.disconnect(FakeLiveAdapter()))


def test_disconnect_stays_a_coroutine_on_the_contract() -> None:
    """``disconnect_adapter`` awaits the result only when it is awaitable; a
    sync ``def disconnect`` would be treated as already complete and skip the
    broker teardown it was supposed to run. Pin the coroutine shape on the
    base and every adapter."""
    for adapter in [BaseLiveAdapter, FakeLiveAdapter, *REAL_ADAPTERS]:
        assert inspect.iscoroutinefunction(adapter.disconnect), (
            f"{adapter.__name__}.disconnect must stay ``async def``"
        )


# ── Pending entries: a declared type needs a real rounding hook (#643) ──────


def _live_runner_adapter_classes() -> list[type[BaseLiveAdapter]]:
    """Every ``BaseLiveAdapter`` subclass defined in a ``live_runner`` module.

    Imports each ``live_runner/*_adapter.py`` first, so a new broker adapter
    is covered without being added to a list here.
    """
    import importlib
    import pkgutil

    import live_runner

    for module in pkgutil.iter_modules(live_runner.__path__):
        if module.name.endswith("_adapter"):
            importlib.import_module(f"live_runner.{module.name}")
    found: list[type[BaseLiveAdapter]] = []
    pending = list(BaseLiveAdapter.__subclasses__())
    while pending:
        klass = pending.pop()
        pending.extend(klass.__subclasses__())
        if klass.__module__.startswith("live_runner."):
            found.append(klass)
    return sorted(set(found), key=lambda klass: klass.__qualname__)


def _declared_pending_types(adapter_cls: type[BaseLiveAdapter]) -> frozenset[str]:
    prop = inspect.getattr_static(adapter_cls, "pending_entry_order_types")
    return frozenset(prop.fget(object.__new__(adapter_cls)))


def _keeps_identity_rounding(adapter_cls: type[BaseLiveAdapter]) -> bool:
    return inspect.getattr_static(
        adapter_cls, "round_pending_entry_level"
    ) is inspect.getattr_static(BaseLiveAdapter, "round_pending_entry_level")


def test_live_runner_adapter_discovery_finds_the_real_adapters() -> None:
    assert set(REAL_ADAPTERS) <= set(_live_runner_adapter_classes())


@pytest.mark.parametrize(
    "adapter_cls", _live_runner_adapter_classes(), ids=lambda c: c.__name__
)
def test_every_live_adapter_names_a_registered_broker(
    adapter_cls: type[BaseLiveAdapter],
) -> None:
    """``broker_name`` is the broker identity the money path keys on (the #382
    multi-lot refusal, venue calendars, broker facts); the ``""`` default
    matches no broker, so an adapter that forgot it would skip those gates."""
    from shared.broker_facts import find_broker_facts

    assert find_broker_facts(adapter_cls.broker_name) is not None, adapter_cls.broker_name


@pytest.mark.parametrize(
    "adapter_cls", _live_runner_adapter_classes(), ids=lambda c: c.__name__
)
def test_declared_pending_entry_types_override_the_rounding_hook(
    adapter_cls: type[BaseLiveAdapter],
) -> None:
    """An adapter that declares a pending entry type but keeps the identity
    ``round_pending_entry_level`` would send unrounded trigger levels."""
    if _declared_pending_types(adapter_cls):
        assert not _keeps_identity_rounding(adapter_cls), (
            f"{adapter_cls.__name__} declares pending entry types "
            f"{sorted(_declared_pending_types(adapter_cls))} but keeps the "
            "identity round_pending_entry_level"
        )


def test_pending_rounding_rule_flags_an_identity_hook() -> None:
    """The rule above has teeth: a type declared over the identity hook trips it."""

    class _UnroundedPending(FakeLiveAdapter):
        @property
        def pending_entry_order_types(self) -> frozenset[str]:
            return frozenset({"stop"})

    assert _declared_pending_types(_UnroundedPending) == {"stop"}
    assert _keeps_identity_rounding(_UnroundedPending)
    assert not _keeps_identity_rounding(AlpacaLiveAdapter)


def _declares_stop_resize(adapter_cls: type[BaseLiveAdapter]) -> bool:
    prop = inspect.getattr_static(adapter_cls, "supports_protective_stop_resize")
    return prop.fget(object.__new__(adapter_cls)) is True


def _implements_stop_resize(adapter_cls: type[BaseLiveAdapter]) -> bool:
    return inspect.getattr_static(
        adapter_cls, "resize_protective_stop"
    ) is not inspect.getattr_static(BaseLiveAdapter, "resize_protective_stop")


@pytest.mark.parametrize(
    "adapter_cls", _live_runner_adapter_classes(), ids=lambda c: c.__name__
)
def test_the_stop_resize_flag_matches_the_implementation(
    adapter_cls: type[BaseLiveAdapter],
) -> None:
    """The trailing pass reads only the flag (#762): an implementation without
    it is silently never called, a flag without one raises on every pass."""
    assert _declares_stop_resize(adapter_cls) == _implements_stop_resize(adapter_cls)


def test_stop_resize_rule_flags_a_forgotten_capability_flag() -> None:
    """The rule above has teeth: an override without the flag trips it."""

    class _ForgottenFlag(FakeLiveAdapter):
        supports_protective_stop_resize = (
            BaseLiveAdapter.supports_protective_stop_resize
        )

        async def resize_protective_stop(self, stop: ProtectiveStop) -> bool:
            return True

    assert _implements_stop_resize(_ForgottenFlag)
    assert not _declares_stop_resize(_ForgottenFlag)


def test_the_base_adapter_refuses_a_resize_it_does_not_implement() -> None:
    """A flag without an implementation must fail loudly, not report False."""
    stop = ProtectiveStop(
        order_id="s-1", symbol="NVDA", side="sell", stop_price=1.0, qty=1.0
    )
    with pytest.raises(NotImplementedError):
        asyncio.run(BaseLiveAdapter.resize_protective_stop(FakeLiveAdapter(), stop))
