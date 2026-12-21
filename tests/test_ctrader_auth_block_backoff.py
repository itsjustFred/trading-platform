"""A refused cTrader authorization is retried with a backoff, not forever blocked.

On 2026-12-19 the broker answered "Trading account is not authorized" once,
right after a connection outage. The daemon took that as final: the account had
no adapter for 24 hours, until an unrelated restart connected it at the first
attempt.
"""

from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest

import live_runner.daemon as daemon
from live_runner import runtime as runtime_module
from live_runner.ctrader_adapter import CTraderAuthTerminalError
from live_runner.runtime import current_runtime
from shared.models import LiveAccountConfig

ACCOUNT = "acc-ctrader"


@pytest.fixture
def clock(monkeypatch):
    now = types.SimpleNamespace(value=1_000.0)
    monkeypatch.setattr(
        runtime_module, "time", types.SimpleNamespace(monotonic=lambda: now.value)
    )
    return now


class _Adapter:
    is_demo = True
    demo = True

    def __init__(self, broker) -> None:
        self._broker = broker
        self._connected = False
        self._authenticated = False

    async def connect(self) -> None:
        self._broker.attempts += 1
        if self._broker.refuse:
            raise CTraderAuthTerminalError(
                "Trading account is not authorized", error_code="INVALID_REQUEST"
            )
        self._connected = True
        self._authenticated = True

    async def disconnect(self) -> None:
        self._connected = False


def _ensure(adapters: dict) -> None:
    account = LiveAccountConfig(id=ACCOUNT, broker="ctrader", name="Demo")
    asyncio.run(
        daemon._ensure_adapter_for_active_account(
            ACCOUNT, {ACCOUNT: account}, adapters, accounts_env_values={}
        )
    )


@pytest.fixture
def broker(monkeypatch):
    state = types.SimpleNamespace(refuse=True, attempts=0)
    monkeypatch.setattr(
        daemon, "_create_adapter_for_account", lambda *_a, **_k: _Adapter(state)
    )
    return state


def test_a_refused_account_reconnects_once_the_broker_accepts_it_again(clock, broker):
    adapters: dict = {}
    _ensure(adapters)
    broker.refuse = False

    clock.value += runtime_module.CTRADER_AUTH_RETRY_BASE_SECONDS - 1
    daemon._release_due_ctrader_blocks()
    _ensure(adapters)
    assert broker.attempts == 1, "the backoff must hold the account back"
    assert adapters == {}

    clock.value += 1
    daemon._release_due_ctrader_blocks()
    _ensure(adapters)
    assert broker.attempts == 2
    assert daemon._adapter_is_ready(adapters[ACCOUNT])
    assert current_runtime().ctrader_auth_blocked_accounts == set()


def test_repeated_refusals_double_the_wait_up_to_the_cap(clock, broker):
    waits = []
    for _ in range(7):
        _ensure({})
        runtime = current_runtime()
        assert ACCOUNT in runtime.ctrader_auth_blocked_accounts
        waits.append(runtime.ctrader_auth_retry_at[ACCOUNT] - clock.value)
        clock.value = runtime.ctrader_auth_retry_at[ACCOUNT]
        daemon._release_due_ctrader_blocks()

    assert waits == [60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 900.0]
    assert broker.attempts == 7


def test_a_successful_connect_resets_the_backoff(clock, broker):
    for _ in range(3):
        _ensure({})
        clock.value = current_runtime().ctrader_auth_retry_at[ACCOUNT]
        daemon._release_due_ctrader_blocks()
    broker.refuse = False
    _ensure({})

    broker.refuse = True
    _ensure({})

    assert (
        current_runtime().ctrader_auth_retry_at[ACCOUNT] - clock.value
        == runtime_module.CTRADER_AUTH_RETRY_BASE_SECONDS
    )


def test_a_second_report_of_the_same_refusal_neither_extends_nor_escalates(clock):
    runtime = current_runtime()
    runtime.block_ctrader_account(ACCOUNT, "first")
    retry_at = runtime.ctrader_auth_retry_at[ACCOUNT]
    clock.value += 30

    runtime.block_ctrader_account(ACCOUNT, "second")

    assert runtime.ctrader_auth_retry_at[ACCOUNT] == retry_at
    assert runtime.ctrader_auth_failure_counts[ACCOUNT] == 1
    assert runtime.ctrader_auth_blocked_reasons[ACCOUNT] == "second"


def test_the_sync_loop_releases_a_due_block_before_it_connects(
    isolated_db_sandbox, clock, broker, monkeypatch
):
    """The wiring: one tick of the real loop both releases and reconnects."""
    broker.refuse = False
    current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    clock.value += runtime_module.CTRADER_AUTH_RETRY_BASE_SECONDS
    account = LiveAccountConfig(id=ACCOUNT, broker="ctrader", name="Demo")

    async def _load(*_args, **_kwargs):
        return [account], []

    async def _stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(daemon, "_load_db_accounts_and_deployments", _load)
    monkeypatch.setattr(
        daemon, "_deployment_dispatchable_account_ids", lambda _deployments: {ACCOUNT}
    )
    monkeypatch.setattr(daemon, "validate_live_account_routes", lambda _accounts: None)
    monkeypatch.setattr(daemon, "_start_missing_tasks", lambda *_a: None)
    monkeypatch.setattr(daemon.asyncio, "sleep", _stop)
    adapters: dict = {}

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            daemon.sync_deployments_loop(
                adapters, {}, accounts_env=Path("/nonexistent/accounts.env"), interval_seconds=0
            )
        )

    assert broker.attempts == 1
    assert ACCOUNT in adapters
