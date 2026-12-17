"""Live daemon graceful shutdown: SIGINT/SIGTERM, drain, cleanup and exit codes.

Every test uses the throwaway SQLite sandbox from ``tests/conftest.py`` and a
fake adapter: no broker, network, service or production database is touched, and
no order can reach anyone. What is under test is the wiring real shutdown needs:

    signal -> stop flag -> drain of the in-flight order submission
           -> close our own connections -> exit code

Two properties are load-bearing for correctness and are pinned here:

* an order submission that is already in flight is allowed to finish, because
  cancelling it mid-request leaves the broker outcome unknown (half-written
  ``live_signals`` row, order at the broker that the daemon never recorded); and
* nothing after the stop flag is set may start a new order, because that order
  would be submitted while the connections it needs are being torn down.

Portability: CI runs this suite on Linux only (the Windows job builds the wheel and
runs the wheel smoke test), so the Windows guards protect a local run - and there
they matter, because on Windows ``os.kill`` cannot deliver SIGINT/SIGTERM to the
current process (``TerminateProcess`` is uncatchable). Real delivery is therefore
skipped there and the same handler is invoked directly: the entry point a real
signal reaches.
"""

from __future__ import annotations

import asyncio
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import live_runner.daemon as daemon
import live_runner.daemon_supervisor as supervisor
import live_runner.shutdown as shutdown_module
from live_runner.base_adapter import ControlOutcome
from live_runner.daemon_cli import EXIT_WORKER_JOIN_TIMEOUT
from live_runner.deployments_store import (
    get_live_deployment,
    list_live_deployment_submission_claims,
)
from live_runner.kill_switch import (
    KillSwitchMode,
    KillSwitchState,
    enforce_live_kill_switch,
)
from live_runner.runtime import current_runtime
from live_runner.shutdown import (
    DEFAULT_CLEANUP_TIMEOUT_SECONDS,
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    EXIT_CLEANUP_TIMEOUT,
    EXIT_CRASH,
    EXIT_OK,
    FORCED_EXIT_CODE,
    SENTRY_FLUSH_TIMEOUT_SECONDS,
    ShutdownCoordinator,
    SubmissionRefusedError,
    close_the_loop_bounded,
    release_twisted_reactor_threads,
    release_twisted_reactor_threads_bounded,
)
from risk import TradeSignal
from shared.db import core as _db_core
from shared.models import LiveDeploymentConfig
from tests.conftest import sandboxed_env
from tests.helpers.adapter import FakeLiveAdapter

ACCOUNT_ID = "acc-1"
DEPLOYMENT_ID = "22222222-2222-2222-2222-222222222222"
ACCOUNTS_ENV = Path(__file__).resolve().parents[1] / ".accounts.env"

# Windows cannot deliver SIGINT/SIGTERM to a process with os.kill (it calls
# TerminateProcess, which is uncatchable), so real-delivery tests skip there; the
# handler entry point they reach is invoked directly in the other tests.
needs_real_signals = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows cannot deliver SIGINT/SIGTERM to a process"
)


class _GateAdapter(FakeLiveAdapter):
    """Broker stand-in whose order submission can be held open and observed.

    ``submit_order`` records its two persistence steps (the broker accepting the
    order, then the record of it) with an await in between, so a test can land
    a shutdown on an order that is half-way through. ``writes`` is what a real
    adapter would have durably left behind: it must be both steps or neither of
    them *because of the shutdown*; one step only is the half-written state.
    """

    demo = True

    def __init__(self, *, hold_forever: bool = False) -> None:
        self.hold_forever = hold_forever
        self.release = asyncio.Event()
        self.entered = asyncio.Event()
        self.submit_calls = 0
        self.writes: list[str] = []
        self.cancelled = False
        self.disconnect_calls = 0
        # Broker *mutations* that shutdown must never request.
        self.mutation_calls: list[str] = []

    async def get_balance(self) -> tuple[float, float]:
        return 100_000.0, 100_000.0

    async def get_equity(self) -> float:
        return 100_000.0

    async def get_used_margin(self) -> float:
        return 0.0

    async def get_max_leverage(self, symbol: str) -> float:
        return 500.0

    async def get_pip_value(self, symbol: str) -> Any:
        # Entries are sized from the broker's pip value and refused without one:
        # a USD-quoted share in a USD account moves 1.0 per 1.0.
        from live_runner.base_adapter import LivePipValue

        return LivePipValue(
            value=1.0,
            units_per_qty=1.0,
            conversion_rate=1.0,
            quote_asset="USD",
            account_asset="USD",
            source="test",
        )

    async def get_quote(self, symbol: str) -> Any:
        # The entry-deviation gate wants a quote at the signal's entry price.
        from live_runner.base_adapter import LiveQuote

        return LiveQuote(
            bid=200.0, ask=200.0, timestamp=datetime.now(timezone.utc), source="test"
        )

    async def submit_order(self, signal: Any, *, qty: float | None = None) -> str:
        self.submit_calls += 1
        self.writes.append("broker-accepted")
        self.entered.set()
        try:
            if self.hold_forever:
                await asyncio.Event().wait()
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.writes.append("recorded")
        return "order-1"

    async def disconnect(self) -> None:
        self.disconnect_calls += 1

    async def cancel_open_orders(self) -> Any:
        self.mutation_calls.append("cancel_open_orders")
        raise AssertionError("shutdown must never cancel open orders")

    async def close_all_positions(self) -> Any:
        self.mutation_calls.append("close_all_positions")
        raise AssertionError("shutdown must never flatten positions")

    async def cancel_orphaned_protections(self) -> Any:
        self.mutation_calls.append("cancel_orphaned_protections")
        raise AssertionError("shutdown must never sweep protections")


class _KillSwitchSweepAdapter(_GateAdapter):
    """``_GateAdapter`` plus the kill-switch control plane (#300).

    The sweep is the same cancel/flatten/orphan sequence STOPPED enforcement
    runs, so the shutdown drain has to cover it exactly like an order
    submission: a flatten already at the broker when the stop flag lands must
    be awaited, and none may start after it.
    """

    supports_cancel_orders = True
    supports_flatten = True

    def __init__(self, *, hold_flatten: bool = False) -> None:
        super().__init__()
        self.hold_flatten = hold_flatten
        self.flatten_entered = asyncio.Event()
        self.release_flatten = asyncio.Event()
        self.sweep_calls: list[str] = []

    async def cancel_open_orders(self) -> ControlOutcome:
        self.sweep_calls.append("cancel_open_orders")
        return ControlOutcome(completed=1)

    async def close_all_positions(self) -> ControlOutcome:
        self.sweep_calls.append("close_all_positions")
        self.flatten_entered.set()
        if self.hold_flatten:
            await self.release_flatten.wait()
        return ControlOutcome(completed=1)

    async def cancel_orphaned_protections(self) -> ControlOutcome:
        self.sweep_calls.append("cancel_orphaned_protections")
        return ControlOutcome(completed=1)


class _RecordingScheduler:
    def __init__(self) -> None:
        self.stopped = 0

    async def stop(self) -> None:
        self.stopped += 1


def _seed_deployment(database: Any) -> LiveDeploymentConfig:
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(
            database.LiveAccountModel(
                id=ACCOUNT_ID, broker="ctrader", name="demo", is_demo=True
            )
        )
        session.add(
            database.LiveDeploymentModel(
                id=DEPLOYMENT_ID,
                strategy_name="discord::ramjet",
                account_id=ACCOUNT_ID,
                symbols_json=["AAPL"],
                timeframe="1h",
                status="ACTIVE",
            )
        )
        session.commit()
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    return deployment


def _trade_signal() -> TradeSignal:
    return TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=200.0,
        stop_loss=195.0,
        take_profit=210.0,
        timeframe="1h",
        metadata={
            "discord_channel_id": "channel-1",
            "received_at": datetime.now(timezone.utc).isoformat(),
        },
    )


async def _submit(adapter: _GateAdapter, deployment: LiveDeploymentConfig) -> Any:
    return await daemon._submit_internal_strategy_signal(
        adapter,  # type: ignore[arg-type]
        deployment,
        _trade_signal(),
    )


def _run_daemon(coordinator: ShutdownCoordinator, **kwargs: Any) -> Any:
    return daemon.run_daemon(
        accounts_env=ACCOUNTS_ENV,
        shutdown=coordinator,
        install_signal_handlers=False,
        drain_timeout_seconds=kwargs.pop("drain_timeout_seconds", 2.0),
        cleanup_timeout_seconds=kwargs.pop("cleanup_timeout_seconds", 2.0),
    )


def _new_coordinator() -> ShutdownCoordinator:
    return ShutdownCoordinator(force_exit_fn=lambda code: pytest.fail("forced exit"))


class _NoopLoop:
    """Loop stand-in for the direct-handler test: only needs the callback API."""

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, fn: Any, *args: Any) -> None:
        fn(*args)


# ─── the stop flag: signals set it ─────────────────────────────────────────────


@needs_real_signals
def test_sigterm_handler_sets_the_stop_flag() -> None:
    """The installed SIGTERM handler must flip the flag AND wake the loop.

    Without the ``call_soon_threadsafe`` wake-up the daemon's shutdown wait would
    sit on an unset event until the next unrelated callback happened to run.
    """
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: pytest.fail("unused"))

    async def _deliver() -> None:
        coordinator.bind(asyncio.get_running_loop())
        installed = coordinator.install_signal_handlers()
        assert "SIGTERM" in installed
        os.kill(os.getpid(), signal.SIGTERM)
        # The handler runs in the main thread; the event is set from the loop.
        await asyncio.wait_for(coordinator.wait(), timeout=5)

    try:
        asyncio.run(_deliver())
    finally:
        # A handler left installed would swallow Ctrl-C for the rest of the
        # session: pytest would keep running with a stale coordinator instead of
        # raising KeyboardInterrupt.
        coordinator.restore_signal_handlers()
    assert coordinator.requested is True
    assert coordinator.reason == "SIGTERM"


@needs_real_signals
def test_sigint_handler_sets_the_stop_flag() -> None:
    """Ctrl-C reaches the same entry point, with the same reason string."""
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: pytest.fail("unused"))

    async def _deliver() -> None:
        coordinator.bind(asyncio.get_running_loop())
        coordinator.install_signal_handlers()
        os.kill(os.getpid(), signal.SIGINT)
        await asyncio.wait_for(coordinator.wait(), timeout=5)

    try:
        asyncio.run(_deliver())
    finally:
        coordinator.restore_signal_handlers()
    assert coordinator.requested is True
    assert coordinator.reason == "SIGINT"


def test_second_signal_forces_an_immediate_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first signal drains; any later one gives up on graceful and exits.

    The drain is bounded precisely so an operator who sees the process hanging
    on a stuck broker call can end it without waiting for the timeout.
    """
    forced: list[int] = []
    coordinator = ShutdownCoordinator(force_exit_fn=forced.append)

    coordinator.request("SIGTERM")
    assert coordinator.request("SIGTERM") is False, "only the first signal drains"

    coordinator.handle_signal(signal.SIGINT)
    assert forced == [FORCED_EXIT_CODE]


def test_the_default_force_exit_reaches_os_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second signal's production path is ``os._exit``: pin it, it skips cleanup.

    A coordinator built without an injected ``force_exit_fn`` - what ``main()``
    and every real daemon run use - must terminate the process through
    ``os._exit`` with the forced-exit code, and only after the logs are flushed.
    """
    flushed: list[int] = []
    exits: list[int] = []
    monkeypatch.setattr(shutdown_module.logging, "shutdown", lambda: flushed.append(1))
    monkeypatch.setattr(shutdown_module.os, "_exit", exits.append)

    coordinator = ShutdownCoordinator()
    coordinator.request("SIGTERM")
    assert coordinator.request("SIGTERM") is False

    coordinator.handle_signal(signal.SIGINT)

    assert flushed == [1], "log handlers must be flushed before the interpreter is killed"
    assert exits == [FORCED_EXIT_CODE]


@needs_real_signals
def test_handler_entry_point_reaches_the_coordinator_in_a_thread() -> None:
    """``signal.signal`` (not ``loop.add_signal_handler``) is what makes this work.

    The same code has to run on Windows, and the handler must never await - it
    runs in the main thread between bytecodes.
    """
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    coordinator.bind(_NoopLoop())
    # Capture the original handler BEFORE installing: after the install,
    # ``getsignal`` returns this test's coordinator handler, and re-installing it
    # in the teardown would put back exactly the handler ``restore`` just removed.
    previous = signal.getsignal(signal.SIGTERM)
    coordinator.install_signal_handlers()
    assert threading.current_thread() is threading.main_thread()

    try:
        os.kill(os.getpid(), signal.SIGTERM)
        # No loop callbacks run here on purpose: the flag must already be set.
        assert coordinator.requested is True
    finally:
        coordinator.restore_signal_handlers()
    assert signal.getsignal(signal.SIGTERM) == previous, "the original handler is back"


def test_restore_puts_the_previous_handlers_back(monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    previous = {name: signal.getsignal(getattr(signal, name)) for name in ("SIGINT", "SIGTERM")}

    coordinator.install_signal_handlers()
    coordinator.restore_signal_handlers()

    for name, handler in previous.items():
        assert signal.getsignal(getattr(signal, name)) == handler


def test_windows_without_sigterm_still_installs_sigint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A platform whose ``signal`` module has no SIGTERM must not crash.

    The guard matters: ``getattr(signal, "SIGTERM")`` without the ``hasattr``
    check is an AttributeError during daemon start-up on such a platform, and
    ``signal.signal(SIGINT, ...)`` alone keeps Ctrl-C working there.
    """
    installed: list[tuple[int, Any]] = []

    class _SignalModuleWithoutSIGTERM:
        SIGINT = signal.SIGINT
        Signals = signal.Signals

        @staticmethod
        def signal(signum: int, handler: Any) -> Any:
            installed.append((signum, handler))
            return None

    monkeypatch.setattr(shutdown_module, "signal", _SignalModuleWithoutSIGTERM)
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)

    assert coordinator.install_signal_handlers() == ["SIGINT"]
    assert [signum for signum, _ in installed] == [signal.SIGINT]

    coordinator.request("SIGINT")
    assert coordinator.requested is True


def test_unknown_signal_number_is_named_not_crashed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert shutdown_module._signal_name(999) == "999"


# ─── the coordinator's in-flight accounting ────────────────────────────────────


def test_submissions_are_refused_once_shutdown_was_requested() -> None:
    """The gate and the registration are one synchronous step.

    An ``await`` between the check and the counter update would let a submission
    pass the gate and then be counted after the drain already decided there was
    nothing in flight.
    """
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    assert coordinator.begin_submission() is True
    assert coordinator.inflight == 1

    coordinator.request("SIGTERM")
    assert coordinator.begin_submission() is False
    assert coordinator.inflight == 1

    coordinator.end_submission()
    assert coordinator.inflight == 0
    assert coordinator.begin_submission() is False, "still refused after shutdown"


def test_wait_idle_returns_immediately_when_nothing_is_in_flight() -> None:
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        return await coordinator.wait_idle(timeout=0.1)

    assert asyncio.run(_probe()) is True


def test_wait_idle_waits_for_the_submission_and_then_returns_true() -> None:
    async def _probe() -> tuple[bool, str]:
        coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
        coordinator.bind(asyncio.get_running_loop())
        coordinator.begin_submission()

        async def _finish_later() -> None:
            await asyncio.sleep(0.05)
            coordinator.end_submission()

        task = asyncio.create_task(_finish_later())
        drained = await coordinator.wait_idle(timeout=5)
        await task
        return drained, "done"

    assert asyncio.run(_probe()) == (True, "done")


def test_wait_idle_reports_a_timeout_instead_of_waiting_forever() -> None:
    """A stuck submission must not hang the daemon; the drain has to fail loudly."""

    async def _probe() -> bool:
        coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
        coordinator.bind(asyncio.get_running_loop())
        coordinator.begin_submission()
        return await coordinator.wait_idle(timeout=0.05)

    assert asyncio.run(_probe()) is False
    assert ShutdownCoordinator().inflight == 0


def test_bind_gives_a_new_run_a_clean_slate() -> None:
    """``run_daemon`` marks the coordinator requested on every exit path.

    A second run in the same process must not inherit the first one's stop flag,
    or it would refuse every submission it is asked to make.
    """

    async def _probe() -> bool:
        coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
        coordinator.bind(asyncio.get_running_loop())
        coordinator.begin_submission()
        coordinator.request("run_daemon_exit")
        coordinator.bind(asyncio.get_running_loop())
        return coordinator.requested

    assert asyncio.run(_probe()) is False


def test_bind_clears_the_in_flight_count_a_timed_out_drain_left_behind() -> None:
    """A new run must not inherit the previous one's abandoned submissions.

    A drain that timed out leaves work counted that never got its
    ``end_submission``: the submission was abandoned together with the task that
    held it. The coordinator is process-wide, so the next run would start with
    that count on the ledger, wait the whole drain for a submission nobody is
    running, and report ``EXIT_CLEANUP_TIMEOUT`` for a shutdown that had nothing
    to reconcile - a ``1`` the operator reads as "a broker outcome is unknown".
    """

    async def _probe() -> tuple[int, bool]:
        coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
        coordinator.bind(asyncio.get_running_loop())
        coordinator.begin_submission()  # abandoned with its task by a timed-out drain
        coordinator.request("run_daemon_exit")
        # The next run in this process binds the same coordinator.
        coordinator.bind(asyncio.get_running_loop())
        drained = await coordinator.wait_idle(timeout=0.05)
        return coordinator.inflight, drained

    assert asyncio.run(_probe()) == (0, True)


def test_requested_on_only_counts_the_run_bound_to_this_loop() -> None:
    """The coordinator outlives its run; a stale flag must not stop a new loop.

    ``requested`` stays set after the daemon exits - it is only cleared by the
    next ``bind`` - and the coordinator is process-wide. A caller on a
    different (newer) loop, like a ``sync_deployments_loop`` driven directly
    in a test, must not read a finished run's flag as its own stop.
    """
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)

    async def _first_run() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        coordinator.request("run_daemon_exit")
        return coordinator.requested_on(asyncio.get_running_loop())

    assert asyncio.run(_first_run()) is True
    # The run is over: the flag stays set until the next ``bind``, but it
    # belongs to the closed loop - a caller on a new loop must not read it.
    assert coordinator.requested is True

    async def _second_run() -> bool:
        return coordinator.requested_on(asyncio.get_running_loop())

    assert asyncio.run(_second_run()) is False


def test_submit_order_with_risk_counts_itself_in_flight(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A submission nobody registered is one the drain does not wait for.

    ``submit_order_with_risk`` is the one place a caller outside the signal path
    sends an order (the smoke script, and any future in-daemon caller). If it
    left the ledger to its caller, that caller could submit an order that no
    drain waits for: it would be cancelled under the broker request and the
    daemon could never say whether the order reached the broker. The broker call
    itself observes the count, which is the only way to prove the registration
    covers the request and not just the preparation.
    """
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    current_runtime().active_shutdown = coordinator
    adapter = _GateAdapter()
    seen: list[int] = []
    real_submit = adapter.submit_order

    async def _observing_submit(signal: Any, *, qty: float | None = None) -> str:
        seen.append(coordinator.inflight)
        return await real_submit(signal, qty=qty)

    adapter.submit_order = _observing_submit  # type: ignore[method-assign]

    async def _probe() -> tuple[int, int, int]:
        coordinator.bind(asyncio.get_running_loop())
        live_signal = daemon.trade_signal_to_live_signal(_trade_signal(), deployment)
        submission = asyncio.create_task(
            daemon.submit_order_with_risk(
                adapter,  # type: ignore[arg-type]
                deployment,
                live_signal,
                account_balance=100_000.0,
            )
        )
        # The broker call is held open (like a real one in flight at a signal).
        await asyncio.wait_for(adapter.entered.wait(), timeout=10)
        counted_during = coordinator.inflight
        adapter.release.set()
        await asyncio.wait_for(submission, timeout=10)
        return adapter.submit_calls, counted_during, coordinator.inflight

    calls, counted_during, inflight_after = asyncio.run(_probe())

    assert calls == 1, "the order must still reach the broker"
    assert seen == [1], "the broker request must be counted in flight while it runs"
    assert counted_during == 1, "the drain must see it while the broker has not answered"
    assert inflight_after == 0, "the ledger must be clear once the broker answered"


def test_submit_order_with_risk_is_refused_on_shutdown(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the stop flag is set, the helper must refuse, not send.

    Refused rather than sent: an order sent after the flag would go out through
    the connections the shutdown is tearing down, and - before this gate existed
    in the helper - outside the ledger that the drain waits for, so its broker
    outcome could never be reported.
    """
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    current_runtime().active_shutdown = coordinator
    adapter = _GateAdapter()
    live_signal = daemon.trade_signal_to_live_signal(_trade_signal(), deployment)
    coordinator.request("SIGTERM")

    with pytest.raises(SubmissionRefusedError, match="shutting down"):
        asyncio.run(
            daemon.submit_order_with_risk(
                adapter,  # type: ignore[arg-type]
                deployment,
                live_signal,
                account_balance=100_000.0,
            )
        )

    assert adapter.submit_calls == 0, "nothing may reach the broker"
    assert adapter.writes == []
    assert coordinator.inflight == 0, "a refusal must not be left counted in flight"


def test_pending_submission_wakes_the_drain_through_wait() -> None:
    """The drain ends on the submission that finishes LAST, and only through the idle event.

    A drain that is still waiting when one of two submissions ends must not
    report idle (the other order is still on its way to the broker), and it must
    return before its own timeout once the last one ends - which can only happen
    because ``end_submission`` wakes it; the timeout would have returned False.
    """

    async def _probe() -> tuple[bool, bool]:
        coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
        coordinator.bind(asyncio.get_running_loop())
        coordinator.begin_submission()
        coordinator.begin_submission()

        # One of the two submissions ends: the drain must stay open.
        coordinator.end_submission()
        drained_early = await coordinator.wait_idle(timeout=0.1)

        # The last one ends while a drain is already blocked on the event.
        async def _finish_later() -> None:
            await asyncio.sleep(0.05)
            coordinator.end_submission()

        finisher = asyncio.create_task(_finish_later())
        drain = asyncio.create_task(coordinator.wait_idle(timeout=1.0))
        assert not drain.done(), "the drain must block while a submission is in flight"
        drained = await asyncio.wait_for(drain, timeout=5)
        await finisher
        return drained_early, drained

    drained_early, drained = asyncio.run(_probe())
    assert drained_early is False, "one submission still in flight must not end the drain"
    assert drained is True, "the last submission must wake the waiting drain"


# ─── the Twisted reactor release (cTrader threads) ──────────────────────────────


def test_release_stops_the_reactor_thread_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: list[str] = []

    class _Reactor:
        threadpool = object()

        @staticmethod
        def _stopThreadPool() -> None:
            stopped.append("stopped")

    class _ReactorModule:
        reactor = _Reactor()

        @staticmethod
        def __getattr__(name: str) -> Any:  # pragma: no cover - defensive
            raise AttributeError(name)

    monkeypatch.setitem(sys.modules, "twisted.internet.reactor", _ReactorModule)
    monkeypatch.setitem(sys.modules, "twisted.internet", _ReactorModule)
    release_twisted_reactor_threads()
    assert stopped == ["stopped"]


def test_release_warns_when_the_reactor_has_a_pool_but_no_stop_handler(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A Twisted private-API change must be loud, not a silent exit hang."""

    class _ReactorModule:
        class reactor:  # noqa: N801 - mirrors twisted's own lowercase name
            threadpool = object()

    monkeypatch.setitem(sys.modules, "twisted.internet.reactor", _ReactorModule)
    monkeypatch.setitem(sys.modules, "twisted.internet", _ReactorModule)
    with caplog.at_level("WARNING"):
        release_twisted_reactor_threads()
    assert any("no _stopThreadPool handler" in r.getMessage() for r in caplog.records)


def test_release_is_a_noop_without_the_reactor_or_its_thread_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never installed, or no thread pool to stop: both must be silent no-ops.

    Importing twisted is not free, and an exception here would abort the cleanup
    that still has connections to close.
    """
    monkeypatch.delitem(sys.modules, "twisted.internet.reactor", raising=False)
    release_twisted_reactor_threads()

    class _ReactorModule:
        class reactor:  # noqa: N801 - mirrors twisted's own lowercase name
            threadpool = None

            @staticmethod
            def _stopThreadPool() -> None:  # pragma: no cover - must not be called
                raise AssertionError("no thread pool to stop")

    monkeypatch.setitem(sys.modules, "twisted.internet.reactor", _ReactorModule)
    monkeypatch.setitem(sys.modules, "twisted.internet", _ReactorModule)
    release_twisted_reactor_threads()


# ─── the bounded reactor release: the last cleanup phase ────────────────────────


def test_the_bounded_reactor_release_runs_the_release_and_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bounded form still releases the pool - it only adds a deadline."""
    released: list[str] = []
    monkeypatch.setattr(
        shutdown_module, "release_twisted_reactor_threads", lambda: released.append("released")
    )

    asyncio.run(release_twisted_reactor_threads_bounded(1.0))

    assert released == ["released"]


def test_the_bounded_reactor_release_stops_waiting_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release that joins a stuck worker must not be waited out.

    Twisted's pool join is what blocks, so the bounded form raises at the
    deadline instead: the caller then reports the phase as failed and the daemon
    still reaches its exit code.
    """
    entered = threading.Event()
    leave = threading.Event()

    def _hang() -> None:
        entered.set()
        leave.wait(timeout=30)

    monkeypatch.setattr(shutdown_module, "release_twisted_reactor_threads", _hang)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(release_twisted_reactor_threads_bounded(0.05))
    elapsed = time.monotonic() - started
    leave.set()

    assert entered.is_set(), "the release must really have started"
    assert elapsed < 5.0, f"the deadline, not the join, decides how long it waits: {elapsed}"


def test_the_bounded_reactor_release_surfaces_a_failed_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release that blew up is a failed phase, not a silent success."""

    def _boom() -> None:
        raise RuntimeError("reactor pool went away")

    monkeypatch.setattr(shutdown_module, "release_twisted_reactor_threads", _boom)

    with pytest.raises(RuntimeError, match="reactor pool went away"):
        asyncio.run(release_twisted_reactor_threads_bounded(1.0))


# ─── the daemon: shutdown drains, then closes its own connections ───────────────


def test_idle_daemon_stops_after_the_signal_and_exits_zero(isolated_db_sandbox: Any) -> None:
    """The loops stop on the flag; no new cycle starts after the request."""
    _database, _, _ = isolated_db_sandbox
    _db_core.init_db()
    coordinator = current_runtime().shutdown
    seen: dict[str, Any] = {}

    async def _probe() -> int:
        task = asyncio.get_running_loop().create_task(
            daemon.run_daemon(
                accounts_env=ACCOUNTS_ENV,
                install_signal_handlers=False,
                drain_timeout_seconds=1.0,
                cleanup_timeout_seconds=1.0,
            )
        )
        await asyncio.sleep(0.3)
        assert not task.done(), "daemon must keep running until it is told to stop"
        coordinator.request("SIGTERM")
        code = await asyncio.wait_for(task, timeout=30)
        seen["loops"] = [
            t.get_name()
            for t in asyncio.all_tasks()
            if t.get_name() in {"deployment-sync-loop", "service-sync-loop", "balance-poller"}
        ]
        return code

    assert asyncio.run(_probe()) == EXIT_OK
    assert seen["loops"] == [], "no loop may outlive the daemon (it would start a new cycle)"
    # The gate closed behind the run: nothing may start an order any more.
    assert daemon._begin_submission() is False
    assert current_runtime().shutdown.requested is True


def test_gate_follows_an_injected_coordinator(isolated_db_sandbox: Any) -> None:
    """Regression: the submission gate and the drain must share one coordinator.

    ``run_daemon(shutdown=...)`` drains on the injected coordinator. If the order
    path counted submissions on the module-level one instead, the drain would see
    nothing in flight and cancel an order that was half-way to the broker.
    """
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    adapter = _GateAdapter()

    async def _probe() -> int:
        task = asyncio.get_running_loop().create_task(_run_daemon(coordinator))
        await asyncio.sleep(0.2)
        submission = asyncio.create_task(_submit(adapter, deployment))
        await asyncio.wait_for(adapter.entered.wait(), timeout=10)
        assert coordinator.inflight == 1
        coordinator.request("SIGTERM")
        await asyncio.sleep(0.3)
        assert not task.done(), "daemon exited while an order submission was in flight"
        assert not adapter.cancelled
        adapter.release.set()
        code = await asyncio.wait_for(task, timeout=30)
        await asyncio.wait_for(submission, timeout=10)
        return code

    code = asyncio.run(_probe())
    assert code == EXIT_OK
    assert adapter.cancelled is False
    # Not interrupted midway: both persistence steps happened.
    assert adapter.writes == ["broker-accepted", "recorded"]


def test_the_drain_runs_before_the_listener_tasks_are_cancelled(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain must cover the submission a *listener task* owns.

    Order submissions are owned by the listener task that dispatches the
    signal, not by whoever asked for the shutdown. If the cleanup cancelled the
    listeners before draining, that submission would be cancelled mid-request:
    the daemon would never learn whether the order reached the broker. The
    listener may only be cancelled once its submission has finished.
    """
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    # The order path counts on the coordinator this shutdown drains on.
    current_runtime().active_shutdown = coordinator
    adapter = _GateAdapter()
    events: list[str] = []

    async def _listener() -> None:
        try:
            await _submit(adapter, deployment)
            events.append("submitted")
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        listener = asyncio.create_task(_listener())
        await asyncio.wait_for(adapter.entered.wait(), timeout=10)
        assert coordinator.inflight == 1
        # The stop flag lands while the listener's order is half-way to the broker.
        coordinator.request("SIGTERM")
        cleanup = asyncio.create_task(
            supervisor.shutdown_cleanup(
                loop_tasks=(),
                active_listener_tasks={ACCOUNT_ID: listener},
                active_adapters={ACCOUNT_ID: adapter},
                scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
                shutdown=coordinator,
                drain_timeout=5.0,
                cleanup_timeout=5.0,
            )
        )
        await asyncio.sleep(0.05)
        assert not cleanup.done(), "the clean-up must wait for the listener's submission"
        assert not listener.done(), "the listener may not be cancelled mid-submission"
        adapter.release.set()
        ok = await asyncio.wait_for(cleanup, timeout=30)
        await asyncio.gather(listener, return_exceptions=True)
        return ok

    assert asyncio.run(_probe()) is True
    # Not interrupted midway: both persistence steps happened.
    assert adapter.writes == ["broker-accepted", "recorded"]
    assert adapter.cancelled is False
    assert events == ["submitted", "cancelled"], "drained first, cancelled after"


def test_no_new_submission_starts_after_the_stop_flag(
    isolated_db_sandbox: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A signal arriving once shutdown was requested never reaches the broker."""
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    adapter = _GateAdapter()

    async def _probe() -> int:
        task = asyncio.get_running_loop().create_task(_run_daemon(coordinator))
        await asyncio.sleep(0.2)
        coordinator.request("SIGTERM")
        await _submit(adapter, deployment)
        return await asyncio.wait_for(task, timeout=30)

    with caplog.at_level("WARNING"):
        code = asyncio.run(_probe())
    assert code == EXIT_OK
    assert adapter.submit_calls == 0
    assert adapter.writes == []
    assert list_live_deployment_submission_claims(DEPLOYMENT_ID) == []
    assert any("daemon is shutting down" in r.getMessage() for r in caplog.records)


# ─── the kill-switch sweep is broker work too (#300 on the shutdown ledger) ────


def test_a_kill_switch_sweep_in_flight_is_drained_not_cancelled(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flatten already at the broker when the stop flag lands must finish.

    The kill switch's cancel/flatten/orphan sweep is the same broker mutation
    class as a STOPPED enforcement: cancelling it mid-request leaves the
    broker outcome unknown. It registers on the shutdown ledger, so the drain
    waits for it exactly like an order submission.
    """
    _database, _, _ = isolated_db_sandbox
    _db_core.init_db()
    coordinator = _new_coordinator()
    current_runtime().active_shutdown = coordinator
    adapter = _KillSwitchSweepAdapter(hold_flatten=True)
    state = KillSwitchState(
        halts={ACCOUNT_ID: KillSwitchMode.FLATTEN}, readable=True
    )

    async def _probe() -> tuple[bool, Any]:
        coordinator.bind(asyncio.get_running_loop())
        sweep = asyncio.create_task(
            enforce_live_kill_switch(
                {ACCOUNT_ID: adapter},
                [ACCOUNT_ID],
                state=state,
                mutation_gate=daemon._broker_mutation,
            )
        )
        await asyncio.wait_for(adapter.flatten_entered.wait(), timeout=10)
        assert coordinator.inflight == 1, "the sweep must be on the drain's ledger"
        # The stop flag lands while the flatten is half-way to the broker.
        coordinator.request("SIGTERM")
        cleanup = asyncio.create_task(
            supervisor.shutdown_cleanup(
                loop_tasks=(),
                active_listener_tasks={},
                active_adapters={ACCOUNT_ID: adapter},
                scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
                shutdown=coordinator,
                drain_timeout=5.0,
                cleanup_timeout=5.0,
            )
        )
        await asyncio.sleep(0.05)
        assert not cleanup.done(), "the clean-up must wait for the in-flight sweep"
        adapter.release_flatten.set()
        ok = await asyncio.wait_for(cleanup, timeout=30)
        report = await asyncio.wait_for(sweep, timeout=10)
        return ok, report

    ok, report = asyncio.run(_probe())
    assert ok is True
    # Not interrupted midway: the whole control-plane sequence ran to the end.
    assert adapter.sweep_calls == [
        "cancel_open_orders",
        "close_all_positions",
        "cancel_orphaned_protections",
    ]
    assert report.swept == (ACCOUNT_ID,)
    assert coordinator.inflight == 0


def test_no_kill_switch_sweep_starts_after_the_stop_flag(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A sweep that has not started when shutdown was requested never starts.

    The halt is not lost by the refusal: the sweep ledger is only written on a
    completed sweep, so the account stays due and the next daemon start (or
    the next readable tick, were there one) retries it.
    """
    coordinator = _new_coordinator()
    current_runtime().active_shutdown = coordinator
    adapter = _KillSwitchSweepAdapter()
    state = KillSwitchState(
        halts={ACCOUNT_ID: KillSwitchMode.FLATTEN}, readable=True
    )

    async def _probe() -> Any:
        coordinator.bind(asyncio.get_running_loop())
        coordinator.request("SIGTERM")
        with caplog.at_level("WARNING"):
            return await enforce_live_kill_switch(
                {ACCOUNT_ID: adapter},
                [ACCOUNT_ID],
                state=state,
                mutation_gate=daemon._broker_mutation,
            )

    report = asyncio.run(_probe())
    assert adapter.sweep_calls == [], "no broker mutation may start after the flag"
    assert adapter.mutation_calls == []
    assert report.swept == ()
    assert report.unmet == (ACCOUNT_ID,), "the refused sweep stays due for a retry"
    assert coordinator.inflight == 0


def test_the_sync_loop_starts_no_new_work_once_shutdown_is_requested(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """During the drain the sync loop must not start what shutdown is stopping.

    Its tick used to keep running through the whole drain: it could connect a
    new adapter, start a listener or Discord task, and begin an enforcement
    sweep the mutation gate would only refuse a moment later. Once the stop
    flag is set for this loop the iteration does nothing but sleep - the
    cleanup phases own every adapter and task from there.
    """
    _database, _, _ = isolated_db_sandbox
    _db_core.init_db()
    coordinator = _new_coordinator()
    current_runtime().active_shutdown = coordinator
    calls: list[str] = []

    async def _spy_connect(*args: Any, **kwargs: Any) -> None:
        calls.append("connect")

    async def _spy_enforce(*args: Any, **kwargs: Any) -> None:
        calls.append("enforce_stopped")

    async def _spy_kill_switch(*args: Any, **kwargs: Any) -> Any:
        calls.append("enforce_kill_switch")
        return None

    async def _spy_listener(*args: Any, **kwargs: Any) -> None:
        calls.append("listener")
        await asyncio.sleep(3600)

    monkeypatch.setattr(daemon, "_connect_active_accounts", _spy_connect)
    monkeypatch.setattr(daemon, "_enforce_stopped_deployments", _spy_enforce)
    monkeypatch.setattr(daemon, "enforce_live_kill_switch", _spy_kill_switch)
    monkeypatch.setattr(daemon, "_run_adapter", _spy_listener)

    async def _stop_after_iteration(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(daemon.asyncio, "sleep", _stop_after_iteration)

    async def _probe() -> None:
        coordinator.bind(asyncio.get_running_loop())
        coordinator.request("SIGTERM")
        with pytest.raises(asyncio.CancelledError):
            await daemon.sync_deployments_loop(
                {},
                {},
                accounts_env=Path("/nonexistent/accounts.env"),
                interval_seconds=0,
            )

    asyncio.run(_probe())
    assert calls == [], "a requested shutdown must leave the sync loop nothing to start"


def test_a_dropped_exit_is_logged_as_an_error_that_the_position_stays_open(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A dropped *exit* is an error, like every other refused exit (#121).

    The shutdown gate refuses it before anything reaches the broker, so the
    position stays open with nothing sent. That is the same operator-visible
    outcome as the other refused-exit paths, which log at ERROR and say the
    position stays open; a WARNING saying only "nothing was sent" reads like a
    skipped entry.
    """
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    current_runtime().active_shutdown = coordinator
    coordinator.request("SIGTERM")
    adapter = _GateAdapter()
    live_signal = daemon.trade_signal_to_live_signal(_trade_signal(), deployment)

    async def _prepared(*_args: Any, **_kwargs: Any) -> tuple[Any, float]:
        return live_signal, 1.0

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _prepared)

    with caplog.at_level("WARNING"):
        asyncio.run(
            daemon._prepare_claim_and_submit_signal(
                ACCOUNT_ID,
                adapter,  # type: ignore[arg-type]
                deployment,
                _trade_signal(),
                live_signal,
                is_exit=True,
            )
        )

    assert adapter.submit_calls == 0, "the gate must refuse before the broker call"
    refused = [r for r in caplog.records if "position stays open" in r.getMessage()]
    assert refused, "an operator scanning for refused exits must see the dropped exit"
    assert refused[0].levelname == "ERROR"
    assert (getattr(refused[0], "data", None) or {}).get("is_exit") is True


class _HangingDisconnectAdapter(_GateAdapter):
    """An adapter whose broker session will not close."""

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        await asyncio.Event().wait()


class _FailingDisconnectAdapter(_GateAdapter):
    """An adapter whose disconnect raises."""

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        raise RuntimeError("socket already gone")


def test_one_hung_adapter_disconnect_does_not_leave_the_others_connected() -> None:
    """The adapter phase disconnects every session concurrently, under one deadline.

    Disconnecting one account after another spent the whole phase budget on the
    first slow session, leaving the remaining accounts connected - and a timeout
    also skipped ``active_adapters.clear()``, so the caller still believed they
    were live.
    """
    coordinator = _new_coordinator()
    hung = _HangingDisconnectAdapter()
    healthy = _GateAdapter()

    async def _probe() -> tuple[bool, dict[str, Any]]:
        coordinator.bind(asyncio.get_running_loop())
        active: dict[str, Any] = {"acc-hung": hung, "acc-ok": healthy}
        ok = await supervisor.shutdown_cleanup(
            loop_tasks=(),
            active_listener_tasks={},
            active_adapters=active,
            scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=1.0,
            cleanup_timeout=0.1,
        )
        return ok, active

    ok, active = asyncio.run(_probe())

    assert healthy.disconnect_calls == 1, "one slow session must not leave the rest connected"
    assert active == {}, "a timed-out phase must not leave the adapters listed as live"
    assert ok is False, "a phase that did not finish is not a clean shutdown"


def test_a_failed_adapter_disconnect_is_a_failed_phase() -> None:
    """A session that did not close must not be reported as a clean stop."""
    coordinator = _new_coordinator()
    adapter = _FailingDisconnectAdapter()

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        return await supervisor.shutdown_cleanup(
            loop_tasks=(),
            active_listener_tasks={},
            active_adapters={"acc-1": adapter},
            scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=1.0,
            cleanup_timeout=1.0,
        )

    assert asyncio.run(_probe()) is False
    assert adapter.disconnect_calls == 1


def test_cleanup_closes_connections_and_never_touches_broker_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """State is closed in order: listeners cancelled, scheduler stopped, adapters disconnected."""
    coordinator = _new_coordinator()
    adapter = _GateAdapter()
    scheduler = _RecordingScheduler()
    listener_cancelled: list[bool] = []

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())

        async def _listener() -> None:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                listener_cancelled.append(True)
                raise

        listener = asyncio.create_task(_listener())
        await asyncio.sleep(0)
        active_adapters: dict[str, Any] = {ACCOUNT_ID: adapter}
        ok = await supervisor.shutdown_cleanup(
            loop_tasks=(),
            active_listener_tasks={ACCOUNT_ID: listener},
            active_adapters=active_adapters,
            scheduler=scheduler,  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=1.0,
            cleanup_timeout=1.0,
        )
        assert active_adapters == {}
        return ok

    assert asyncio.run(_probe()) is True
    assert listener_cancelled == [True]
    assert scheduler.stopped == 1
    assert adapter.disconnect_calls == 1
    assert adapter.mutation_calls == []
    # Only a release that was abandoned is recorded: a clean one leaves the
    # interpreter's normal exit path alone.
    assert coordinator.reactor_release_abandoned is False


def test_a_failed_cleanup_phase_logs_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _boom() -> None:
        raise RuntimeError("scheduler exploded")

    async def _probe() -> bool:
        return await supervisor.bounded_phase(_boom(), timeout=1.0, phase="stop_scheduler")

    with caplog.at_level("ERROR"):
        assert asyncio.run(_probe()) is False
    failed = [r for r in caplog.records if r.getMessage() == "Shutdown phase failed"]
    assert failed, "the failed phase must be logged"
    assert failed[0].exc_info is not None, "and with its traceback"


def test_a_timed_out_cleanup_phase_is_reported_false_and_cancelled() -> None:
    cancelled: list[bool] = []

    async def _hang() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def _probe() -> bool:
        return await supervisor.bounded_phase(_hang(), timeout=0.05, phase="stop_scheduler")

    assert asyncio.run(_probe()) is False
    assert cancelled == [True]


def test_cleanup_reports_a_phase_that_fails_but_still_runs_the_rest() -> None:
    coordinator = _new_coordinator()
    adapter = _GateAdapter()

    class _BrokenScheduler:
        async def stop(self) -> None:
            raise RuntimeError("scheduler exploded")

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        return await supervisor.shutdown_cleanup(
            loop_tasks=(),
            active_listener_tasks={},
            active_adapters={ACCOUNT_ID: adapter},
            scheduler=_BrokenScheduler(),  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=1.0,
            cleanup_timeout=1.0,
        )

    assert asyncio.run(_probe()) is False
    assert adapter.disconnect_calls == 1, "a failed phase must not skip closing connections"


def test_a_drain_that_times_out_exits_non_zero_and_keeps_the_lease(
    isolated_db_sandbox: Any,
) -> None:
    """A submission that never completes cannot be waited on forever.

    The exit code says so (systemd/the operator see it), and the submission lease
    stays held: the broker outcome is unknown, and releasing it would let the next
    signal duplicate the order.
    """
    database, _, _ = isolated_db_sandbox
    deployment = _seed_deployment(database)
    coordinator = _new_coordinator()
    adapter = _GateAdapter(hold_forever=True)

    async def _probe() -> int:
        task = asyncio.get_running_loop().create_task(
            _run_daemon(coordinator, drain_timeout_seconds=0.3)
        )
        await asyncio.sleep(0.2)
        stuck = asyncio.create_task(_submit(adapter, deployment))
        await asyncio.wait_for(adapter.entered.wait(), timeout=10)
        coordinator.request("SIGTERM")
        code = await asyncio.wait_for(task, timeout=30)
        # In production the listener task owning this submission is cancelled by
        # the cleanup; here the test owns it.
        stuck.cancel()
        await asyncio.gather(stuck, return_exceptions=True)
        return code

    assert asyncio.run(_probe()) == EXIT_CLEANUP_TIMEOUT
    assert list_live_deployment_submission_claims(DEPLOYMENT_ID) != []
    assert adapter.mutation_calls == []


def test_process_wide_gate_is_restored_after_each_run(isolated_db_sandbox: Any) -> None:
    """A later run with the default coordinator must not inherit an injected one."""
    _database, _, _ = isolated_db_sandbox
    _db_core.init_db()
    coordinator = _new_coordinator()

    async def _probe() -> None:
        task = asyncio.get_running_loop().create_task(_run_daemon(coordinator))
        await asyncio.sleep(0.2)
        assert current_runtime().active_shutdown is coordinator
        coordinator.request("SIGTERM")
        await asyncio.wait_for(task, timeout=30)

    asyncio.run(_probe())
    assert current_runtime().active_shutdown is current_runtime().shutdown


@needs_real_signals
def test_real_sigterm_to_a_daemon_process_exits_cleanly(tmp_path: Path) -> None:
    """End to end through ``main()``: handler install, wake-up, exit code, logs."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    env = sandboxed_env(
        DATA_DIR=str(data_dir),
        LOG_DIR=str(tmp_path / "logs"),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "live_runner.daemon"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    lines: queue.Queue[str] = queue.Queue()
    reader = threading.Thread(
        target=lambda: [lines.put(line) for line in process.stdout],  # type: ignore[union-attr]
        daemon=True,
    )
    reader.start()
    output: list[str] = []
    try:
        deadline = time.monotonic() + 60
        started = False
        while time.monotonic() < deadline and not started:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                assert process.poll() is None, "daemon exited early: " + "".join(output)[-2000:]
                continue
            output.append(line)
            started = "Starting live daemon" in line
        assert started, "daemon never logged its startup: " + "".join(output)[-2000:]
        time.sleep(1.0)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)
    finally:
        if process.poll() is None:  # pragma: no cover - only on a failed test
            process.kill()
            process.wait(timeout=30)
        reader.join(timeout=10)
    output.extend(lines.queue)
    text = "".join(output)
    assert process.returncode == EXIT_OK, text[-2000:]
    assert "Live daemon shutting down" in text
    assert "SIGTERM" in text
    assert "Stopping live daemon" in text
    assert "Traceback" not in text


# ─── the exit path: what is left after run_daemon returns ──────────────────────


# A stand-in for the deployment-sync loop that produces exactly the two leftovers
# the exit path has to survive: a broker request already handed to a worker
# thread (one the drain does not cover, because it is not on the in-flight
# ledger) and a loop task that ignores every cancel it is ever given.
_LEFTOVERS_PROGRAM = """
import asyncio
import os
import sys
import time

sys.path.insert(0, os.environ["TP_REPO_ROOT"])

import live_runner.daemon as daemon
import live_runner.daemon_cli as daemon_cli

# Longer than any budget this test could grant it, so a single second spent
# waiting for it is a wait the budget did not allow.
_WORKER_SECONDS = 300.0
_real_run_daemon = daemon.run_daemon


async def _wedged_loop(*_args, **_kwargs):
    # A broker request already sent to the executor. ``asyncio.to_thread``
    # cannot be recalled once it is running and it is not on the shutdown's
    # in-flight ledger, so the drain neither waits for it nor cancels it.
    asyncio.ensure_future(asyncio.to_thread(time.sleep, _WORKER_SECONDS))
    await asyncio.sleep(0)
    print("WEDGED", flush=True)
    while True:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            continue


daemon.sync_deployments_loop = _wedged_loop


async def _fast_daemon(**kwargs):
    # The real 150 s worst case, scaled down: what is under test is the exit path
    # after the last phase, and that is the part that has to hold the budget.
    kwargs.setdefault("drain_timeout_seconds", 0.2)
    kwargs.setdefault("cleanup_timeout_seconds", 0.2)
    kwargs.setdefault("worker_join_timeout_seconds", 0.2)
    return await _real_run_daemon(**kwargs)


daemon.run_daemon = _fast_daemon
print("READY", flush=True)
# The real entry point: ``daemon_cli`` owns the exit codes, including the 4 a
# WorkerJoinTimeout maps to when a broker worker outlives the join budget.
daemon_cli.main([])
"""


def test_the_exit_path_survives_a_task_that_ignores_every_cancel(
    tmp_path: Path,
) -> None:
    """End to end through ``main``: the budget also holds after ``run_daemon``.

    ``asyncio.run`` closes a finished loop with two unbounded steps: it cancels
    every task still on the loop and gathers those cancels with no deadline (a
    loop task that ignores its cancellation holds the gather open forever - the
    ``cancel_loops`` phase already abandoned one after two cancels), and it then
    joins the default executor's ``to_thread`` workers, which a broker request
    the drain could not wait for can hold for as long as that request takes. Both
    were reachable after a normal, reported shutdown, so the daemon spent them
    past the budget the runbook published and past the unit's ``TimeoutStopSec``:
    systemd would report the SIGKILL it sent itself instead of the exit code that
    says a broker outcome was left unknown.

    The shutdown itself reports ``1`` (the loop cancel phase timed out, because
    the wedge ignored it), and the worker join then reports its own verdict:
    the abandoned ``to_thread`` worker is still inside its 300 s broker call
    when the join budget runs out, so ``run_daemon`` raises
    ``WorkerJoinTimeout`` and the CLI exits ``4`` - the code that says a broker
    outcome is unknown. Either way the code has to arrive while the abandoned
    worker is still running: that is the whole difference between a reported
    shutdown and a process the service manager kills.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    env = sandboxed_env(
        DATA_DIR=str(data_dir),
        LOG_DIR=str(tmp_path / "logs"),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        TP_REPO_ROOT=str(Path(__file__).resolve().parents[1]),
    )
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", _LEFTOVERS_PROGRAM],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    lines: queue.Queue[str] = queue.Queue()
    reader = threading.Thread(
        target=lambda: [lines.put(line) for line in process.stdout],  # type: ignore[union-attr]
        daemon=True,
    )
    reader.start()
    output: list[str] = []
    started = time.monotonic()
    try:
        deadline = started + 60
        wedged = False
        while time.monotonic() < deadline and not wedged:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                assert process.poll() is None, (
                    "the daemon exited early: " + "".join(output)[-2000:]
                )
                continue
            output.append(line)
            wedged = "WEDGED" in line
        assert wedged, "the stand-in loop never started: " + "".join(output)[-2000:]
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)
    finally:
        if process.poll() is None:  # pragma: no cover - only on a failed test
            process.kill()
            process.wait(timeout=30)
        reader.join(timeout=10)
    elapsed = time.monotonic() - started
    output.extend(lines.queue)
    text = "".join(output)
    # The whole bounded shutdown, scaled: the drain plus six phases at 0.2 s, with
    # ample slack for process start-up on a loaded machine. The abandoned worker
    # alone would take 300 s and the wedged task hangs forever, so only a bounded
    # exit path can beat this.
    assert elapsed < 20.0, (
        f"the exit code did not arrive within the budget after {elapsed:.2f}s"
    )
    assert process.returncode == EXIT_WORKER_JOIN_TIMEOUT, text[-2000:]


# A stand-in for the deployment-sync loop that produces the one leftover the
# wedged-loop test above cannot see: a broker request already handed to a
# ``to_thread`` worker, from a task that honours its cancellation. Nothing here
# is stubborn, so every deadline the shutdown runs reports success and the exit
# path reports a clean tail - and the worker the request is running on is still
# alive, with 300 s of broker call left.
_COOPERATIVE_WORKER_PROGRAM = """
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.environ["TP_REPO_ROOT"])

import live_runner.daemon as daemon
import live_runner.daemon_cli as daemon_cli

# Longer than any budget this test could grant it, so a single second spent
# waiting for it is a wait the budget did not allow.
_WORKER_SECONDS = 300.0
_marker = Path(os.environ["TP_WORKER_MARKER"])
_real_run_daemon = daemon.run_daemon


def _broker_request():
    # An Alpaca REST call, or a balance poll, that was already in flight. It
    # cannot be recalled once the worker has it: ``asyncio.to_thread`` cancels
    # the await, never the call, and the request is not on the shutdown's
    # in-flight ledger, so the drain neither waits for it nor cancels it.
    time.sleep(_WORKER_SECONDS)
    _marker.write_text("the worker finished", encoding="utf-8")


async def _cooperative_loop(*_args, **_kwargs):
    # One in-flight broker request, awaited cooperatively. Cancelling this task
    # cancels the await - the CancelledError is raised at once and the task ends
    # cancelled - so both the phase that cancels it and the exit path that
    # follows report a clean shutdown. The worker keeps running either way.
    request = asyncio.ensure_future(asyncio.to_thread(_broker_request))
    await asyncio.sleep(0)
    print("REQUESTED", flush=True)
    if os.environ.get("TP_CRASH_AFTER_START") == "1":
        # The same leftovers, reached through a crash instead of a signal: the
        # crash path gets the bounded tail too, and it must not be followed by
        # an interpreter shutdown that joins the worker.
        raise RuntimeError("the stand-in daemon crashed")
    try:
        await request
    except asyncio.CancelledError:
        # The await is recalled; the worker it was waiting on is not.
        raise


daemon.sync_deployments_loop = _cooperative_loop


async def _fast_daemon(**kwargs):
    # The real 150 s worst case, scaled down: what is under test is the exit path
    # after the last phase, and that is the part that has to hold the budget.
    kwargs.setdefault("drain_timeout_seconds", 0.2)
    kwargs.setdefault("cleanup_timeout_seconds", 0.2)
    kwargs.setdefault("worker_join_timeout_seconds", 0.2)
    return await _real_run_daemon(**kwargs)


daemon.run_daemon = _fast_daemon
# The real entry point: ``daemon_cli`` owns the exit codes, including the 4 a
# WorkerJoinTimeout maps to when a broker worker outlives the join budget.
daemon_cli.main([])
"""


class _WorkerLeftBehind(NamedTuple):
    """What the stand-in daemon's process did: code, time, log, worker marker."""

    returncode: int
    elapsed: float
    text: str
    worker_finished: bool


def _run_the_cooperative_worker_program(tmp_path: Path, *, crash: bool) -> _WorkerLeftBehind:
    """Run the stand-in daemon in a subprocess and stop it like an operator would.

    The stand-in leaves exactly one leftover behind: a broker request already
    handed to a ``to_thread`` worker, from a task that honours its cancellation.
    Nothing here is stubborn, so every deadline the shutdown runs reports success
    and the exit path reports a clean tail - and the worker the request is running
    on is still alive, with 300 s of broker call left. ``crash`` reaches the same
    leftovers through a crashed loop task instead of a signal.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    marker = tmp_path / "worker-finished"
    env = sandboxed_env(
        DATA_DIR=str(data_dir),
        LOG_DIR=str(tmp_path / "logs"),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        TP_REPO_ROOT=str(Path(__file__).resolve().parents[1]),
        TP_WORKER_MARKER=str(marker),
        TP_CRASH_AFTER_START="1" if crash else "0",
    )
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", _COOPERATIVE_WORKER_PROGRAM],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    lines: queue.Queue[str] = queue.Queue()
    reader = threading.Thread(
        target=lambda: [lines.put(line) for line in process.stdout],  # type: ignore[union-attr]
        daemon=True,
    )
    reader.start()
    output: list[str] = []
    started = time.monotonic()
    try:
        deadline = started + 60
        requested = False
        while time.monotonic() < deadline and not requested:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                assert process.poll() is None, (
                    "the daemon exited early: " + "".join(output)[-2000:]
                )
                continue
            output.append(line)
            requested = "REQUESTED" in line
        assert requested, "the stand-in loop never started: " + "".join(output)[-2000:]
        if not crash:
            # A crash needs no signal: the loop task raises on its own, and the
            # tail under test is the one that follows it.
            process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)
    finally:
        if process.poll() is None:  # pragma: no cover - only on a failed test
            process.kill()
            process.wait(timeout=30)
        reader.join(timeout=10)
    output.extend(lines.queue)
    return _WorkerLeftBehind(
        returncode=process.returncode,
        elapsed=time.monotonic() - started,
        text="".join(output),
        worker_finished=marker.exists(),
    )


def _assert_the_budget_held(result: _WorkerLeftBehind, *, expected: int) -> None:
    """The exit code has to arrive inside the budget, worker still running.

    The whole bounded shutdown, scaled: the drain plus six phases at 0.2 s, the
    2 s exit path and the bounded flush that now precede it, with ample slack for
    process start-up on a loaded machine. The worker alone would take 300 s, so
    only a tail that does not join it can beat this.
    """
    assert result.elapsed < 20.0, (
        f"the exit code did not arrive within the budget after {result.elapsed:.2f}s"
    )
    assert result.worker_finished is False, (
        "the process waited for the worker: the marker says the broker call "
        "returned before the exit code was reported"
    )
    assert result.returncode == expected, result.text[-2000:]


def test_a_clean_shutdown_does_not_wait_for_the_worker_a_broker_call_left_behind(
    tmp_path: Path,
) -> None:
    """End to end through ``main``: a cooperative task still leaves a worker.

    The exit tail was bounded for a task that *ignores* its cancel; the plain
    case was not. A task awaiting ``asyncio.to_thread`` always honours its
    cancellation, so the cancel phase and ``close_the_loop_bounded`` both report
    a clean tail - and the worker thread the broker request is running on keeps
    running, because no cancel can reach it. ``main`` then left through
    ``sys.exit``, and the interpreter's own teardown joined that worker with no
    deadline (``concurrent.futures.thread._python_exit``): a shutdown that
    reported ``EXIT_OK`` in milliseconds did not produce its exit code for as
    long as the broker call takes, which is past the unit's ``TimeoutStopSec``,
    so systemd reported the SIGKILL it sent itself instead of the verdict.

    The shutdown's own verdict is ``EXIT_OK`` - the drain and every phase really
    did finish - but the worker join that runs before the lock goes gives up on
    the abandoned ``to_thread`` worker when its budget expires, so the process
    exits ``4``: the broker outcome is unknown and needs reconciliation. Either
    code has to arrive while the worker is still running: the marker it writes
    only exists if the process lived long enough for the 300 s call to return.
    """
    _assert_the_budget_held(
        _run_the_cooperative_worker_program(tmp_path, crash=False),
        expected=EXIT_WORKER_JOIN_TIMEOUT,
    )


def test_a_crashed_shutdown_does_not_wait_for_the_worker_left_behind(
    tmp_path: Path,
) -> None:
    """End to end through ``main``: the crash path leaves the worker behind too.

    A crashed daemon re-raised, and the interpreter's teardown then joined the
    same worker with no deadline - so the verdict arrived only when the broker
    call it had already abandoned returned, or not at all inside the unit's
    ``TimeoutStopSec``. The crash still logs its traceback, and the worker join
    that runs before the lock goes gives up on the abandoned ``to_thread``
    worker when its budget expires: ``WorkerJoinTimeout`` is the verdict that
    reaches the CLI, which exits ``4`` - a broker outcome is unknown and needs
    reconciliation. What has to hold the budget here is that neither the crash
    nor the join waits for the 300 s call; the traceback is asserted, because
    the exit that produced the code is the same one that skips the
    interpreter's traceback dump.
    """
    result = _run_the_cooperative_worker_program(tmp_path, crash=True)

    _assert_the_budget_held(result, expected=EXIT_WORKER_JOIN_TIMEOUT)
    assert "Traceback" in result.text, result.text[-2000:]
    assert "the stand-in daemon crashed" in result.text




# ─── exit codes ─────────────────────────────────────────────────────────────────


class _ProcessLeft(Exception):
    """Stand-in for ``os._exit``, which never returns to its caller."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _record_exit(order: list[str]) -> Any:
    """Record the exit code and stop, exactly as ``os._exit`` would."""

    def _exit(code: int) -> None:
        order.append(f"exit:{code}")
        raise _ProcessLeft(code)

    return _exit


def _record_flush(order: list[str]) -> Any:
    """Record a bounded flush in the order it was called in."""

    def _flush(timeout: float) -> bool:
        order.append(f"sentry:{timeout}")
        return True

    return _flush


@pytest.mark.parametrize("code", [EXIT_OK, EXIT_CLEANUP_TIMEOUT])
def test_main_exits_with_the_code_the_daemon_returned(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The shutdown verdict has to survive the last mile to the service manager.

    It arrives through ``os._exit`` on a clean tail too: the interpreter's own
    teardown joins the threads the daemon left alive - an executor worker a
    cooperative cancel did not stop, Twisted's pool workers - and that join has
    no deadline, so a verdict that reached ``sys.exit`` could still be replaced
    by the SIGKILL the unit sends at ``TimeoutStopSec``. The flush that happens
    first is what that exit skips, so it is pinned here in order: the bounded
    Sentry flush (whose own failure still has to be loggable, so it runs while
    the handlers are open), then the logs, then the exit.
    """
    order: list[str] = []

    async def _fake_run_daemon(**_kwargs: Any) -> int:
        return code

    monkeypatch.setattr(daemon, "run_daemon", _fake_run_daemon)
    monkeypatch.setattr(daemon.logging, "shutdown", lambda: order.append("logs"))
    monkeypatch.setattr(daemon, "flush_sentry", _record_flush(order))
    monkeypatch.setattr(daemon.os, "_exit", _record_exit(order))

    with pytest.raises(_ProcessLeft) as excinfo:
        daemon.main()

    assert excinfo.value.code == code
    assert order == [f"sentry:{SENTRY_FLUSH_TIMEOUT_SECONDS}", "logs", f"exit:{code}"]


def test_main_forces_the_exit_when_the_reactor_release_was_abandoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out reactor release must not cost the operator the exit code.

    Twisted's pool workers are non-daemon threads, so the interpreter would join
    them at shutdown with no deadline. The service manager would then SIGKILL the
    daemon at ``TimeoutStopSec`` and the ``1`` that says "a broker outcome needs
    reconciliation" would be lost. The recorded abandonment is what this pins
    next to the exit code the manager sees.
    """
    order: list[str] = []
    abandoned: list[bool] = []

    async def _fake_run_daemon(**_kwargs: Any) -> int:
        current_runtime().shutdown.note_abandoned_reactor_release()
        abandoned.append(current_runtime().shutdown.reactor_release_abandoned)
        return EXIT_CLEANUP_TIMEOUT

    monkeypatch.setattr(daemon, "run_daemon", _fake_run_daemon)
    monkeypatch.setattr(daemon.logging, "shutdown", lambda: order.append("logs"))
    monkeypatch.setattr(daemon, "flush_sentry", _record_flush(order))
    monkeypatch.setattr(daemon.os, "_exit", _record_exit(order))

    with pytest.raises(_ProcessLeft) as excinfo:
        daemon.main()

    assert excinfo.value.code == EXIT_CLEANUP_TIMEOUT
    assert abandoned == [True], "the timed-out release has to be recorded"
    assert order == [f"sentry:{SENTRY_FLUSH_TIMEOUT_SECONDS}", "logs", "exit:1"]


def test_main_logs_the_traceback_and_exits_after_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A crash keeps its traceback, and its exit path is bounded like a signal's.

    ``main`` used to hand the loop to ``asyncio.run`` on every path, crash
    included, so a crashed daemon left whatever was still on the loop for the
    interpreter to wait on with no deadline. It now takes the same bounded tail,
    and because it then leaves through ``os._exit`` - which runs no
    ``sys.excepthook`` - it writes the traceback itself, before the handlers are
    closed, and exits with the interpreter's own crash code.
    """
    order: list[str] = []

    async def _crashed(**_kwargs: Any) -> int:
        raise RuntimeError("the daemon crashed")

    monkeypatch.setattr(daemon, "run_daemon", _crashed)
    monkeypatch.setattr(daemon.logging, "shutdown", lambda: order.append("logs"))
    monkeypatch.setattr(daemon, "flush_sentry", _record_flush(order))
    monkeypatch.setattr(daemon.os, "_exit", _record_exit(order))

    with caplog.at_level("ERROR"):
        with pytest.raises(_ProcessLeft) as excinfo:
            daemon.main()

    crashed = [
        record for record in caplog.records if record.exc_info and record.exc_info[0]
    ]
    assert crashed, "a crashed daemon must write its traceback before it exits"
    assert crashed[0].exc_info is not None
    assert crashed[0].exc_info[0] is RuntimeError
    assert "the daemon crashed" in caplog.text
    # Same exit tail as a signal: the Sentry flush, then the logs, then the
    # exit - with the traceback written before all three, because
    # ``logging.shutdown`` closes the handlers and ``os._exit`` writes nothing
    # at all.
    assert excinfo.value.code == EXIT_CRASH
    assert order == [f"sentry:{SENTRY_FLUSH_TIMEOUT_SECONDS}", "logs", f"exit:{EXIT_CRASH}"]


@pytest.mark.parametrize(
    ("crash", "expected"),
    [
        (RuntimeError("the daemon crashed"), EXIT_CRASH),
        # A Ctrl-C that landed before the shutdown handler was installed is what
        # the interpreter reports as 130 (128+SIGINT); ``main`` produces the
        # number itself now, so it has to produce that one.
        (KeyboardInterrupt(), FORCED_EXIT_CODE),
    ],
)
def test_a_crash_exits_with_the_code_the_interpreter_would_have_used(
    monkeypatch: pytest.MonkeyPatch, crash: BaseException, expected: int
) -> None:
    """Leaving through ``os._exit`` must not change what a crash reports."""
    order: list[str] = []

    async def _crashed(**_kwargs: Any) -> int:
        raise crash

    monkeypatch.setattr(daemon, "run_daemon", _crashed)
    monkeypatch.setattr(daemon.logging, "shutdown", lambda: order.append("logs"))
    monkeypatch.setattr(daemon, "flush_sentry", _record_flush(order))
    monkeypatch.setattr(daemon.os, "_exit", _record_exit(order))

    with pytest.raises(_ProcessLeft) as excinfo:
        daemon.main()

    assert excinfo.value.code == expected
    assert order[-1] == f"exit:{expected}"


def test_leave_the_process_flushes_everything_before_os_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``os._exit`` skips every flush the interpreter would have done.

    The order is the contract: the bounded Sentry flush runs while the log
    handlers are still open (its own failure is a log record), then the
    handlers, then the standard streams - a traceback or print buffered at
    the moment of the exit must reach the operator before the process is
    gone - and only then ``os._exit``.
    """
    order: list[str] = []

    class _Stream:
        def __init__(self, name: str) -> None:
            self._name = name

        def write(self, _text: str) -> int:
            return 0

        def flush(self) -> None:
            order.append(self._name)

    monkeypatch.setattr(daemon, "flush_sentry", _record_flush(order))
    monkeypatch.setattr(daemon.logging, "shutdown", lambda: order.append("logs"))
    monkeypatch.setattr(sys, "stdout", _Stream("stdout"))
    monkeypatch.setattr(sys, "stderr", _Stream("stderr"))
    monkeypatch.setattr(daemon.os, "_exit", _record_exit(order))

    with pytest.raises(_ProcessLeft) as excinfo:
        daemon._leave_the_process(EXIT_OK)

    assert excinfo.value.code == EXIT_OK
    assert order == [
        f"sentry:{SENTRY_FLUSH_TIMEOUT_SECONDS}",
        "logs",
        "stdout",
        "stderr",
        f"exit:{EXIT_OK}",
    ]


def test_shutdown_timeouts_are_bounded_by_default() -> None:
    assert 0 < DEFAULT_DRAIN_TIMEOUT_SECONDS < 300
    assert 0 < DEFAULT_CLEANUP_TIMEOUT_SECONDS < 300


# ─── bounded cleanup: no phase may outlive the documented budget ───────────────


def _timed_out_phases(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Which cleanup phases reported a timeout, as the cleanup logged them."""
    return [
        str((getattr(record, "data", None) or {}).get("phase"))
        for record in caplog.records
        if record.getMessage() == "Shutdown phase timed out"
    ]


def test_a_signal_during_startup_stops_starting_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal during startup must not wait for the startup to finish.

    Service discovery, recovery and the scheduler start run before the loops
    exist, so the shutdown waiter had nothing to wake: the daemon finished an
    unbounded start and only then noticed the flag. The startup now runs
    alongside the waiter and is cancelled by the first signal, so the bounded
    cleanup and the exit code are reached.
    """
    coordinator = _new_coordinator()

    async def _probe() -> tuple[int, float, bool]:
        coordinator.bind(asyncio.get_running_loop())
        entered = asyncio.Event()
        cancelled: list[bool] = []

        async def _hang(_scheduler: Any, *_args: Any, **_kwargs: Any) -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        monkeypatch.setattr(daemon, "_start_daemon_services", _hang)
        task = asyncio.create_task(
            daemon.run_daemon(
                accounts_env=ACCOUNTS_ENV,
                shutdown=coordinator,
                install_signal_handlers=False,
                drain_timeout_seconds=0.5,
                cleanup_timeout_seconds=0.5,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=10)
        started = time.monotonic()
        coordinator.request("SIGTERM")
        code = await asyncio.wait_for(task, timeout=30)
        return code, time.monotonic() - started, bool(cancelled)

    code, elapsed, cancelled = asyncio.run(_probe())

    assert cancelled, "the startup work must be cancelled, not waited out"
    assert elapsed < 5.0, f"the signal, not the startup, decides when it stops: {elapsed}"
    assert code == EXIT_OK, "nothing was in flight, so there is nothing to reconcile"


def test_a_loop_task_that_ignores_its_cancel_cannot_hold_the_shutdown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The loop cancel is bounded, like every other cleanup phase.

    A loop task wedged in a call it cannot be cancelled out of never finishes on
    cancel. Without a deadline the cleanup would wait for it after the drain, the
    daemon would never reach its exit code, and the service manager would kill it
    instead - so the operator loses exactly the signal the bounded shutdown is
    for. The timed-out phase is reported (non-zero exit) and abandoned.
    """
    coordinator = _new_coordinator()
    swallowed: list[int] = []

    async def _wedged_loop() -> None:
        # A loop stuck in something it cannot be cancelled out of: the cancel is
        # only delivered when the coroutine resumes, and this one swallows the
        # first three. The daemon spends its deadline on it below; the rest is
        # this test tearing the fake down again.
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                swallowed.append(len(swallowed) + 1)
                if len(swallowed) <= 3:
                    continue
                raise

    async def _probe() -> tuple[bool, float, bool]:
        coordinator.bind(asyncio.get_running_loop())
        loop_task = asyncio.create_task(_wedged_loop(), name="wedged-loop")
        await asyncio.sleep(0)
        started = time.monotonic()
        ok = await supervisor.shutdown_cleanup(
            loop_tasks=(loop_task,),
            active_listener_tasks={},
            active_adapters={},
            scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=0.05,
            cleanup_timeout=0.05,
        )
        elapsed = time.monotonic() - started
        abandoned = not loop_task.done()
        while not loop_task.done():
            loop_task.cancel()
            await asyncio.sleep(0.01)
        return ok, elapsed, abandoned

    with caplog.at_level("ERROR"):
        ok, elapsed, abandoned = asyncio.run(_probe())

    assert swallowed, "the wedged loop really was cancelled first"
    assert abandoned, "the phase must give up on it, not wait it out"
    assert ok is False, "a timed-out phase is a failed shutdown"
    assert elapsed < 5.0, f"the cleanup must not wait past its deadline: {elapsed}"
    assert _timed_out_phases(caplog) == ["cancel_loops"]


def test_a_cleanup_phase_that_ignores_its_cancel_cannot_hold_the_shutdown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A phase that suppresses the deadline's cancel must still be abandoned.

    ``asyncio.timeout`` can only cancel the coroutine it wraps: a phase that
    swallows that cancellation and keeps working is never timed out, and the
    cleanup - with the exit code - waits past the documented budget. The deadline
    is therefore a bounded wait on the phase's own task, which is abandoned.
    """
    swallowed: list[int] = []

    async def _wedged() -> None:
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                swallowed.append(len(swallowed) + 1)
                if len(swallowed) <= 3:
                    # Keep working past the deadline, like a phase stuck in a
                    # call that cannot be interrupted.
                    await asyncio.sleep(0.3)
                    continue
                raise

    async def _probe() -> tuple[bool, float]:
        started = time.monotonic()
        ok = await supervisor.bounded_phase(_wedged(), timeout=0.05, phase="stop_scheduler")
        return ok, time.monotonic() - started

    with caplog.at_level("ERROR"):
        ok, elapsed = asyncio.run(_probe())

    assert swallowed, "the deadline's cancel was really delivered"
    assert ok is False, "a phase that overran is a failed shutdown"
    assert elapsed < 0.25, f"the deadline, not the phase, decides: {elapsed}"
    assert _timed_out_phases(caplog) == ["stop_scheduler"]


def test_a_listener_that_crashes_while_being_cancelled_fails_the_phase() -> None:
    """A task that ends in an error during teardown must not look like a clean stop.

    The cancel is what ends a listener, so a task that ends with an exception
    instead did not stop the way the shutdown assumes. Retrieving the exception
    (so asyncio does not warn about it) is not enough: the run would still report
    ``EXIT_OK`` and the operator would never look.
    """

    async def _crashing_listener() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise RuntimeError("listener died on the way out") from None

    async def _probe() -> bool:
        task = asyncio.create_task(_crashing_listener())
        await asyncio.sleep(0)
        return await supervisor.bounded_phase(
            supervisor.cancel_and_wait([task], timeout=5.0),
            timeout=5.0,
            phase="cancel_listeners",
        )

    assert asyncio.run(_probe()) is False


def test_a_reactor_release_that_never_returns_cannot_hold_the_shutdown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The reactor release is bounded too - it is the phase that joins workers.

    ``Twisted``'s shutdown never fires in the daemon, so the release joins the
    reactor's workers directly and can block for as long as a stuck broker
    request. An unbounded join would keep the process from ever reporting its
    exit code; the daemon reports the phase, exits non-zero and records that the
    release was abandoned - the pool's workers are not daemon threads, so
    ``main`` then leaves through ``os._exit`` instead of hanging in interpreter
    shutdown.
    """
    entered = threading.Event()
    leave = threading.Event()

    class _ReactorModule:
        class reactor:  # noqa: N801 - mirrors twisted's own lowercase name
            threadpool = object()

            @staticmethod
            def _stopThreadPool() -> None:
                entered.set()
                leave.wait(timeout=30)

    monkeypatch.setitem(sys.modules, "twisted.internet.reactor", _ReactorModule)
    monkeypatch.setitem(sys.modules, "twisted.internet", _ReactorModule)
    coordinator = _new_coordinator()

    async def _probe() -> tuple[bool, float]:
        coordinator.bind(asyncio.get_running_loop())
        started = time.monotonic()
        ok = await supervisor.shutdown_cleanup(
            loop_tasks=(),
            active_listener_tasks={},
            active_adapters={},
            scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=0.05,
            cleanup_timeout=0.05,
        )
        return ok, time.monotonic() - started

    with caplog.at_level("ERROR"):
        ok, elapsed = asyncio.run(_probe())
    leave.set()

    assert entered.is_set(), "the release must really have started"
    assert ok is False
    assert elapsed < 5.0, f"the cleanup must not wait past its deadline: {elapsed}"
    assert _timed_out_phases(caplog) == ["release_reactor"]
    # The pool's workers are non-daemon threads, so an abandoned release can
    # still block interpreter exit; the run records it for main to act on.
    assert coordinator.reactor_release_abandoned is True


def test_close_the_loop_gives_up_on_a_task_that_ignores_every_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Closing the loop is bounded too - that is the point of ``main``'s loop.

    ``asyncio.run`` gathers the cancels of whatever is left with no deadline, so a
    loop task that ignores every cancel keeps the process open forever *after*
    the bounded cleanup reported and abandoned it. ``close_the_loop_bounded`` is
    the step ``main`` runs instead, and it must give up on exactly that task at
    its own deadline rather than waiting it out.
    """
    refused: list[int] = []

    async def _wedged() -> None:
        # A loop stuck in something it cannot be cancelled out of: the cancel is
        # only delivered when the coroutine resumes, and this one swallows the
        # first three. The daemon spends its exit-path budget on it below; the
        # rest is this test tearing the fake down again.
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                refused.append(len(refused) + 1)
                if len(refused) <= 3:
                    continue
                raise

    async def _probe() -> tuple[bool, float, bool]:
        task = asyncio.create_task(_wedged(), name="wedged")
        await asyncio.sleep(0)
        started = time.monotonic()
        ok = await close_the_loop_bounded(0.1)
        elapsed = time.monotonic() - started
        still_running = not task.done()
        while not task.done():
            task.cancel()
            await asyncio.sleep(0.01)
        return ok, elapsed, still_running

    with caplog.at_level("ERROR"):
        ok, elapsed, still_running = asyncio.run(_probe())

    assert refused, "the leftover really was cancelled first"
    assert still_running, "the exit path must give up on it, not wait it out"
    assert ok is False, "a loop that would not come down is not a clean exit path"
    assert elapsed < 5.0, f"the exit path must not wait past its budget: {elapsed}"


# The exit path's own deadline, and that the generated unit's stop timeout still
# covers the whole shutdown window with it included, are pinned against the
# artifacts in ``tests/test_shutdown_budget_contract.py`` (that file's job), so
# the number is not asserted twice here.


def test_the_exit_codes_are_the_values_the_service_manager_sees() -> None:
    """Pin the numbers themselves: they are the whole message an operator gets.

    ``0`` has to mean "nothing to reconcile" and ``1`` "a broker outcome was left
    unknown", so an outcome that reconciles to either of them accidentally - a
    timeout reported as success, for instance - is a money-path defect.
    """
    assert EXIT_OK == 0
    assert EXIT_CLEANUP_TIMEOUT == 1
    assert EXIT_CLEANUP_TIMEOUT != EXIT_OK
    assert FORCED_EXIT_CODE == 130
    # A crash keeps the code the interpreter itself used for the unhandled
    # exception this path replaces, so nothing watching the service manager
    # sees a crash start reporting anything else.
    assert EXIT_CRASH == 1
    assert EXIT_CRASH != EXIT_OK



# ─── the watchdog heartbeat across the shutdown drain (#304) ───────────────────


def _stub_every_daemon_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run ``_run_daemon_locked`` with every supervised loop ending at once."""

    async def _done() -> None:
        return None

    def _loop(*_args: Any, **_kwargs: Any) -> Any:
        return _done()

    class _Scheduler:
        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr(daemon, "_recover_failed_services", lambda *_a, **_k: [])
    monkeypatch.setattr(daemon, "ServiceScheduler", _Scheduler)
    monkeypatch.setattr(daemon, "sync_deployments_loop", _loop)
    monkeypatch.setattr(supervisor, "sync_services_loop", _loop)
    monkeypatch.setattr(
        daemon, "_start_balance_poller", lambda *_a, **_k: asyncio.ensure_future(_done())
    )
    for name in (
        "run_trailing_stops_loop",
        "_backfill_commissions_loop",
        "run_broker_reconciliation_loop",
        "run_internal_strategy_loop",
        "run_protective_stop_maintenance_loop",
    ):
        monkeypatch.setattr(daemon, name, _loop)


def _fast_heartbeat(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Beat every 20 ms instead of the 1 s floor of the configured interval."""
    from functools import partial

    from shared import heartbeat

    monkeypatch.setenv("DAEMON_HEARTBEAT_PATH", str(path))
    monkeypatch.setattr(
        daemon, "run_heartbeat_loop", partial(heartbeat.run_heartbeat_loop, interval=0.02)
    )


def test_the_heartbeat_keeps_beating_through_the_shutdown_drain_and_stops_after_it(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A daemon that is still draining is alive: its beat must not stop with the loops."""
    beat = tmp_path / "daemon.heartbeat"
    _fast_heartbeat(monkeypatch, beat)
    _stub_every_daemon_loop(monkeypatch)
    _db_core.init_db()
    seen: dict[str, Any] = {}
    real_cleanup = daemon.shutdown_cleanup

    async def _slow_drain(**kwargs: Any) -> bool:
        seen["before"] = beat.stat().st_mtime_ns
        await asyncio.sleep(0.3)  # a drain waiting on an in-flight broker call
        seen["during"] = beat.stat().st_mtime_ns
        return await real_cleanup(**kwargs)

    monkeypatch.setattr(daemon, "shutdown_cleanup", _slow_drain)

    async def scenario() -> list[str]:
        code = await _run_daemon(_new_coordinator())
        assert code == EXIT_OK
        return [
            task.get_name()
            for task in asyncio.all_tasks()
            if task.get_name() == "daemon-heartbeat" and not task.done()
        ]

    leftover = asyncio.run(scenario())

    assert seen["during"] != seen["before"], "the beat stopped while the drain was running"
    assert leftover == [], "the heartbeat task outlived the daemon run"
    stopped_at = beat.stat().st_mtime_ns
    time.sleep(0.1)
    assert beat.stat().st_mtime_ns == stopped_at, "the beat continued after the daemon exited"


def test_a_failing_shutdown_cleanup_still_stops_the_heartbeat_task(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fast_heartbeat(monkeypatch, tmp_path / "daemon.heartbeat")
    _stub_every_daemon_loop(monkeypatch)
    _db_core.init_db()

    async def _broken_cleanup(**_kwargs: Any) -> bool:
        raise RuntimeError("cleanup blew up")

    monkeypatch.setattr(daemon, "shutdown_cleanup", _broken_cleanup)

    async def scenario() -> list[str]:
        with pytest.raises(RuntimeError, match="cleanup blew up"):
            await _run_daemon(_new_coordinator())
        return [
            task.get_name()
            for task in asyncio.all_tasks()
            if task.get_name() == "daemon-heartbeat" and not task.done()
        ]

    assert asyncio.run(scenario()) == []


# ─── the loop_tasks roster: every broker mutation sits on the shutdown ledger ───
#
# ``_run_daemon_locked`` builds ``loop_tasks`` from eight loop factories. The
# shutdown drain only knows about broker work that registered on the ledger
# (``ShutdownCoordinator.begin_submission`` via ``daemon._broker_mutation`` or
# the submission chokepoint's ``_begin_submission``): a loop that mutates a
# broker order outside it can be cancelled mid-request and the daemon can
# never say whether the broker applied it. This test runs the real roster
# wiring with every loop stubbed by a recorder and asserts the classification:

#   * loops that take a ``mutation_gate`` must receive ``daemon._broker_mutation``
#     itself, and entering that gate inside the run must move the injected
#     coordinator's in-flight count (the ledger the drain waits on);
#   * ``sync_deployments_loop`` takes no gate parameter - its broker mutations
#     (STOPPED enforcement, the kill-switch sweep, submissions) register on the
#     ledger inside the loop - pinned by source so a refactor cannot drop it
#     silently;
#   * the balance poller takes no gate parameter either, but it is NOT
#     read-only: its tripped-loss-breaker pending-entry cancel is a broker
#     mutation registered on the ledger inside
#     ``_cancel_pending_entries_for_tripped_loss_breakers`` - pinned by
#     source the same way;
#   * the remaining loops are read-only (service sync, commission backfill,
#     broker reconciliation) and must not grow a gate they do not need.


def test_the_loop_roster_puts_every_broker_mutation_on_the_shutdown_ledger(
    isolated_db_sandbox: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import inspect

    heartbeat_file = tmp_path / "daemon.heartbeat"
    monkeypatch.setenv("DAEMON_HEARTBEAT_PATH", str(heartbeat_file))
    _database, _, _ = isolated_db_sandbox
    _db_core.init_db()
    coordinator = _new_coordinator()
    captured: dict[str, dict[str, Any]] = {}
    ledger: dict[str, dict[str, Any]] = {}

    def _recorder(name: str) -> Any:
        def _spy(*args: Any, **kwargs: Any) -> Any:
            captured[name] = dict(kwargs)
            # ``run_trailing_stops_loop`` takes no gate parameter: the daemon
            # hands ``_broker_mutation`` to the ``LiveTrailingStopManager`` it
            # constructs, so the gate under test lives on that first argument.
            gate = kwargs.get("mutation_gate")
            if gate is None and args:
                gate = getattr(args[0], "_mutation_gate", None)

            async def _coro() -> None:
                if gate is None:
                    return
                async with gate() as may_mutate:
                    ledger[name] = {
                        "may_mutate": may_mutate,
                        "inflight": coordinator.inflight,
                    }

            return _coro()

        return _spy

    class _Scheduler:
        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    def _no_thread_call(*_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    def _balance_poller(*_args: Any, **_kwargs: Any) -> Any:
        captured["balance_poller"] = {}

        async def _coro() -> None:
            return None

        return asyncio.ensure_future(_coro())

    monkeypatch.setattr(daemon, "_recover_failed_services", _no_thread_call)
    monkeypatch.setattr(daemon, "ServiceScheduler", _Scheduler)
    monkeypatch.setattr(
        daemon, "sync_deployments_loop", _recorder("sync_deployments_loop")
    )
    monkeypatch.setattr(
        supervisor, "sync_services_loop", _recorder("sync_services_loop")
    )
    monkeypatch.setattr(daemon, "_start_balance_poller", _balance_poller)
    monkeypatch.setattr(
        daemon, "run_trailing_stops_loop", _recorder("run_trailing_stops_loop")
    )
    monkeypatch.setattr(
        daemon, "_backfill_commissions_loop", _recorder("_backfill_commissions_loop")
    )
    monkeypatch.setattr(
        daemon,
        "run_broker_reconciliation_loop",
        _recorder("run_broker_reconciliation_loop"),
    )
    monkeypatch.setattr(
        daemon, "run_internal_strategy_loop", _recorder("run_internal_strategy_loop")
    )
    monkeypatch.setattr(
        daemon,
        "run_protective_stop_maintenance_loop",
        _recorder("run_protective_stop_maintenance_loop"),
    )

    code = asyncio.run(_run_daemon(coordinator))

    assert code == EXIT_OK
    # The watchdog heartbeat (#304) runs alongside the roster, not in it: it is no
    # broker loop (not stubbed, takes no gate), is not supervised like the trading
    # loops, and touches only its own file.
    assert heartbeat_file.is_file(), "the daemon never wrote its heartbeat file"
    assert set(captured) == {
        "sync_deployments_loop",
        "sync_services_loop",
        "balance_poller",
        "run_trailing_stops_loop",
        "_backfill_commissions_loop",
        "run_broker_reconciliation_loop",
        "run_internal_strategy_loop",
        "run_protective_stop_maintenance_loop",
    }

    # Every loop whose work can mutate a broker order was handed the daemon's
    # ledger gate itself - not a look-alike - and the gate really registers on
    # the coordinator this run drains. The trailing loop's gate rides on the
    # ``LiveTrailingStopManager`` it is constructed with, so it is checked
    # through ``ledger`` (the probe entered it) rather than ``captured``.
    for name in (
        "run_trailing_stops_loop",
        "run_internal_strategy_loop",
        "run_protective_stop_maintenance_loop",
    ):
        assert ledger[name]["may_mutate"] is True, name
        assert ledger[name]["inflight"] >= 1, (
            f"{name}: the gate did not register in-flight broker work"
        )
    assert (
        captured["run_internal_strategy_loop"].get("mutation_gate")
        is daemon._broker_mutation
    )
    assert (
        captured["run_protective_stop_maintenance_loop"].get("mutation_gate")
        is daemon._broker_mutation
    )

    # The deployment sync registers inside the loop instead of taking a gate:
    # its STOPPED enforcement and kill-switch sweep must keep routing through
    # ``_broker_mutation``.
    assert "_broker_mutation" in inspect.getsource(daemon.sync_deployments_loop)
    assert "_broker_mutation" in inspect.getsource(daemon._enforce_stopped_deployments)
    assert "mutation_gate" not in captured["sync_deployments_loop"]

    # The balance poller is not read-only either: the only broker mutation on
    # its path is the tripped-loss-breaker pending-entry cancel, which must
    # keep registering on the ledger. Pin both links of that path - the poll
    # reaching the sweep and the sweep sitting under ``_broker_mutation`` -
    # so a refactor cannot silently ungate it the way the roster probe
    # (which only sees a ``mutation_gate`` kwarg) cannot.
    assert "_cancel_pending_entries_for_tripped_loss_breakers" in inspect.getsource(
        daemon._poll_adapter_balance
    )
    assert "_broker_mutation" in inspect.getsource(
        daemon._cancel_pending_entries_for_tripped_loss_breakers
    )
    assert "mutation_gate" not in captured["balance_poller"]

    # Read-only loops take no gate; none of them may grow broker mutations
    # without also joining this roster's gated set above.
    for name in (
        "sync_services_loop",
        "_backfill_commissions_loop",
        "run_broker_reconciliation_loop",
    ):
        assert "mutation_gate" not in captured[name], name


def test_every_runner_cancel_orders_call_sits_on_the_shutdown_ledger() -> None:
    """AST pin (#624): every ``cancel_orders`` broker call in
    ``live_runner/internal_strategy_runner.py`` must run inside the
    shutdown ledger's mutation gate or the submission chokepoint.

    ``sweep_pending_entry_cancels`` counts as a broker call too: it reaches
    ``adapter.cancel_orders`` through ``kill_switch._cancel_pending_symbol_group``
    without a ``cancel_orders`` node of its own in this file, so a new direct
    call outside the gate would slip past a ``cancel_orders``-only scan.

    "Inside the gate" means an ``async with _mutation_gate_or_admit(...)``
    ancestor. The one exception is the ``_cancel`` closure inside
    ``_cancel_pending_refs``: its broker call cannot sit inside the ``with``
    lexically, so the pin instead requires every ``_cancel()`` invocation in
    that function to be either inside the gate or inside the
    ``order_lock_held`` branch — the shape the daemon's submission section
    (already on the ledger via ``_begin_submission``) takes. A new cancel
    path added without one of those wrappers fails here rather than reaching
    the broker mid-drain.

    The scan is lexical, not semantic: gate depth is not reset inside a
    nested ``def``, a call on the gate's refused branch still counts as
    gated, and any callable named ``_cancel`` inside ``_cancel_pending_refs``
    is exempt — it pins source shape, and a deliberately obfuscated bypass
    is out of scope.
    """
    import ast

    import live_runner.internal_strategy_runner as runner_module

    tree = ast.parse(Path(runner_module.__file__).read_text())

    class _Scan(ast.NodeVisitor):
        def __init__(self) -> None:
            self.funcs: list[str] = []
            self.gate_depth = 0
            self.lock_held_depth = 0
            self.cancel_sites: list[dict[str, Any]] = []
            self.sweep_sites: list[dict[str, Any]] = []
            self.closure_calls: list[dict[str, Any]] = []

        @staticmethod
        def _callee_name(func: ast.expr) -> str | None:
            if isinstance(func, ast.Attribute):
                return func.attr
            if isinstance(func, ast.Name):
                return func.id
            return None

        def _context(self, node: ast.AST) -> dict[str, Any]:
            return {
                "funcs": list(self.funcs),
                "gate": self.gate_depth > 0,
                "lock_held": self.lock_held_depth > 0,
                "line": getattr(node, "lineno", -1),
            }

        def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.funcs.append(node.name)
            self.generic_visit(node)
            self.funcs.pop()

        visit_FunctionDef = _visit_func
        visit_AsyncFunctionDef = _visit_func

        def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
            gated = any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "_mutation_gate_or_admit"
                for item in node.items
            )
            if gated:
                self.gate_depth += 1
            self.generic_visit(node)
            if gated:
                self.gate_depth -= 1

        def visit_If(self, node: ast.If) -> None:
            held = (
                isinstance(node.test, ast.Name)
                and node.test.id == "order_lock_held"
            )
            if held:
                self.lock_held_depth += 1
            for stmt in node.body:
                self.visit(stmt)
            if held:
                self.lock_held_depth -= 1
            for stmt in node.orelse:
                self.visit(stmt)

        def visit_Call(self, node: ast.Call) -> None:
            name = self._callee_name(node.func)
            if name == "cancel_orders":
                self.cancel_sites.append(self._context(node))
            elif name == "sweep_pending_entry_cancels":
                self.sweep_sites.append(self._context(node))
            elif name == "_cancel":
                self.closure_calls.append(self._context(node))
            self.generic_visit(node)

    scan = _Scan()
    scan.visit(tree)

    # The pin must actually see the known sites, not pass vacuously.
    enclosing = {site["funcs"][-1] for site in scan.cancel_sites}
    assert {"_cancel_working_entry_orders", "_cancel"} <= enclosing, (
        f"expected cancel_orders sites inside "
        f"_cancel_working_entry_orders and _cancel_pending_refs' _cancel "
        f"closure; found {sorted(enclosing)}"
    )
    # ``sweep_pending_entry_cancels`` sites must sit inside the gate too -
    # the account lock the sweep takes itself is not the shutdown ledger.
    sweep_enclosing = {site["funcs"][-1] for site in scan.sweep_sites}
    assert "_sweep_pending_cancels_on_ledger" in sweep_enclosing, (
        f"expected a sweep_pending_entry_cancels site inside "
        f"_sweep_pending_cancels_on_ledger; found {sorted(sweep_enclosing)}"
    )
    for site in scan.sweep_sites:
        assert site["gate"], (
            f"sweep_pending_entry_cancels at line {site['line']} is outside "
            "the mutation gate"
        )
    for site in scan.cancel_sites:
        if site["gate"]:
            continue
        assert site["funcs"][-2:] == ["_cancel_pending_refs", "_cancel"], (
            f"cancel_orders at line {site['line']} is outside the mutation "
            "gate and outside _cancel_pending_refs' chokepoint path"
        )

    # Every _cancel() invocation in _cancel_pending_refs must be on the
    # ledger: inside the gate, or inside the order_lock_held branch the
    # submission chokepoint already covers.
    invocations = [
        call
        for call in scan.closure_calls
        if call["funcs"] and call["funcs"][-1] == "_cancel_pending_refs"
    ]
    assert invocations, "expected the _cancel() invocations in _cancel_pending_refs"
    for call in invocations:
        assert call["gate"] or call["lock_held"], (
            f"_cancel() at line {call['line']} runs outside both the "
            "mutation gate and the order_lock_held submission-chokepoint "
            "branch"
        )
