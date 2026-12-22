"""A refused cTrader authorization is retried with a backoff, not forever blocked.

On 2026-12-19 the broker answered "Trading account is not authorized" once,
right after a connection outage. The daemon took that as final: the account had
no adapter for 24 hours, until an unrelated restart connected it at the first
attempt.
"""

from __future__ import annotations

import asyncio
import logging
import os
import types
from pathlib import Path

import pytest

import live_runner.daemon as daemon
from live_runner import runtime as runtime_module
from live_runner.ctrader_adapter import (
    CTraderApiError,
    CTraderAuthTerminalError,
    CTraderLiveAdapter,
)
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
    asyncio.run(daemon._release_due_ctrader_blocks({}))
    _ensure(adapters)
    assert broker.attempts == 1, "the backoff must hold the account back"
    assert adapters == {}

    clock.value += 1
    asyncio.run(daemon._release_due_ctrader_blocks({}))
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
        asyncio.run(daemon._release_due_ctrader_blocks({}))

    assert waits == [60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 900.0]
    assert broker.attempts == 7


def test_a_successful_connect_resets_the_backoff(clock, broker):
    for _ in range(3):
        _ensure({})
        clock.value = current_runtime().ctrader_auth_retry_at[ACCOUNT]
        asyncio.run(daemon._release_due_ctrader_blocks({}))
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


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def _refused_again(clock) -> None:
    """Let the running backoff end and connect once more."""
    clock.value = current_runtime().ctrader_auth_retry_at[ACCOUNT]
    asyncio.run(daemon._release_due_ctrader_blocks({}))
    _ensure({})


def test_one_refusal_that_clears_on_the_retry_does_not_page(clock, broker, caplog):
    caplog.set_level(logging.INFO, logger=daemon.logger.name)
    _ensure({})
    broker.refuse = False
    _refused_again(clock)

    assert broker.attempts == 2
    assert _errors(caplog) == []
    assert daemon._ACCOUNT_AUTH_OUTAGE_OVER_LOG not in caplog.messages


def test_an_account_refused_again_after_the_backoff_pages_once_per_outage(
    clock, broker, caplog
):
    caplog.set_level(logging.INFO, logger=daemon.logger.name)
    _ensure({})
    assert _errors(caplog) == []

    _refused_again(clock)
    assert _errors(caplog) == [daemon._ACCOUNT_AUTH_OUTAGE_LOG]
    [page] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    # The marker routes the record to the ops webhook (``shared/alerts.py``).
    assert page.data["alert"] == "account_auth_outage"
    assert page.data["account_id"] == ACCOUNT

    for _ in range(3):
        _refused_again(clock)
    assert _errors(caplog) == [daemon._ACCOUNT_AUTH_OUTAGE_LOG]

    broker.refuse = False
    _refused_again(clock)
    assert caplog.messages.count(daemon._ACCOUNT_AUTH_OUTAGE_OVER_LOG) == 1

    broker.refuse = True
    _ensure({})
    _refused_again(clock)
    assert _errors(caplog) == [daemon._ACCOUNT_AUTH_OUTAGE_LOG] * 2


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


# ── The real loop and the real token refresh, with a faked broker ────────────

HEALTHY = "acc-healthy"


class _RefreshReq:
    refreshToken = ""


class _RefreshRes:
    def __init__(self, number: int) -> None:
        self.accessToken = f"access-{number}"
        self.refreshToken = f"refresh-{number}"
        self.expiresIn = 1


class _AccountAuthReq:
    pass


class _AccountAuthRes:
    pass


class _Listening(_Adapter):
    """An adapter whose execution listener runs until it is cancelled."""

    def __init__(self, broker) -> None:
        super().__init__(broker)
        self.listening = False
        self.disconnects = 0

    async def disconnect(self) -> None:
        self.disconnects += 1
        await super().disconnect()

    async def listen_executions(self) -> None:
        self.listening = True
        try:
            await asyncio.Event().wait()
        finally:
            self.listening = False


def _run_loop(monkeypatch, clock, env_path, *, account_ids, ticks, tick_seconds, on_tick=None):
    """Run ``ticks`` real sync ticks ``tick_seconds`` apart; return the live adapters."""
    accounts = [LiveAccountConfig(id=i, broker="ctrader", name=i) for i in account_ids]
    # ``account_ids`` is read again on every tick, so a test can change it.
    real_sleep = asyncio.sleep
    done = 0

    async def _load(*_args, **_kwargs):
        return accounts, []

    async def _tick(seconds):
        nonlocal done
        for _ in range(5):
            await real_sleep(0)
        if seconds != tick_seconds:
            return
        done += 1
        if on_tick is not None:
            await on_tick(done, adapters)
        if done >= ticks:
            raise asyncio.CancelledError
        clock.value += tick_seconds

    monkeypatch.setattr(daemon, "_load_db_accounts_and_deployments", _load)
    monkeypatch.setattr(
        daemon, "_deployment_dispatchable_account_ids", lambda _deployments: set(account_ids)
    )
    monkeypatch.setattr(daemon, "validate_live_account_routes", lambda _accounts: None)
    monkeypatch.setattr(daemon.asyncio, "sleep", _tick)
    adapters: dict = {}

    async def _main():
        tasks: dict = {}
        with pytest.raises(asyncio.CancelledError):
            await daemon.sync_deployments_loop(
                adapters, tasks, accounts_env=env_path, interval_seconds=tick_seconds
            )
        listening = {i: getattr(a, "listening", None) for i, a in adapters.items()}
        for task in tasks.values():
            task.cancel()
        return listening

    return asyncio.run(_main())


@pytest.fixture
def shared_token(tmp_path, clock, monkeypatch):
    """A broker that grants every refresh but refuses ``ACCOUNT``."""
    env_path = tmp_path / "accounts.env"
    env_path.write_text(
        "CTRADER_APP_ID=app\nCTRADER_APP_SECRET=secret\n"
        "CTRADER_ACCESS_TOKEN=access-0\nCTRADER_REFRESH_TOKEN=refresh-0\nCTRADER_DEMO=true\n",
        encoding="utf-8",
    )
    # Older than any refresh, whatever the file system's timestamp granularity.
    os.utime(env_path, (1_000_000_000, 1_000_000_000))
    state = types.SimpleNamespace(
        env_path=env_path,
        create=None,
        attempts=[],
        refreshes=0,
        refusal=("INVALID_REQUEST", "Trading account is not authorized"),
        healthy=_Listening(types.SimpleNamespace(refuse=False, attempts=0)),
    )

    def _create(account, *, accounts_env_values, **_kwargs):
        if account.id == HEALTHY:
            return state.healthy
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token=accounts_env_values["CTRADER_ACCESS_TOKEN"],
            refresh_token=accounts_env_values["CTRADER_REFRESH_TOKEN"],
            account_id="11111111",
            accounts_env_path=env_path,
            demo=True,
        )
        adapter._ProtoOARefreshTokenReq = _RefreshReq
        adapter._ProtoOARefreshTokenRes = _RefreshRes
        adapter._ProtoOAAccountAuthReq = _AccountAuthReq
        adapter._ProtoOAAccountAuthRes = _AccountAuthRes

        async def _send(request, **_kwargs):
            if isinstance(request, _RefreshReq):
                state.refreshes += 1
                return _RefreshRes(state.refreshes)
            code, text = state.refusal
            if code == "CH_ACCESS_TOKEN_INVALID" and request.accessToken != "access-0":
                return _AccountAuthRes()
            raise CTraderApiError(error_code=code, description=text)

        async def _connect():
            state.attempts.append(clock.value)
            await adapter._send_account_auth_with_recovery()
            adapter._connected = adapter._authenticated = True

        async def _listen():
            await asyncio.Event().wait()

        monkeypatch.setattr(adapter, "_send_request", _send)
        monkeypatch.setattr(adapter, "connect", _connect)
        monkeypatch.setattr(adapter, "listen_executions", _listen)
        return adapter

    monkeypatch.setattr(daemon, "_create_adapter_for_account", _create)
    state.create = _create
    return state


def test_retrying_a_refused_account_leaves_the_shared_token_and_its_siblings_alone(
    isolated_db_sandbox, clock, shared_token, monkeypatch
):
    current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    start = clock.value

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT, HEALTHY],
        ticks=45,
        tick_seconds=10,
    )

    assert [at - start for at in shared_token.attempts] == [60.0, 180.0, 420.0]
    assert shared_token.refreshes == 0
    assert shared_token.healthy.disconnects == 0


def test_a_first_refusal_refreshes_once_and_then_backs_off(
    isolated_db_sandbox, clock, shared_token, monkeypatch
):
    """The refresh changes the credentials the loop watches. That releases the
    block for one try with the new pair, but must not restart the backoff."""
    start = clock.value

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT, HEALTHY],
        ticks=20,
        tick_seconds=10,
    )

    assert [at - start for at in shared_token.attempts] == [0.0, 10.0, 130.0]
    assert shared_token.refreshes == 1


def test_the_quick_retry_after_a_token_refresh_is_too_early_to_page(
    isolated_db_sandbox, clock, shared_token, monkeypatch, caplog
):
    """The refresh gives a second refusal after 10 s. The broker may still be
    recovering then; the retry after the backoff is the one that counts."""
    paged_at = []

    async def _on_tick(_done, _adapters):
        if not paged_at and _errors(caplog):
            paged_at.append(clock.value - start)

    start = clock.value
    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT],
        ticks=20,
        tick_seconds=10,
        on_tick=_on_tick,
    )

    assert [at - start for at in shared_token.attempts] == [0.0, 10.0, 130.0]
    assert paged_at == [130.0]
    assert _errors(caplog) == [daemon._ACCOUNT_AUTH_OUTAGE_LOG]


def test_an_outage_is_forgotten_once_no_deployment_needs_the_account(
    isolated_db_sandbox, clock, shared_token, monkeypatch, caplog
):
    """Otherwise a deployment started again days later would never page."""
    wanted = {ACCOUNT}

    async def _on_tick(done, _adapters):
        if done == 20:
            assert _errors(caplog) == [daemon._ACCOUNT_AUTH_OUTAGE_LOG]
            wanted.clear()

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=wanted,
        ticks=22,  # the running backoff would last until second 370
        tick_seconds=10,
        on_tick=_on_tick,
    )

    runtime = current_runtime()
    assert ACCOUNT not in runtime.ctrader_auth_blocked_accounts
    assert ACCOUNT not in runtime.ctrader_auth_failure_counts
    assert ACCOUNT not in runtime.ctrader_auth_outage_since
    assert ACCOUNT not in runtime.ctrader_auth_outage_paged


def test_a_retry_still_refreshes_an_invalid_token(
    isolated_db_sandbox, clock, shared_token, monkeypatch
):
    current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    shared_token.refusal = ("CH_ACCESS_TOKEN_INVALID", "Invalid access token")

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT],
        ticks=8,
        tick_seconds=10,
    )

    assert shared_token.refreshes == 1
    assert current_runtime().ctrader_auth_blocked_accounts == set()
    assert current_runtime().ctrader_auth_failure_counts == {}


def test_a_released_account_listens_on_its_new_adapter(
    isolated_db_sandbox, clock, monkeypatch, tmp_path
):
    """The block lands during a tick and is due again before the next one."""
    created: list[_Listening] = []
    state = types.SimpleNamespace(refuse=False, attempts=0)

    def _create(*_args, **_kwargs):
        created.append(_Listening(state))
        return created[-1]

    async def _on_tick(number, adapters):
        if number == 1:
            await daemon._handle_terminal_balance_error(
                adapters,
                ACCOUNT,
                adapters[ACCOUNT],
                CTraderAuthTerminalError(
                    "Trading account is not authorized", error_code="INVALID_REQUEST"
                ),
            )

    monkeypatch.setattr(daemon, "_create_adapter_for_account", _create)

    listening = _run_loop(
        monkeypatch,
        clock,
        tmp_path / "missing.env",
        account_ids=[ACCOUNT],
        ticks=2,
        tick_seconds=70,
        on_tick=_on_tick,
    )

    assert len(created) == 2
    assert not created[0].listening, "the discarded adapter must not keep a listener"
    assert listening == {ACCOUNT: True}


@pytest.mark.parametrize(
    "text", ["Trading account is not authorized", "Account not authorized"]
)
def test_one_connect_refreshes_the_shared_token_once(
    isolated_db_sandbox, shared_token, text
):
    """``connect`` retries a refused re-auth; the retry must not rotate again."""
    shared_token.refusal = ("INVALID_REQUEST", text)
    adapter = shared_token.create(
        LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT),
        accounts_env_values={
            "CTRADER_ACCESS_TOKEN": "access-0",
            "CTRADER_REFRESH_TOKEN": "refresh-0",
        },
    )

    async def _attempts():
        with pytest.raises(CTraderApiError):
            await adapter._send_account_auth_with_recovery()
        with pytest.raises(CTraderAuthTerminalError):
            await adapter._send_account_auth_with_recovery()

    asyncio.run(_attempts())

    assert shared_token.refreshes == 1


@pytest.mark.parametrize(
    "text", ["Trading account is not authorized", "Account not authorized"]
)
def test_a_retried_account_never_refreshes_on_an_account_refusal(
    isolated_db_sandbox, clock, shared_token, monkeypatch, text
):
    current_runtime().block_ctrader_account(ACCOUNT, text)
    shared_token.refusal = ("INVALID_REQUEST", text)

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT],
        ticks=8,
        tick_seconds=10,
    )

    assert len(shared_token.attempts) == 1
    assert shared_token.refreshes == 0


def test_a_listener_that_already_failed_is_left_for_the_cleanup_to_log():
    async def _main():
        async def _fail():
            raise RuntimeError("listener died")

        task = asyncio.create_task(_fail())
        await asyncio.wait([task])
        tasks = {ACCOUNT: task}
        await daemon._cancel_listener_tasks([ACCOUNT], tasks)
        assert tasks == {ACCOUNT: task}
        task.exception()

    asyncio.run(_main())


def test_a_reconnected_account_may_refresh_on_its_next_refusal(
    isolated_db_sandbox, clock, shared_token
):
    """The successful connect ends the episode that withheld the refresh."""
    current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    clock.value += runtime_module.CTRADER_AUTH_RETRY_BASE_SECONDS
    # The fake broker accepts every token but the first under this refusal.
    shared_token.refusal = ("CH_ACCESS_TOKEN_INVALID", "Invalid access token")
    env_text = shared_token.env_path.read_text(encoding="utf-8")
    shared_token.env_path.write_text(
        env_text.replace("access-0", "access-9").replace("refresh-0", "refresh-9"),
        encoding="utf-8",
    )
    adapters: dict = {}

    async def _connect_then_refuse():
        await daemon._release_due_ctrader_blocks({})
        await daemon._ensure_adapter_for_active_account(
            ACCOUNT,
            {ACCOUNT: LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT)},
            adapters,
            accounts_env_values={
                "CTRADER_ACCESS_TOKEN": "access-9",
                "CTRADER_REFRESH_TOKEN": "refresh-9",
            },
        )
        assert shared_token.refreshes == 0
        shared_token.refusal = ("INVALID_REQUEST", "Trading account is not authorized")
        with pytest.raises(CTraderApiError):
            await adapters[ACCOUNT]._send_account_auth_with_recovery()

    asyncio.run(_connect_then_refuse())

    assert shared_token.refreshes == 1
