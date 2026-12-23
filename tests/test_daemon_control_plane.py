"""Daemon control-plane regressions: STOPPED, claims, PAUSED floor, demo gate.

Every test uses the throwaway SQLite sandbox from ``tests/conftest.py`` and a
fake adapter; no broker, network, service or production database is touched.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

import live_runner.daemon as daemon
import live_runner.daemon_supervisor as supervisor
from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.base_adapter import ControlOutcome, LiveQuote, order_not_submitted
from live_runner.control_state import (
    clear_live_deployment_stopped_enforced,
    list_stopped_enforced_deployment_ids,
)
from live_runner.deployments_store import (
    get_live_deployment,
    list_live_deployment_submission_claims,
    update_live_deployment_status,
)
from live_runner.runtime import current_runtime
from live_runner.shutdown import ShutdownCoordinator
from shared.db import core as _db_core
from shared.models import (
    LiveAccountConfig,
    LiveDeploymentConfig,
    Service,
    ServiceStatus,
    ServiceType,
)
from shared.services_store import update_service_status
from tests.helpers.adapter import FakeLiveAdapter

DEPLOYMENT_ID = "11111111-1111-1111-1111-111111111111"
ACCOUNT_ID = "acc-1"


@dataclass
class _ControlAdapter:
    cancel: ControlOutcome = field(default_factory=ControlOutcome)
    flatten: ControlOutcome = field(default_factory=ControlOutcome)
    orphan: ControlOutcome = field(default_factory=ControlOutcome)
    orphan_error: Exception | None = None
    flatten_error: Exception | None = None
    submit_error: Exception | None = None
    pre_submit_error: Exception | None = None
    demo: bool = True
    supports_cancel_orders: bool = True
    supports_flatten: bool = True
    calls: list[str] = field(default_factory=list)
    submitted: list[tuple[object, float | None]] = field(default_factory=list)
    disconnect_calls: int = 0

    @property
    def is_demo(self) -> bool:
        return self.demo is True

    async def cancel_open_orders(self) -> ControlOutcome:
        self.calls.append("cancel")
        return self.cancel

    async def close_all_positions(self) -> ControlOutcome:
        self.calls.append("flatten")
        if self.flatten_error is not None:
            raise self.flatten_error
        return self.flatten

    async def cancel_orphaned_protections(self) -> ControlOutcome:
        self.calls.append("orphan")
        if self.orphan_error is not None:
            raise self.orphan_error
        return self.orphan

    async def get_balance(self) -> tuple[float, float]:
        return 100_000.0, 100_000.0

    async def get_equity(self) -> float:
        return 100_000.0

    async def get_used_margin(self):
        return 0.0

    async def get_pip_value(self, symbol):
        # #146: a USD-quoted share in a USD account moves 1.0 per 1.0.
        from live_runner.base_adapter import LivePipValue

        return LivePipValue(
            value=1.0, units_per_qty=1.0, conversion_rate=1.0,
            quote_asset="USD", account_asset="USD", source="test",
        )

    async def get_quote(self, symbol: str) -> LiveQuote:
        # #125 entry-deviation gate: a quote at the signal entry passes.
        return LiveQuote(bid=200.0, ask=200.0, timestamp=datetime.now(timezone.utc), source="test")

    async def submit_order(self, signal, *, qty: float | None = None) -> str:
        self.submitted.append((signal, qty))
        if self.pre_submit_error is not None:
            # Mirrors a real adapter: a refusal raised inside the pre-request
            # block is marked, so the caller knows nothing reached the broker.
            with order_not_submitted():
                raise self.pre_submit_error
        if self.submit_error is not None:
            raise self.submit_error
        return "order-1"

    async def disconnect(self) -> None:
        self.disconnect_calls += 1


def _seed(database, *, status: str = "STOPPED", is_demo: bool = True) -> None:
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(
            database.LiveAccountModel(
                id=ACCOUNT_ID,
                broker="ctrader",
                name="demo",
                is_demo=is_demo,
            )
        )
        session.add(
            database.LiveDeploymentModel(
                id=DEPLOYMENT_ID,
                strategy_name="discord::ramjet",
                account_id=ACCOUNT_ID,
                symbols_json=["AAPL"],
                timeframe="1h",
                status=status,
            )
        )
        session.commit()


def _deployment(database) -> LiveDeploymentConfig:
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    return deployment


def _enforce(database, adapter: _ControlAdapter, already: set[str] | None = None) -> set[str]:
    ledger = set() if already is None else set(already)
    asyncio.run(
        daemon._enforce_stopped_deployments(
            [_deployment(database)],
            {ACCOUNT_ID: adapter},
            already_enforced=ledger,
            account_lookup={
                ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")
            },
        )
    )
    return ledger


def test_complete_sweep_marks_the_deployment_enforced(isolated_db_sandbox) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter()

    ledger = _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_ID in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


class _HoldingAdapter(_ControlAdapter):
    """A sweep adapter whose order cancel can be held open mid-request."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def cancel_open_orders(self) -> ControlOutcome:
        self.calls.append("cancel")
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self.cancel


class _RecordingScheduler:
    def __init__(self) -> None:
        self.stopped = 0

    async def stop(self) -> None:
        self.stopped += 1


async def _drain_is_waiting(coordinator: ShutdownCoordinator, cleanup: asyncio.Task[bool]) -> bool:
    """Whether the started drain is now held up by the in-flight broker work.

    The drain is waiting once ``wait_idle`` was entered and has suspended, so this needs no
    grace period: a ``wait_idle`` that does not wait returns in the step that entered it.
    """
    entered = asyncio.Event()
    returned = False
    real_wait_idle = coordinator.wait_idle

    async def _observed(timeout: float) -> bool:
        nonlocal returned
        entered.set()
        try:
            return await real_wait_idle(timeout)
        finally:
            returned = True

    coordinator.wait_idle = _observed  # type: ignore[method-assign]
    entry = asyncio.create_task(entered.wait())
    await asyncio.wait({entry, cleanup}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    entry.cancel()
    return entered.is_set() and not returned and not cleanup.done()


def _drain(
    coordinator: ShutdownCoordinator,
    *,
    loop_tasks: tuple[asyncio.Task[None], ...] = (),
    drain_timeout: float = 5.0,
) -> asyncio.Task[bool]:
    return asyncio.get_running_loop().create_task(
        supervisor.shutdown_cleanup(
            loop_tasks=loop_tasks,
            active_listener_tasks={},
            active_adapters={},
            scheduler=_RecordingScheduler(),  # type: ignore[arg-type]
            shutdown=coordinator,
            drain_timeout=drain_timeout,
            cleanup_timeout=5.0,
        )
    )


def test_a_running_stopped_enforcement_is_drained_not_cancelled(
    isolated_db_sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain must wait for a STOPPED enforcement that is running.

    The whole enforcement is one unit of broker work: the cancel, the flatten
    and the orphaned-protection sweep that follows it. It runs inside the
    deployment sync loop, one of the daemon's loop tasks the shutdown cancels.
    Cancelling it between two calls would leave the account half-enforced (an
    open position after its orders were cancelled, or detached protections
    still resting after the flatten), so it is registered on the shutdown
    ledger as a whole and the drain waits for all of it before any task is
    cancelled.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _HoldingAdapter()
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    current_runtime().active_shutdown = coordinator

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        sweep = asyncio.create_task(
            daemon._enforce_stopped_deployments(
                [_deployment(database)],
                {ACCOUNT_ID: adapter},
                already_enforced=set(),
                account_lookup={ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")},
            )
        )
        await asyncio.wait_for(adapter.entered.wait(), timeout=10)
        assert coordinator.inflight == 1, "the enforcement must be on the drain's ledger"
        coordinator.request("SIGTERM")
        cleanup = _drain(coordinator)
        assert await _drain_is_waiting(coordinator, cleanup), (
            "the drain must wait for the running enforcement"
        )
        adapter.release.set()
        ok = await asyncio.wait_for(cleanup, timeout=30)
        await asyncio.gather(sweep, return_exceptions=True)
        return ok

    assert asyncio.run(_probe()) is True
    # The running cancel was awaited to the end, and the sweeps that follow it
    # ran too: the registration was taken before the signal, so nothing drops
    # them. The deployment is fully enforced and stamped.
    assert adapter.cancelled is False, "the cancel was not cut off mid-request"
    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def test_a_stopped_sweep_is_refused_once_shutdown_was_requested(
    isolated_db_sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A STOPPED sweep must not start once the stop flag is set.

    The money-safety action still has to happen, but not during teardown: the
    deployment stays unenforced, so the next daemon start retries the whole
    sweep instead of leaving a half-done one behind.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter()
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    current_runtime().active_shutdown = coordinator
    coordinator.request("SIGTERM")

    with caplog.at_level("WARNING"):
        asyncio.run(
            daemon._enforce_stopped_deployments(
                [_deployment(database)],
                {ACCOUNT_ID: adapter},
                already_enforced=set(),
                account_lookup={ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")},
            )
        )

    assert adapter.calls == [], "no sweep may start after the stop flag"
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None
    assert any("shutting down" in r.getMessage() for r in caplog.records)


class _HoldingOrphanAdapter(_ControlAdapter):
    """A sweep adapter whose orphaned-protection sweep can be held mid-request."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def cancel_orphaned_protections(self) -> ControlOutcome:
        self.calls.append("orphan")
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self.orphan


class _SignalOnFlattenAdapter(_ControlAdapter):
    """A sweep adapter that receives the shutdown signal while it flattens.

    The signal lands exactly where a real one does: between the order cancel /
    flatten the enforcement already ran and the orphaned-protection sweep that
    follows it, so the sweep is the next thing that would go to the broker.
    """

    def __init__(self, coordinator: ShutdownCoordinator) -> None:
        super().__init__()
        self._coordinator = coordinator

    async def close_all_positions(self) -> ControlOutcome:
        self.calls.append("flatten")
        self._coordinator.request("SIGTERM")
        return self.flatten


def test_the_orphan_sweep_after_the_flatten_is_drained_not_cancelled(
    isolated_db_sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain must wait for the orphaned-protection sweep too.

    The enforcement is one registered unit, and the sweep of the protections
    the flatten detached is its last step. A sweep cancelled mid-request could
    leave a resting protection that still triggers, so the whole enforcement is
    on the shutdown ledger and the drain waits for the sweep like the rest.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _HoldingOrphanAdapter()
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    current_runtime().active_shutdown = coordinator

    async def _probe() -> bool:
        coordinator.bind(asyncio.get_running_loop())
        sweep = asyncio.create_task(
            daemon._enforce_stopped_deployments(
                [_deployment(database)],
                {ACCOUNT_ID: adapter},
                already_enforced=set(),
                account_lookup={ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")},
            )
        )
        await asyncio.wait_for(adapter.entered.wait(), timeout=10)
        assert coordinator.inflight == 1, "the orphan sweep must be on the drain's ledger"
        coordinator.request("SIGTERM")
        cleanup = _drain(coordinator)
        assert await _drain_is_waiting(coordinator, cleanup), (
            "the drain must wait for the running orphan sweep"
        )
        adapter.release.set()
        ok = await asyncio.wait_for(cleanup, timeout=30)
        await asyncio.gather(sweep, return_exceptions=True)
        return ok

    assert asyncio.run(_probe()) is True
    # The running sweep ran to the end, and only then was the loop cancelled.
    assert adapter.cancelled is False
    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def test_the_orphan_sweep_runs_when_the_signal_lands_during_the_flatten(
    isolated_db_sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A signal between the flatten and the orphan sweep must not drop the sweep.

    The money-safety part is done (orders cancelled, account flat), but the
    protections the flatten detached are still resting and can still trigger.
    Refusing the sweep here would leave them resting while the daemon closes
    its connections, and a triggered stop with nothing to sell opens a short.
    The enforcement is one registered unit, so a signal that lands while it is
    running is drained with it: the sweep runs, the deployment is stamped, and
    the next tick has nothing left to retry.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    coordinator = ShutdownCoordinator(force_exit_fn=lambda code: None)
    current_runtime().active_shutdown = coordinator
    adapter = _SignalOnFlattenAdapter(coordinator)

    with caplog.at_level("WARNING"):
        asyncio.run(
            daemon._enforce_stopped_deployments(
                [_deployment(database)],
                {ACCOUNT_ID: adapter},
                already_enforced=set(),
                account_lookup={ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")},
            )
        )

    assert adapter.calls == ["cancel", "flatten", "orphan"], "the sweep may not be dropped"
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None
    assert not any("shutting down" in r.getMessage() for r in caplog.records)


def test_partial_flatten_does_not_stamp_and_does_not_sweep_orphans(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter(
        flatten=ControlOutcome(completed=1, unidentified=("position:2",))
    )

    ledger = _enforce(database, adapter)

    assert "flatten" in adapter.calls
    assert "orphan" not in adapter.calls
    assert DEPLOYMENT_ID not in ledger
    # The dashboard reads this stamp: no stamp means "not stopped", even though
    # the deployment's status column still says STOPPED.
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_partial_cancel_still_flattens_but_does_not_stamp(isolated_db_sandbox) -> None:
    """Closing positions outranks a clean cancel.

    Refusing to flatten because an entry survived its cancel would leave the
    exposure open - the exact thing STOPPED exists to prevent. The surviving
    order does keep the deployment unenforced, so the next tick retries.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter(cancel=ControlOutcome(completed=1, failed=("entry-2",)))

    ledger = _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_adapter_that_cannot_cancel_still_flattens_but_does_not_stamp(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter(supports_cancel_orders=False)

    ledger = _enforce(database, adapter)

    assert adapter.calls == ["flatten", "orphan"]
    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


_PENDING = ControlOutcome(completed=1, pending_cancel=("entry-1",))


def _stamped(database) -> bool:
    return DEPLOYMENT_ID in list_stopped_enforced_deployment_ids()


def test_pending_cancel_blocks_the_stamp_but_still_flattens(
    isolated_db_sandbox, caplog
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    current_runtime().pending_cancel_passes.clear()
    adapter = _ControlAdapter(cancel=_PENDING)

    with caplog.at_level("WARNING"):
        ledger = _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert ledger == set()
    assert not _stamped(database)
    warnings = [r for r in caplog.records if "pending_cancel" in r.getMessage()]
    assert warnings
    assert all(r.levelname == "WARNING" for r in warnings)
    assert "entry-1" in warnings[0].getMessage()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_pending_cancel_that_cancels_is_stamped_next_pass(isolated_db_sandbox) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    current_runtime().pending_cancel_passes.clear()
    _enforce(database, _ControlAdapter(cancel=_PENDING))
    assert not _stamped(database)

    ledger = _enforce(database, _ControlAdapter())

    assert _stamped(database)
    assert ledger == {DEPLOYMENT_ID}
    assert current_runtime().pending_cancel_passes == {}


def test_pending_cancel_that_fills_is_flattened_then_stamped(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    current_runtime().pending_cancel_passes.clear()
    _enforce(database, _ControlAdapter(cancel=_PENDING))

    # The order filled: the book is clean, the flatten now closes the new position.
    adapter = _ControlAdapter(flatten=ControlOutcome(completed=1))
    _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert _stamped(database)


def test_persistent_pending_cancel_escalates_to_error(
    isolated_db_sandbox, caplog
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    current_runtime().pending_cancel_passes.clear()
    limit = daemon.PENDING_CANCEL_ESCALATION_PASSES

    with caplog.at_level("WARNING"):
        for _ in range(limit - 1):
            _enforce(database, _ControlAdapter(cancel=_PENDING))
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        _enforce(database, _ControlAdapter(cancel=_PENDING))

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errors
    assert "entry-1" in errors[-1].getMessage()
    assert not _stamped(database)


def test_pending_cancel_counter_resets_when_deployment_leaves_stopped(
    isolated_db_sandbox, caplog
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    current_runtime().pending_cancel_passes.clear()
    for _ in range(3):
        _enforce(database, _ControlAdapter(cancel=_PENDING))
    assert current_runtime().pending_cancel_passes[DEPLOYMENT_ID] == 3

    # Resumed (or deleted): the stuck episode is over, so its count must not survive.
    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")
    _enforce(database, _ControlAdapter())
    assert DEPLOYMENT_ID not in current_runtime().pending_cancel_passes

    # A later STOPPED episode starts from pass 1: WARNING, not an inflated ERROR.
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    with caplog.at_level("WARNING"):
        _enforce(database, _ControlAdapter(cancel=_PENDING))
    assert current_runtime().pending_cancel_passes[DEPLOYMENT_ID] == 1
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_incomplete_orphan_sweep_does_not_stamp(isolated_db_sandbox) -> None:
    """A stop that outlived its position can still trigger and open one.

    Stamping with it resting would mark the deployment enforced and never
    retry, so the sweep has to be complete too.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter(
        orphan=ControlOutcome(completed=0, failed=("sl-orphan",))
    )

    ledger = _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_orphan_sweep_failure_does_not_stamp(isolated_db_sandbox) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter(orphan_error=RuntimeError("broker refused the sweep"))

    ledger = _enforce(database, adapter)

    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_adapter_without_an_orphan_sweep_still_stamps(isolated_db_sandbox) -> None:
    """No sweep concept means nothing can be left behind; do not block forever."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter(orphan_error=NotImplementedError("not supported"))

    ledger = _enforce(database, adapter)

    assert DEPLOYMENT_ID in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def test_failed_cancel_still_flattens_but_does_not_stamp(isolated_db_sandbox) -> None:
    """A cancel that raises says nothing about whether positions can close."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter()

    async def _explode() -> ControlOutcome:
        adapter.calls.append("cancel")
        raise RuntimeError("order list unavailable")

    adapter.cancel_open_orders = _explode  # type: ignore[method-assign]

    ledger = _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_stopped_to_paused_clears_the_stamp_and_second_stop_reenforces(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    first = _ControlAdapter()
    _enforce(database, first)
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None

    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")

    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None
    assert list_stopped_enforced_deployment_ids() == set()

    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    second = _ControlAdapter()
    ledger = _enforce(database, second, already=list_stopped_enforced_deployment_ids())

    assert second.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_ID in ledger


def test_daemon_cleanup_clears_a_stamp_when_it_observes_a_pause(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database, status="PAUSED")
    assert clear_live_deployment_stopped_enforced(DEPLOYMENT_ID) is True
    with _db_core.get_session() as session:
        record = session.get(database.LiveDeploymentModel, DEPLOYMENT_ID)
        record.stopped_enforced_at = datetime.now(timezone.utc).replace(tzinfo=None)
        session.add(record)
        session.commit()

    ledger = _enforce(database, _ControlAdapter(), already={DEPLOYMENT_ID})

    assert ledger == set()
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_shared_account_is_not_flattened_for_one_stopped_deployment(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    with _db_core.get_session() as session:
        session.add(
            database.LiveDeploymentModel(
                id="22222222-2222-2222-2222-222222222222",
                strategy_name="other",
                account_id=ACCOUNT_ID,
                symbols_json=["MSFT"],
                timeframe="1h",
                status="ACTIVE",
            )
        )
        session.commit()
    adapter = _ControlAdapter()

    asyncio.run(
        daemon._enforce_stopped_deployments(
            database.list_live_deployments(),
            {ACCOUNT_ID: adapter},
            already_enforced=set(),
        )
    )

    assert adapter.calls == []


def test_demo_gate_requires_a_literal_true_flag() -> None:
    """Fail closed on every uncertainty, not just on a False flag.

    A missing flag, a False flag and an unrecognised adapter all read as "not
    demo". A falsy-but-present value must not be enough either: `is not None`
    would accept `paper=False`, which is exactly the live account this gate
    exists to refuse.
    """
    # An adapter that cannot say reads as "not demo"; the flag-name probes
    # below exercise the base ``is_demo`` fallback for an unregistered broker.
    assert daemon._adapter_is_demo(FakeLiveAdapter()) is False

    class _FlagAdapter(FakeLiveAdapter):
        pass

    for flags, expected in [
        ({"paper": False}, False),
        ({"demo": False}, False),
        ({"paper": None}, False),
        ({"paper": True}, True),
        ({"demo": True}, True),
    ]:
        adapter = _FlagAdapter()
        for name, value in flags.items():
            setattr(adapter, name, value)
        assert daemon._adapter_is_demo(adapter) is expected

    # A registered broker reads only its preflight demo field: ``demo=True``
    # on an Alpaca-shaped adapter is not proof, ``paper`` is.
    class _AlpacaDemoFlagOnly(FakeLiveAdapter):
        broker_name = "alpaca"
        demo = True

    class _AlpacaPaperFlag(FakeLiveAdapter):
        broker_name = "alpaca"
        paper = True

    assert daemon._adapter_is_demo(_AlpacaDemoFlagOnly()) is False
    assert daemon._adapter_is_demo(_AlpacaPaperFlag()) is True
    # The real adapter resolves the same field; `paper=False` must stay
    # "not demo" there too.
    assert (
        daemon._adapter_is_demo(
            AlpacaLiveAdapter(api_key="k", secret_key="s", paper=False)
        )
        is False
    )
    assert (
        daemon._adapter_is_demo(
            AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
        )
        is True
    )


def test_demo_gate_refuses_a_newly_built_non_demo_adapter(
    isolated_db_sandbox, monkeypatch
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    account = database.list_live_accounts()[0]

    def _factory(*args, **kwargs):
        return _ControlAdapter(demo=False)

    monkeypatch.setattr(daemon, "_create_adapter_for_account", _factory)
    active: dict[str, object] = {}

    asyncio.run(
        daemon._ensure_adapter_for_active_account(
            ACCOUNT_ID,
            {ACCOUNT_ID: account},
            active,
            accounts_env_values={},
        )
    )

    assert active == {}


def test_demo_gate_drops_an_existing_non_demo_adapter(
    isolated_db_sandbox, monkeypatch
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database, is_demo=True)
    account = database.list_live_accounts()[0]
    adapter = _ControlAdapter(demo=False)
    active = {ACCOUNT_ID: adapter}

    asyncio.run(
        daemon._ensure_adapter_for_active_account(
            ACCOUNT_ID,
            {ACCOUNT_ID: account},
            active,
            accounts_env_values={},
        )
    )

    assert active == {}
    assert adapter.disconnect_calls == 1


def test_recover_failed_services_does_not_resurrect_a_paused_bot(
    isolated_db_sandbox, monkeypatch
) -> None:
    database, _, _ = isolated_db_sandbox
    service = database.create_service(
        Service(name="bot", type=ServiceType.DISCORD_BOT, status=ServiceStatus.FAILED)
    )
    update_service_status(str(service.id), ServiceStatus.PAUSED)
    stale_failed = service.model_copy(update={"status": ServiceStatus.FAILED})
    monkeypatch.setattr(daemon, "list_services", lambda: [stale_failed])

    daemon._recover_failed_services()

    assert database.get_service(str(service.id)).status == ServiceStatus.PAUSED


def _trade_signal() -> object:
    from risk import TradeSignal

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


def _submit(database, adapter: _ControlAdapter) -> None:
    asyncio.run(
        daemon._submit_internal_strategy_signal(
            adapter,
            _deployment(database),
            _trade_signal(),
        )
    )


def test_submit_exception_keeps_the_claim_so_the_drain_is_not_drained(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    adapter = _ControlAdapter(
        submit_error=RuntimeError("broker timeout after the order was sent")
    )

    _submit(database, adapter)

    assert adapter.submitted, "the order reached the adapter"
    claims = list_live_deployment_submission_claims(DEPLOYMENT_ID)
    assert len(claims) == 1
    assert claims[0].expired is False


def test_pre_broker_refusal_releases_the_claim(isolated_db_sandbox) -> None:
    """A refusal the adapter proves happened before the request must not lock
    the deployment out for the lease TTL.

    The failure is still reported as a failed submission, but the next signal
    may try immediately: nothing reached the broker, so there is no duplicate
    risk to hold the lease for.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    adapter = _ControlAdapter(
        pre_submit_error=ValueError("volume below the broker minimum")
    )

    _submit(database, adapter)

    assert adapter.submitted, "the adapter was asked to submit"
    assert list_live_deployment_submission_claims(DEPLOYMENT_ID) == []


def test_preparation_failure_never_takes_the_claim(
    isolated_db_sandbox, monkeypatch
) -> None:
    """Sizing/validation runs before the claim, so it cannot hold a lease."""
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    adapter = _ControlAdapter()

    async def _reject(*args, **kwargs):
        raise ValueError("Refusing to submit live order without stop loss")

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _reject)

    _submit(database, adapter)

    assert adapter.submitted == []
    assert list_live_deployment_submission_claims(DEPLOYMENT_ID) == []


def test_entries_halt_written_during_prepare_blocks_the_claim(
    isolated_db_sandbox, monkeypatch
) -> None:
    """A halt committed while the dispatcher was sizing must still stop the entry.

    The pre-submit ``live_deployment_entries_halted`` read runs before
    ``prepare_order_with_risk``; the claim re-checks the flag inside its own
    transaction, so a halt landing in that window wins the race (#303).
    """
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    adapter = _ControlAdapter()

    async def _halt_during_prepare(_adapter, _deployment, live_signal):
        database.set_live_deployment_entries_halt(
            DEPLOYMENT_ID, {"by": "broker_reconciliation", "at": "now"}
        )
        return live_signal, 1.0

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _halt_during_prepare)

    _submit(database, adapter)

    assert adapter.submitted == []
    assert list_live_deployment_submission_claims(DEPLOYMENT_ID) == []


def test_exit_claim_is_not_gated_by_the_entries_halt(
    isolated_db_sandbox, monkeypatch
) -> None:
    """The halt is entry-only: an exit on a halted deployment still submits."""
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    database.set_live_deployment_entries_halt(
        DEPLOYMENT_ID, {"by": "broker_reconciliation", "at": "now"}
    )
    adapter = _ControlAdapter()

    async def _prepared(_adapter, _deployment, live_signal):
        return live_signal, 1.0

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _prepared)

    exit_signal = _trade_signal()
    exit_signal.action = "sell"
    exit_signal.metadata = {**dict(exit_signal.metadata), "exit_only": True}
    asyncio.run(
        daemon._submit_internal_strategy_signal(
            adapter,
            _deployment(database),
            exit_signal,
        )
    )

    assert len(adapter.submitted) == 1
    assert list_live_deployment_submission_claims(DEPLOYMENT_ID) == []


def test_claim_is_renewed_while_the_submit_is_in_flight(
    isolated_db_sandbox, monkeypatch
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    token = "renew-me"
    assert database.claim_live_deployment_submission(DEPLOYMENT_ID, token) is True
    before = list_live_deployment_submission_claims(DEPLOYMENT_ID)[0].expires_at

    renewals: list[str] = []
    renewed = threading.Event()
    real_renew = daemon.renew_live_deployment_submission

    def _counted(token_arg, **kwargs):
        renewals.append(token_arg)
        # Keep the real 30 s lease so the renewal visibly extends the expiry;
        # only the loop interval is shortened by the patched module constant.
        result = real_renew(token_arg, ttl_seconds=30.0)
        renewed.set()
        return result

    monkeypatch.setattr(daemon, "renew_live_deployment_submission", _counted)
    monkeypatch.setattr(daemon, "LIVE_SUBMISSION_CLAIM_TTL_SECONDS", 0.06)

    async def _run() -> None:
        task = asyncio.create_task(
            daemon._renew_submission_claim_until_cancelled(token)
        )
        assert await asyncio.to_thread(renewed.wait, 10), "the lease was never renewed"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())

    after = list_live_deployment_submission_claims(DEPLOYMENT_ID)[0].expires_at
    assert renewals
    assert after > before


def test_alpaca_stopped_never_leaves_a_naked_position_when_the_flatten_fails(
    isolated_db_sandbox, monkeypatch
) -> None:
    import live_runner.alpaca_adapter as alpaca_module
    from tests.test_alpaca_adapter import (
        _FakeOrder,
        _FakePosition,
        _FakeTradingClient,
    )

    database, _, _ = isolated_db_sandbox
    _seed(database, status="STOPPED")
    client = _FakeTradingClient(
        orders=[
            _FakeOrder("entry-1", "AAPL", "buy"),
            _FakeOrder(
                "sl-1", "AAPL", "sell", order_type="stop", qty=10.0, stop_price=190.0
            ),
            _FakeOrder("tp-1", "AAPL", "sell", order_type="limit", qty=10.0),
        ],
        positions=[_FakePosition("AAPL", 10.0)],
        close_error=RuntimeError("broker refused to flatten"),
    )
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)
    adapter._connected = True
    adapter._trading_client = client
    # The refused flatten leaves the position open, so the adapter spends every bounded
    # re-read. The number of reads is unchanged, only the pause between them.
    monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(alpaca_module, "_CANCEL_VERIFY_INTERVAL_SECONDS", 0.001)

    ledger = _enforce(database, adapter)

    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None
    # The entry is gone, the position survived, and it is protected again by a
    # stop at the price the cancelled protection carried: no naked position.
    assert "entry-1" not in [order.id for order in client.orders]
    stops = [order for order in client.orders if order.order_type == "stop"]
    assert len(stops) == 1
    assert stops[0].side == "sell"
    assert stops[0].qty == 10.0
    assert stops[0].stop_price == 190.0


# ─── Enforcement stamp: leases, status guard, persisted-stamp authority ──────


def test_stamp_is_refused_while_a_live_submission_lease_exists(isolated_db_sandbox) -> None:
    """An in-flight submit can still fill after the flatten; stamping would stop the retry."""
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    assert database.claim_live_deployment_submission(DEPLOYMENT_ID, "tok-live") is True
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    adapter = _ControlAdapter()

    ledger = _enforce(database, adapter)

    assert adapter.calls == ["cancel", "flatten", "orphan"], "the flatten must still run"
    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None

    # Once the submission outcome is known the lease is released and the next tick stamps.
    assert database.release_live_deployment_submission("tok-live") is True
    retry = _ControlAdapter()
    ledger = _enforce(database, retry)
    assert retry.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_ID in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def test_a_paused_deployment_takes_a_claim_only_for_an_exit(isolated_db_sandbox) -> None:
    """#126 decision at the one gate the daemon cannot re-check afterwards.

    The claim is the atomic status decision taken immediately before the broker call,
    so an exit on a PAUSED deployment has to pass it or the widened dispatch statuses
    would be undone at the last moment - and an entry must not pass it at all.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")

    assert database.claim_live_deployment_submission(DEPLOYMENT_ID, "tok-entry") is False
    assert database.claim_live_deployment_submission(
        DEPLOYMENT_ID, "tok-exit", allow_paused=True
    ) is True

    # The lease is still single: an exit may not take a second one while it works, or
    # two orders could reach the broker for one position.
    assert database.claim_live_deployment_submission(
        DEPLOYMENT_ID, "tok-exit-2", allow_paused=True
    ) is False
    assert database.release_live_deployment_submission("tok-exit") is True

    # A STOPPED deployment is closed by the sweeps, so the widen applies to no status.
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    assert database.claim_live_deployment_submission(
        DEPLOYMENT_ID, "tok-stopped", allow_paused=True
    ) is False


def test_an_exit_claim_is_accepted_while_the_deployment_is_active(
    isolated_db_sandbox,
) -> None:
    """The widened claim must not narrow what it widened.

    A running deployment answers an exit through the same `allow_paused=True` claim, and
    its SQL filter reads `IN ('ACTIVE', 'PAUSED')`. Every exit-path test around this one
    stubs the claim, so a filter that shrank to PAUSED alone would refuse every close on a
    running deployment - no order reaching the broker - with a green suite.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")

    assert (
        database.claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-active-exit", allow_paused=True
        )
        is True
    )
    # The lease is still single: an exit may not take a second one while it works.
    assert database.claim_live_deployment_submission(
        DEPLOYMENT_ID, "tok-active-exit-2", allow_paused=True
    ) is False
    assert database.release_live_deployment_submission("tok-active-exit") is True

    # And an entry on the same ACTIVE row still takes the un-widened filter.
    assert database.claim_live_deployment_submission(DEPLOYMENT_ID, "tok-entry") is True


def test_the_exit_gates_all_read_the_one_status_set(isolated_db_sandbox) -> None:
    """#311 nit: three modules each carried their own copy of the exit status set.

    The daemon's dispatch statuses, the atomic claim's SQL filter and the halt's exempt
    set answer the same question ("which statuses may still close a position"), and a copy
    that forgets to widen stops a close reaching the broker with a green suite. They now
    derive from one tuple; this pins that they still agree after any change to it.
    """
    import live_runner.daemon as daemon
    from live_runner.deployments_store import LIVE_DISPATCH_EXIT_STATUSES

    assert daemon.EXIT_DISPATCH_STATUSES == frozenset(LIVE_DISPATCH_EXIT_STATUSES)
    assert daemon.ENTRY_DISPATCH_STATUSES == frozenset({"ACTIVE"})

    # The claim's own filter, through the real SQL: every shared status takes a claim and
    # anything outside it does not.
    database, _, _ = isolated_db_sandbox
    for index, status in enumerate(LIVE_DISPATCH_EXIT_STATUSES):
        if index == 0:
            _seed(database, status=status)
        else:
            update_live_deployment_status(DEPLOYMENT_ID, status)
        assert (
            database.claim_live_deployment_submission(
                DEPLOYMENT_ID, f"tok-shared-{index}", allow_paused=True
            )
            is True
        )
        database.release_live_deployment_submission(f"tok-shared-{index}")

    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    assert (
        database.claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-outside", allow_paused=True
        )
        is False
    )


def test_stamp_is_refused_while_an_expired_but_unreleased_lease_exists(
    isolated_db_sandbox,
) -> None:
    """An expired lease means an outcome was never observed - not that nothing happened."""
    database, _, _ = isolated_db_sandbox
    _seed(database, status="ACTIVE")
    assert (
        database.claim_live_deployment_submission(DEPLOYMENT_ID, "tok-old", ttl_seconds=0.01)
        is True
    )
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    deadline = time.monotonic() + 10
    while not list_live_deployment_submission_claims(DEPLOYMENT_ID)[0].expired:
        assert time.monotonic() < deadline, "the 10 ms lease never expired"
        time.sleep(0.002)

    ledger = _enforce(database, _ControlAdapter())

    assert DEPLOYMENT_ID not in ledger
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_mark_enforced_only_writes_while_the_deployment_is_stopped(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database, status="PAUSED")

    assert database.mark_live_deployment_stopped_enforced(DEPLOYMENT_ID) is False
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None

    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    assert database.mark_live_deployment_stopped_enforced(DEPLOYMENT_ID) is True
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def test_resume_and_restop_between_ticks_is_reenforced_despite_the_ledger(
    isolated_db_sandbox,
) -> None:
    """The in-memory ledger never saw the deployment leave STOPPED; the stamp did."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    ledger = _enforce(database, _ControlAdapter())
    assert DEPLOYMENT_ID in ledger

    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None

    second = _ControlAdapter()
    _enforce(database, second, already=ledger)

    assert second.calls == ["cancel", "flatten", "orphan"], (
        "a stale in-memory ledger skipped enforcement of a freshly re-stopped deployment"
    )
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def test_a_persisted_stamp_skips_enforcement_even_with_an_empty_ledger(
    isolated_db_sandbox,
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _enforce(database, _ControlAdapter())

    again = _ControlAdapter()
    _enforce(database, again, already=set())

    assert again.calls == []


# ─── Operator intent on service status ───────────────────────────────────────


@pytest.mark.parametrize("operator_status", [ServiceStatus.PAUSED, ServiceStatus.STOPPED])
@pytest.mark.parametrize("automated_status", [ServiceStatus.FAILED, ServiceStatus.RUNNING])
def test_automated_writers_never_overwrite_operator_intent(
    isolated_db_sandbox, operator_status, automated_status
) -> None:
    database, _, _ = isolated_db_sandbox
    service = database.create_service(
        Service(name="bot", type=ServiceType.DISCORD_BOT, status=ServiceStatus.RUNNING)
    )
    update_service_status(
        str(service.id), operator_status, respect_operator_intent=False
    )  # the operator establishes the pause/stop

    update_service_status(str(service.id), automated_status, respect_operator_intent=True)

    assert database.get_service(str(service.id)).status == operator_status
    # The operator (respect_operator_intent=False) can still change it.
    update_service_status(
        str(service.id), ServiceStatus.RUNNING, respect_operator_intent=False
    )
    assert database.get_service(str(service.id)).status == ServiceStatus.RUNNING


def test_resumed_and_restopped_deployment_with_a_stale_ledger_still_needs_enforcement(
    isolated_db_sandbox,
) -> None:
    """Resume + re-stop between ticks, sole deployment on its account, stale ledger.

    The resume cleared the persisted stamp, but the daemon never observed the deployment leave
    STOPPED, so its in-memory ledger still lists it. Two things must not trust that ledger:

    * account selection, otherwise the account gets no adapter and the stop is never enforced;
    * the ledger itself, which must be cleaned so a failed sweep this tick does not leave the
      stale entry behind to hide the deployment on later ticks.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    ledger = _enforce(database, _ControlAdapter())
    assert DEPLOYMENT_ID in ledger
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    deployment = _deployment(database)
    assert deployment.stopped_enforced_at is None

    needing = daemon._account_ids_needing_stopped_enforcement([deployment], set(ledger))
    assert needing == {ACCOUNT_ID}, "a stale ledger kept the account from getting an adapter"

    # A sweep that fails this tick must still leave the ledger without the stale entry.
    failing = _ControlAdapter(flatten=ControlOutcome(completed=0, failed=("pos-1",)))
    ledger = _enforce(database, failing, already=ledger)
    assert failing.calls[:2] == ["cancel", "flatten"]
    assert DEPLOYMENT_ID not in ledger, "the stale ledger entry survived a re-stop"
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is None


def test_a_stamped_deployment_in_the_ledger_needs_no_adapter(isolated_db_sandbox) -> None:
    database, _, _ = isolated_db_sandbox
    _seed(database)
    ledger = _enforce(database, _ControlAdapter())

    assert (
        daemon._account_ids_needing_stopped_enforcement([_deployment(database)], ledger) == set()
    )


def test_recover_failed_services_never_resurrects_a_discord_bot(
    isolated_db_sandbox,
) -> None:
    """Discord signal ingestion was removed: a FAILED discord_bot row has no
    runner left, so recovery leaves it FAILED while a scheduled job recovers."""
    database, _, _ = isolated_db_sandbox
    discord_bot = database.create_service(
        Service(name="bot", type=ServiceType.DISCORD_BOT, status=ServiceStatus.FAILED)
    )
    job = database.create_service(
        Service(
            name="job",
            type=ServiceType.SCHEDULED_JOB,
            status=ServiceStatus.FAILED,
        )
    )

    daemon._recover_failed_services()

    assert database.get_service(str(discord_bot.id)).status == ServiceStatus.FAILED
    assert database.get_service(str(job.id)).status == ServiceStatus.RUNNING
