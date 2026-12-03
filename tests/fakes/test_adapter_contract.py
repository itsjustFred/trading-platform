"""Contract test for the declared ``BaseLiveAdapter`` surface (G01).

Every member the base class declares must be implemented or explicitly
inherited by both real adapters, with a compatible signature: a caller that
type-checks against ``BaseLiveAdapter`` must be able to call the same member
on ``AlpacaLiveAdapter`` or ``CTraderLiveAdapter``. This is what makes the
``getattr`` probes unnecessary - mypy now sees the whole contract.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.base_adapter import BaseLiveAdapter
from live_runner.ctrader_adapter import CTraderLiveAdapter

REAL_ADAPTERS = [AlpacaLiveAdapter, CTraderLiveAdapter]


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
