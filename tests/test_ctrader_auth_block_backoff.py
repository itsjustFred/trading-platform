"""A refused cTrader authorization is retried with a backoff, not forever blocked.

On 2026-12-19 the broker answered "Trading account is not authorized" once,
right after a connection outage. The daemon took that as final: the account had
no adapter for 24 hours, until an unrelated restart connected it at the first
attempt.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("ctrader_open_api")
from ctrader_open_api.messages import OpenApiMessages_pb2 as messages

import live_runner.daemon as daemon
from live_runner import ctrader_adapter, token_refresh_budget
from live_runner import runtime as runtime_module
from live_runner.ctrader_adapter import (
    CTraderApiError,
    CTraderAuthTerminalError,
    CTraderLiveAdapter,
)
from live_runner.ledger.store import save_live_signal
from live_runner.runtime import current_runtime
from shared.models import LiveAccountConfig, LiveSignal
from tests.conftest import seed_live_deployments

ACCOUNT = "acc-ctrader"


@pytest.fixture
def clock(monkeypatch):
    now = types.SimpleNamespace(value=1_000.0)
    fake_time = types.SimpleNamespace(monotonic=lambda: now.value)
    monkeypatch.setattr(runtime_module, "time", fake_time)
    monkeypatch.setattr(token_refresh_budget, "time", fake_time)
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


@pytest.mark.parametrize(("held_seconds", "next_wait"), [(899.0, 480.0), (900.0, 60.0)])
def test_only_a_session_that_held_resets_the_backoff(clock, broker, held_seconds, next_wait):
    """The broker can accept a connect and refuse the account a moment later."""
    for _ in range(3):
        _ensure({})
        clock.value = current_runtime().ctrader_auth_retry_at[ACCOUNT]
        asyncio.run(daemon._release_due_ctrader_blocks({}))
    broker.refuse = False
    _ensure({})
    clock.value += held_seconds
    current_runtime().note_ctrader_session_ok(ACCOUNT)

    broker.refuse = True
    _ensure({})

    assert current_runtime().ctrader_auth_retry_at[ACCOUNT] - clock.value == next_wait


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

    # A connect that does not hold is still the same outage.
    broker.refuse = False
    _refused_again(clock)
    broker.refuse = True
    _ensure({})
    assert _errors(caplog) == [daemon._ACCOUNT_AUTH_OUTAGE_LOG]

    broker.refuse = False
    _refused_again(clock)
    clock.value += token_refresh_budget.AUTH_SETTLE_SECONDS
    assert current_runtime().note_ctrader_session_ok(ACCOUNT) is True
    assert current_runtime().note_ctrader_session_ok(ACCOUNT) is False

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


class _Transport:
    """A client whose socket opens at once and which never sends anything."""

    running = False

    def __init__(self, adapter) -> None:
        self._adapter = adapter

    def startService(self) -> None:
        self.running = True
        self._adapter._on_connected(self)

    def stopService(self) -> None:
        self.running = False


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
    """A broker that grants refreshes but refuses ``ACCOUNT`` at ``refuse_at``.

    Only the socket and the broker's answers are faked. ``connect``, the token
    refresh and the retries are the real ones.
    """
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
        failing_refreshes=0,
        refuse_at=messages.ProtoOAAccountAuthReq,
        refusal=("INVALID_REQUEST", "Trading account is not authorized"),
        only_first_token=False,
        real_reconcile=False,
        healthy=_Listening(types.SimpleNamespace(refuse=False, attempts=0)),
    )

    def _answer(adapter, request):
        if isinstance(request, messages.ProtoOARefreshTokenReq):
            if state.failing_refreshes:
                state.failing_refreshes -= 1
                raise CTraderApiError(error_code="CH_SERVER_ERROR", description="try later")
            state.refreshes += 1
            return messages.ProtoOARefreshTokenRes(
                accessToken=f"access-{state.refreshes}",
                refreshToken=f"refresh-{state.refreshes}",
                tokenType="bearer",
                expiresIn=1,
            )
        if isinstance(request, state.refuse_at) and not (
            state.only_first_token and adapter.access_token != "access-0"
        ):
            code, text = state.refusal
            raise CTraderApiError(error_code=code, description=text)
        account = {"ctidTraderAccountId": 11111111}
        if isinstance(request, messages.ProtoOAApplicationAuthReq):
            return messages.ProtoOAApplicationAuthRes()
        if isinstance(request, messages.ProtoOAAccountAuthReq):
            return messages.ProtoOAAccountAuthRes(**account)
        if isinstance(request, messages.ProtoOASymbolsListReq):
            response = messages.ProtoOASymbolsListRes(**account)
            response.symbol.add(symbolId=1, symbolName="EURUSD")
            return response
        if isinstance(request, messages.ProtoOASymbolByIdReq):
            response = messages.ProtoOASymbolByIdRes(**account)
            response.symbol.add(
                symbolId=1, digits=5, pipPosition=4, lotSize=10_000_000,
                minVolume=100_000, maxVolume=10_000_000_000, stepVolume=100_000,
            )
            return response
        if isinstance(request, messages.ProtoOAReconcileReq):
            return messages.ProtoOAReconcileRes(**account)
        if isinstance(request, messages.ProtoOAOrderListReq):
            return messages.ProtoOAOrderListRes(**account)
        if isinstance(request, messages.ProtoOADealListReq):
            return messages.ProtoOADealListRes(**account)
        if isinstance(request, messages.ProtoOATraderReq):
            response = messages.ProtoOATraderRes(**account)
            response.trader.ctidTraderAccountId = 11111111
            response.trader.balance = 10_000
            response.trader.depositAssetId = 1
            response.trader.moneyDigits = 2
            return response
        raise AssertionError(f"unexpected request {type(request).__name__}")

    def _create(account, *, accounts_env_values, **_kwargs):
        if account.id == HEALTHY:
            return state.healthy
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token=accounts_env_values["CTRADER_ACCESS_TOKEN"],
            refresh_token=accounts_env_values["CTRADER_REFRESH_TOKEN"],
            account_id="11111111",
            account_config_id=account.id,
            accounts_env_path=env_path,
            demo=True,
        )
        real_connect = adapter.connect

        async def _send(request, **_kwargs):
            return _answer(adapter, request)

        async def _connect():
            state.attempts.append(clock.value)
            await real_connect()

        async def _listen():
            await asyncio.Event().wait()

        async def _reconcile():
            await adapter._send_request_with_refresh_retry(
                messages.ProtoOAReconcileReq(ctidTraderAccountId=11111111)
            )

        monkeypatch.setattr(adapter, "_create_client", lambda: _Transport(adapter))
        monkeypatch.setattr(adapter, "_send_request", _send)
        monkeypatch.setattr(adapter, "connect", _connect)
        monkeypatch.setattr(adapter, "listen_executions", _listen)
        if not state.real_reconcile:
            monkeypatch.setattr(adapter, "reconcile_executions", _reconcile)
        return adapter

    monkeypatch.setenv("CTRADER_CONNECT_BACKOFF_S", "0")
    # No socket is opened, and another test may already have imported a reactor.
    monkeypatch.setattr(ctrader_adapter, "_ensure_asyncio_twisted_reactor", lambda _loop: None)
    monkeypatch.setattr(daemon, "_create_adapter_for_account", _create)
    state.create = _create
    return state


#: Every request of one connect that the broker can answer with a refusal.
CONNECT_REQUESTS = [
    messages.ProtoOAAccountAuthReq,
    messages.ProtoOASymbolsListReq,
    messages.ProtoOASymbolByIdReq,
]


def _block_after_a_refresh() -> None:
    """The account is blocked and its refusal has already survived a refresh."""
    current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    current_runtime().token_refresh_budget(ACCOUNT).spend("access-0")


@pytest.mark.parametrize("refuse_at", CONNECT_REQUESTS)
def test_retrying_a_refused_account_leaves_the_shared_token_and_its_siblings_alone(
    isolated_db_sandbox, clock, shared_token, monkeypatch, refuse_at
):
    _block_after_a_refresh()
    shared_token.refuse_at = refuse_at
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


@pytest.mark.parametrize("refuse_at", CONNECT_REQUESTS)
def test_a_first_refusal_refreshes_once_and_then_backs_off(
    isolated_db_sandbox, clock, shared_token, monkeypatch, refuse_at
):
    """The refresh changes the credentials the loop watches. That releases the
    block for one try with the new pair, but must not restart the backoff."""
    shared_token.refuse_at = refuse_at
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
    """The block came without a refresh, so the outage still has one to spend."""
    current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    shared_token.refusal = ("CH_ACCESS_TOKEN_INVALID", "Invalid access token")
    shared_token.only_first_token = True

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


@pytest.mark.parametrize("settled", [False, True], ids=["first_refusal", "settled_block"])
@pytest.mark.parametrize(
    "refusal",
    [
        ("CH_ACCESS_TOKEN_INVALID", "Invalid access token"),
        ("CH_ACCESS_TOKEN_INVALID", "invalid token"),
        ("NOT_AUTHORIZED", "not authorized"),
    ],
)
def test_a_token_error_that_survives_a_refresh_blocks_and_does_not_refresh_again(
    isolated_db_sandbox, clock, shared_token, monkeypatch, refusal, settled
):
    """The broker's wording must not decide how often the shared pair rotates."""
    if settled:
        current_runtime().block_ctrader_account(ACCOUNT, "Trading account is not authorized")
    shared_token.refusal = refusal

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT, HEALTHY],
        ticks=60,
        tick_seconds=10,
    )

    assert shared_token.refreshes == 1
    assert shared_token.healthy.disconnects <= 1
    assert ACCOUNT in current_runtime().ctrader_auth_blocked_accounts
    assert len(shared_token.attempts) <= 4


def test_a_refusal_that_the_reconciliation_swallows_does_not_reopen_the_refresh(
    isolated_db_sandbox, clock, shared_token, monkeypatch
):
    """``connect`` succeeds although the broker refused the order list.

    That used to count as "the broker accepts the account again".
    """
    seed_live_deployments(None, ["dep"], account_id=ACCOUNT)
    save_live_signal(
        LiveSignal(
            id="00000000-0000-4000-8000-000000000769",
            deployment_id="dep",
            symbol="EURUSD",
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime.now(UTC) - timedelta(minutes=20),
            metadata={},
        )
    )
    shared_token.real_reconcile = True
    shared_token.refuse_at = messages.ProtoOAOrderListReq

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT, HEALTHY],
        ticks=60,
        tick_seconds=10,
    )

    assert shared_token.refreshes == 1
    assert shared_token.healthy.disconnects <= 1


def test_a_refusal_in_the_balance_poll_waits_longer_each_time(
    isolated_db_sandbox, clock, shared_token, monkeypatch
):
    """Every reconnect succeeds and the poll after it is refused again."""
    shared_token.refuse_at = messages.ProtoOATraderReq
    waits = []

    async def _poll(_number, adapters):
        adapter = adapters.get(ACCOUNT)
        if adapter is None or not daemon._adapter_is_ready(adapter):
            return
        with contextlib.suppress(CTraderAuthTerminalError):
            await daemon._poll_adapter_balance(
                adapters, ACCOUNT, adapter, datetime.now(UTC)
            )
        waits.append(current_runtime().ctrader_auth_retry_at[ACCOUNT] - clock.value)

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT, HEALTHY],
        ticks=60,
        tick_seconds=10,
        on_tick=_poll,
    )

    # The first refresh releases the first block for a try with the new pair.
    assert waits == [60.0, 120.0, 240.0, 480.0]
    assert shared_token.refreshes == 1
    assert shared_token.healthy.disconnects <= 1


def test_a_successful_balance_poll_ends_the_outage_of_a_session_that_held(
    isolated_db_sandbox, clock, shared_token, monkeypatch, caplog
):
    """The wiring: the poll is the periodic proof that the broker answers."""
    _block_after_a_refresh()
    current_runtime().release_ctrader_block(ACCOUNT)
    current_runtime().ctrader_auth_outage_paged.add(ACCOUNT)
    caplog.set_level(logging.INFO, logger=daemon.logger.name)
    shared_token.refuse_at = ()
    failures = {}
    over_at = []

    async def _poll(_number, adapters):
        await daemon._poll_adapter_balance(
            adapters, ACCOUNT, adapters[ACCOUNT], datetime.now(UTC)
        )
        failures[clock.value - 1_000.0] = dict(current_runtime().ctrader_auth_failure_counts)
        if daemon._ACCOUNT_AUTH_OUTAGE_OVER_LOG in caplog.messages:
            over_at.append(clock.value - 1_000.0)

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT],
        ticks=4,
        tick_seconds=300,
        on_tick=_poll,
    )

    assert over_at == [900.0]
    assert failures == {0.0: {ACCOUNT: 1}, 300.0: {ACCOUNT: 1}, 600.0: {ACCOUNT: 1}, 900.0: {}}
    assert current_runtime().token_refresh_budget(ACCOUNT).available()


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

    with pytest.raises(CTraderAuthTerminalError):
        asyncio.run(adapter.connect())

    assert shared_token.refreshes == 1


@pytest.mark.parametrize(
    "text", ["Trading account is not authorized", "Account not authorized"]
)
def test_a_retried_account_never_refreshes_on_an_account_refusal(
    isolated_db_sandbox, clock, shared_token, monkeypatch, text
):
    _block_after_a_refresh()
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


@pytest.mark.parametrize(("held_seconds", "refreshes"), [(899.0, 0), (900.0, 1)])
def test_a_reconnected_account_may_refresh_again_once_its_session_held(
    isolated_db_sandbox, clock, shared_token, held_seconds, refreshes
):
    """A successful connect alone does not end the outage that spent the refresh."""
    _block_after_a_refresh()
    clock.value += runtime_module.CTRADER_AUTH_RETRY_BASE_SECONDS
    adapters: dict = {}

    async def _connect_then_refuse():
        await daemon._release_due_ctrader_blocks({})
        shared_token.refuse_at = ()
        await daemon._ensure_adapter_for_active_account(
            ACCOUNT,
            {ACCOUNT: LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT)},
            adapters,
            accounts_env_values={
                "CTRADER_ACCESS_TOKEN": "access-0",
                "CTRADER_REFRESH_TOKEN": "refresh-0",
            },
        )
        clock.value += held_seconds
        current_runtime().note_ctrader_session_ok(ACCOUNT)
        shared_token.refuse_at = messages.ProtoOAAccountAuthReq
        with pytest.raises((CTraderApiError, CTraderAuthTerminalError)):
            await adapters[ACCOUNT]._send_account_auth_with_recovery()

    asyncio.run(_connect_then_refuse())

    assert shared_token.refreshes == refreshes


@pytest.mark.parametrize("refuse_at", CONNECT_REQUESTS)
def test_a_failed_refresh_is_tried_again_at_the_next_retry(
    isolated_db_sandbox, clock, shared_token, monkeypatch, refuse_at
):
    """A dead token that is worded as an account refusal needs one refresh that works."""
    shared_token.refuse_at = refuse_at
    shared_token.failing_refreshes = 1
    shared_token.only_first_token = True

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


def test_a_refusal_after_the_symbols_loaded_refreshes_once_too(
    isolated_db_sandbox, clock, shared_token, monkeypatch
):
    """The reconcile request is part of the connect, so it must not reopen the refresh."""
    shared_token.refuse_at = messages.ProtoOAReconcileReq
    adapter = shared_token.create(
        LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT),
        accounts_env_values={
            "CTRADER_ACCESS_TOKEN": "access-0",
            "CTRADER_REFRESH_TOKEN": "refresh-0",
        },
    )

    async def _reconcile():
        try:
            await adapter._send_request_with_refresh_retry(
                messages.ProtoOAReconcileReq(ctidTraderAccountId=11111111)
            )
        except CTraderApiError as exc:
            adapter._raise_terminal_auth_from_api_error(exc)
            raise

    monkeypatch.setattr(adapter, "reconcile_executions", _reconcile)

    with pytest.raises(CTraderAuthTerminalError):
        asyncio.run(adapter.connect())

    assert shared_token.refreshes == 1
    assert not adapter.token_refresh_budget.available()


def test_a_refresh_that_answers_the_refusal_is_spent_until_the_session_held(
    isolated_db_sandbox, clock, shared_token
):
    """The next token expiry of a healthy session must find a refresh again."""
    shared_token.refuse_at = messages.ProtoOAReconcileReq
    shared_token.only_first_token = True
    adapter = shared_token.create(
        LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT),
        accounts_env_values={
            "CTRADER_ACCESS_TOKEN": "access-0",
            "CTRADER_REFRESH_TOKEN": "refresh-0",
        },
    )
    budget = adapter.token_refresh_budget = current_runtime().token_refresh_budget(ACCOUNT)

    async def _request():
        adapter._loop = asyncio.get_running_loop()
        adapter._load_openapi_types()
        await adapter._send_request_with_refresh_retry(
            messages.ProtoOAReconcileReq(ctidTraderAccountId=11111111)
        )

    asyncio.run(_request())

    assert shared_token.refreshes == 1
    assert not budget.available()
    clock.value += token_refresh_budget.AUTH_SETTLE_SECONDS
    current_runtime().note_ctrader_session_ok(ACCOUNT)
    assert budget.available()


def test_a_spent_refresh_still_adopts_the_pair_a_sibling_wrote(
    isolated_db_sandbox, clock, shared_token
):
    """Taking over a persisted pair rotates nothing, so it costs nothing."""
    adapter = shared_token.create(
        LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT),
        accounts_env_values={
            "CTRADER_ACCESS_TOKEN": "access-0",
            "CTRADER_REFRESH_TOKEN": "refresh-0",
        },
    )
    adapter.token_refresh_budget.spend("access-0")
    text = shared_token.env_path.read_text(encoding="utf-8")
    shared_token.env_path.write_text(
        text.replace("access-0", "access-9").replace("refresh-0", "refresh-9"),
        encoding="utf-8",
    )

    async def _refresh():
        adapter._loop = asyncio.get_running_loop()
        adapter._load_openapi_types()
        return await adapter._refresh_access_token(failed_access_token="access-0")

    assert asyncio.run(_refresh()) is True
    assert adapter.access_token == "access-9"
    assert shared_token.refreshes == 0


def test_a_withheld_refresh_counts_as_a_refusal(clock, isolated_db_sandbox, shared_token):
    """Otherwise a session whose requests are refused could settle all the same."""
    adapter = shared_token.create(
        LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT),
        accounts_env_values={
            "CTRADER_ACCESS_TOKEN": "access-0",
            "CTRADER_REFRESH_TOKEN": "refresh-0",
        },
    )
    budget = adapter.token_refresh_budget
    budget.spend("access-0")
    clock.value += token_refresh_budget.AUTH_SETTLE_SECONDS - 1

    async def _refresh():
        adapter._loop = asyncio.get_running_loop()
        adapter._load_openapi_types()
        return await adapter._refresh_access_token(failed_access_token="access-0")

    assert asyncio.run(_refresh()) is False
    clock.value += 1
    assert not budget.is_settled()


def test_an_account_that_stays_refused_may_refresh_again_after_a_day(clock):
    """Its token can expire meanwhile, and nothing else would replace it."""
    budget = token_refresh_budget.TokenRefreshBudget()
    budget.spend("access-0")

    clock.value += token_refresh_budget.REFRESH_REOPEN_SECONDS - 1
    assert not budget.available()
    clock.value += 1
    assert budget.available()


def test_two_accounts_have_their_own_refresh(clock):
    current_runtime().token_refresh_budget(ACCOUNT).spend("access-0")

    assert not current_runtime().token_refresh_budget(ACCOUNT).available()
    assert current_runtime().token_refresh_budget(HEALTHY).available()


def test_a_refused_account_auth_uses_the_pair_another_request_just_got(
    clock, isolated_db_sandbox, shared_token, monkeypatch
):
    """The refresh of the other request already answers this refusal."""
    shared_token.only_first_token = True
    adapter = shared_token.create(
        LiveAccountConfig(id=ACCOUNT, broker="ctrader", name=ACCOUNT),
        accounts_env_values={
            "CTRADER_ACCESS_TOKEN": "access-0",
            "CTRADER_REFRESH_TOKEN": "refresh-0",
        },
    )
    answer = adapter._send_request

    async def _send(request, **kwargs):
        if (
            isinstance(request, messages.ProtoOAAccountAuthReq)
            and request.accessToken == "access-0"
        ):
            await adapter._refresh_access_token(failed_access_token="access-0")
            raise CTraderApiError(
                error_code="CH_ACCESS_TOKEN_INVALID", description="Invalid access token"
            )
        return await answer(request, **kwargs)

    monkeypatch.setattr(adapter, "_send_request", _send)

    async def _auth():
        adapter._loop = asyncio.get_running_loop()
        adapter._load_openapi_types()
        await adapter._send_account_auth_with_recovery()

    asyncio.run(_auth())

    assert shared_token.refreshes == 1
    assert adapter._session_access_token == "access-1"


@pytest.mark.parametrize("released_by", ["backoff", "credentials"])
def test_the_time_spent_blocked_does_not_count_as_quiet(clock, released_by):
    """A balance poll can succeed while the connect after a long wait still runs."""
    runtime = current_runtime()
    for _ in range(5):
        runtime.block_ctrader_account(ACCOUNT, "Trading account is not authorized")
        clock.value = runtime.ctrader_auth_retry_at[ACCOUNT]
        if released_by == "backoff":
            assert runtime.release_due_ctrader_blocks() == [ACCOUNT]
        else:
            runtime.release_ctrader_block(ACCOUNT)

    runtime.note_ctrader_session_ok(ACCOUNT)

    assert runtime.ctrader_auth_failure_counts == {ACCOUNT: 5}


@pytest.mark.parametrize(
    ("entered", "refreshes"),
    [
        ("access-0", 1),  # expired, but its refresh token works
        ("access-9", 0),  # works right away
    ],
)
def test_entered_credentials_give_the_account_its_refresh_back(
    isolated_db_sandbox, clock, shared_token, monkeypatch, entered, refreshes
):
    _block_after_a_refresh()
    current_runtime().token_refresh_budget(ACCOUNT).spend("access-lost")
    shared_token.only_first_token = True
    text = shared_token.env_path.read_text(encoding="utf-8")
    shared_token.env_path.write_text(text.replace("access-0", "access-old"), encoding="utf-8")
    os.utime(shared_token.env_path, (1_000_000_000, 1_000_000_000))

    async def _enter(number, _adapters):
        if number == 2:
            shared_token.env_path.write_text(
                text.replace("access-0", entered), encoding="utf-8"
            )

    _run_loop(
        monkeypatch,
        clock,
        shared_token.env_path,
        account_ids=[ACCOUNT],
        ticks=5,
        tick_seconds=10,
        on_tick=_enter,
    )

    assert shared_token.refreshes == refreshes
    assert current_runtime().ctrader_auth_blocked_accounts == set()


def test_the_pair_of_a_siblings_refresh_does_not_give_a_refresh_back(clock):
    runtime = current_runtime()
    runtime.token_refresh_budget(ACCOUNT).spend("access-1")
    runtime.token_refresh_budget(HEALTHY).spend("access-2")

    runtime.allow_refresh_for_entered_credentials(ACCOUNT, "access-2")
    assert not runtime.token_refresh_budget(ACCOUNT).available()

    runtime.allow_refresh_for_entered_credentials(ACCOUNT, "access-new")
    assert runtime.token_refresh_budget(ACCOUNT).available()
    assert not runtime.token_refresh_budget(HEALTHY).available()
