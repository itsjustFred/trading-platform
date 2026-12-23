"""Characterization tests for the adapter capability probes (G01 part 1).

``live_runner`` used to discover adapter capabilities with ``getattr`` /
``callable`` probes. These tests pin today's behaviour for every probe whose
"missing" branch is reachable with the real adapters (Alpaca and cTrader), so
declaring the full interface on ``BaseLiveAdapter`` cannot silently change it.

Probes both real adapters always satisfy (``get_positions``,
``working_order_ids``, ``get_market_data``, ``supports_market_data_timeframe``,
``exit_qty_step``, ``position_qty_tolerance``, ``disconnect``, ``get_quote``,
``get_pip_value``, ``get_used_margin``, ``get_order_state``,
``list_protective_stops``, ``supports_stop_amendment``, ``broker_name``,
``get_equity``, ``resolve_exit_position_target``) need no test here: their
missing branch is unreachable today.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from live_runner import daemon
from live_runner.base_adapter import BaseLiveAdapter, read_account_type
from shared.models import LiveSignal


class _ProbeAdapter(BaseLiveAdapter):
    """Smallest concrete adapter: no optional capability overrides."""

    async def disconnect(self) -> None:
        return None

    demo = True

    async def connect(self) -> None:
        return None

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        return "order-1"

    async def listen_executions(self) -> None:
        return None

    async def get_balance(self) -> tuple[float, float]:
        return (0.0, 0.0)


# ── daemon._adapter_is_ready ────────────────────────────────────────────────
#
# The probe reads the private ``_connected`` / ``_authenticated`` flags with a
# ``None`` default: an adapter that never set them (Alpaca has no
# ``_authenticated`` at all) counts as ready unless a flag is literally False.


def test_adapter_is_ready_when_state_attrs_are_absent() -> None:
    assert daemon._adapter_is_ready(_ProbeAdapter()) is True


def test_adapter_is_ready_rejects_literal_false_flags() -> None:
    class _NotConnected(_ProbeAdapter):
        def __init__(self) -> None:
            self._connected = False

    class _NotAuthenticated(_ProbeAdapter):
        def __init__(self) -> None:
            self._authenticated = False

    class _Ready(_ProbeAdapter):
        def __init__(self) -> None:
            self._connected = True
            self._authenticated = True

    assert daemon._adapter_is_ready(_NotConnected()) is False
    assert daemon._adapter_is_ready(_NotAuthenticated()) is False
    assert daemon._adapter_is_ready(_Ready()) is True


# ── base_adapter.read_account_type ──────────────────────────
#
# Only cTrader implements ``account_type``; Alpaca has no such attribute, so
# the probe's missing branch is the normal case and must keep returning None
# ("not proven hedging" - the fail-closed direction).


def test_adapter_account_type_is_none_when_the_adapter_lacks_it() -> None:
    assert asyncio.run(read_account_type(_ProbeAdapter())) is None


def test_adapter_account_type_is_none_when_the_read_raises() -> None:
    class _Raising(_ProbeAdapter):
        async def account_type(self) -> Any:
            raise RuntimeError("trader record unreadable")

    assert asyncio.run(read_account_type(_Raising())) is None


def test_adapter_account_type_is_none_when_the_adapter_declines_to_answer() -> None:
    """``NotImplementedError`` is no proof of a hedging account."""

    class _Declines(_ProbeAdapter):
        async def account_type(self) -> Any:
            raise NotImplementedError

    assert asyncio.run(read_account_type(_Declines())) is None


def test_adapter_account_type_is_none_when_the_attribute_is_not_callable() -> None:
    class _NotCallable(_ProbeAdapter):
        account_type = "hedged"  # type: ignore[assignment]

    assert asyncio.run(read_account_type(_NotCallable())) is None


def test_adapter_account_type_returns_the_proven_value() -> None:
    class _Hedged(_ProbeAdapter):
        async def account_type(self) -> str | None:
            return "hedged"

    assert asyncio.run(read_account_type(_Hedged())) == "hedged"


@pytest.mark.parametrize(
    ("reported", "expected"),
    [("netted", "netted"), ("spread_betting", "spread_betting"), (" hedged ", "hedged"), ("  ", None)],
)
def test_adapter_account_type_reports_exactly_what_the_broker_said(
    reported: str, expected: str | None
) -> None:
    """A netted book must never read as hedged: the #422 sizing relaxations key on
    ``== "hedged"``, so the probe reports the broker's answer and nothing else."""

    class _Reported(_ProbeAdapter):
        async def account_type(self) -> str | None:
            return reported

    assert asyncio.run(read_account_type(_Reported())) == expected


# ── daemon.disconnect_adapter ──────────────────────────────────────────────
#
# ``disconnect`` is abstract on ``BaseLiveAdapter``, so a real adapter cannot
# lack it; a duck-typed double still can, and that must count as a FAILED
# disconnect (ERROR naming the adapter), never a clean stop that leaves the
# broker session open.


def test_disconnect_adapter_without_disconnect_is_a_failed_phase(caplog) -> None:
    class _NoDisconnect:
        pass

    assert asyncio.run(
        daemon.disconnect_adapter(
            _NoDisconnect(),  # type: ignore[arg-type]
            account_id="acct-1",
            reason="test",
        )
    ) is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "a missing disconnect must be loud"
    assert errors[0].data["adapter"] == "_NoDisconnect"
