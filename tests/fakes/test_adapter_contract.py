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


def _declared_member_names() -> list[str]:
    """Every non-dunder attribute ``BaseLiveAdapter`` declares."""
    names: set[str] = set()
    for klass in BaseLiveAdapter.__mro__:
        if klass is object:
            continue
        names.update(vars(klass))
    return sorted(
        name
        for name in names
        if not (name.startswith("__") and name.endswith("__"))
    )


def _signature_of(attr: Any) -> inspect.Signature | None:
    """The call signature of a class attribute, unwrapping descriptors."""
    if isinstance(attr, property):
        attr = attr.fget
    if isinstance(attr, (staticmethod, classmethod)):
        attr = attr.__func__
    if not callable(attr):
        return None
    try:
        return inspect.signature(attr)
    except (TypeError, ValueError):
        return None


def _compatible(base_sig: inspect.Signature, adapter_sig: inspect.Signature) -> bool:
    """Whether every call valid for ``base_sig`` is valid for ``adapter_sig``.

    The adapter may add optional parameters (``backfill_commissions`` takes an
    extra keyword-only ``now``), but every base parameter must exist with the
    same name and kind, and every adapter-only parameter must be optional.
    """
    base_params = list(base_sig.parameters.values())
    adapter_params = list(adapter_sig.parameters.values())
    adapter_by_name = {p.name: p for p in adapter_params}
    for base_param in base_params:
        adapter_param = adapter_by_name.get(base_param.name)
        if adapter_param is None or adapter_param.kind != base_param.kind:
            return False
        if base_param.default is not inspect.Parameter.empty and (
            adapter_param.default is inspect.Parameter.empty
        ):
            return False
    consumed = {p.name for p in base_params}
    for adapter_param in adapter_params:
        if adapter_param.name in consumed:
            continue
        if adapter_param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if adapter_param.default is inspect.Parameter.empty:
            return False
    return True


@pytest.mark.parametrize("member", _declared_member_names())
@pytest.mark.parametrize("adapter_cls", REAL_ADAPTERS, ids=lambda c: c.__name__)
def test_real_adapter_declares_every_base_member(
    member: str, adapter_cls: type[BaseLiveAdapter]
) -> None:
    assert hasattr(adapter_cls, member), (
        f"{adapter_cls.__name__} neither implements nor inherits {member!r}"
    )


@pytest.mark.parametrize("member", _declared_member_names())
@pytest.mark.parametrize("adapter_cls", REAL_ADAPTERS, ids=lambda c: c.__name__)
def test_real_adapter_member_signature_is_compatible(
    member: str, adapter_cls: type[BaseLiveAdapter]
) -> None:
    base_attr = inspect.getattr_static(BaseLiveAdapter, member)
    adapter_attr = inspect.getattr_static(adapter_cls, member)
    if adapter_attr is base_attr:
        return  # explicitly inherited: identical by construction
    base_sig = _signature_of(base_attr)
    adapter_sig = _signature_of(adapter_attr)
    if base_sig is None or adapter_sig is None:
        # Plain data attributes (broker_name, _connected, ...) carry no call
        # signature; presence is asserted by the sibling test.
        return
    assert _compatible(base_sig, adapter_sig), (
        f"{adapter_cls.__name__}.{member}{adapter_sig} is not call-compatible "
        f"with BaseLiveAdapter.{member}{base_sig}"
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
        lambda a: a.disconnect(),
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
    ],
    ids=[
        "disconnect",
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
        lambda a: a.round_stop_price(_STOP, 90.0),
    ],
    ids=["exit_qty_step", "position_qty_tolerance", "round_stop_price"],
)
def test_base_default_sync_capability_raises_not_implemented(call: Any) -> None:
    with pytest.raises(NotImplementedError):
        call(FakeLiveAdapter())


def test_base_default_queries_return_cannot_say_values() -> None:
    adapter = FakeLiveAdapter()

    assert adapter.supports_market_data_timeframe("1m") is False
    assert adapter.supports_stop_amendment is False
    assert asyncio.run(adapter.account_type()) is None
    assert asyncio.run(adapter.resolve_exit_position_target("AAPL", "sig-1")) is None
    assert asyncio.run(adapter.get_max_leverage("AAPL")) is None


def test_base_get_equity_falls_back_to_the_balance_equity_slot() -> None:
    adapter = FakeLiveAdapter(balance=100.0, equity=250.0)

    assert asyncio.run(adapter.get_equity()) == pytest.approx(250.0)
