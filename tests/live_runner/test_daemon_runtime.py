"""Unit tests for ``live_runner.runtime.DaemonRuntime`` (G28 part 2).

The characterization tests in ``test_daemon_runtime_state.py`` pin the daemon's
observable behaviour; these pin the object itself: that it starts empty, that
its narrow methods mutate exactly the state the daemon used to keep in module
globals, that two instances are independent, and that ``current_runtime``
raises rather than silently inventing state.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

import live_runner.runtime as runtime_module
from live_runner.runtime import (
    DaemonRuntime,
    begin_run_current,
    current_runtime,
    ensure_runtime,
    install_runtime,
)
from live_runner.shutdown import ShutdownCoordinator


def _coordinator() -> ShutdownCoordinator:
    return ShutdownCoordinator(force_exit_fn=lambda code: pytest.fail("forced exit"))


def test_runtime_starts_empty_with_one_coordinator_for_both_gates() -> None:
    runtime = DaemonRuntime(shutdown=_coordinator())
    assert runtime.pending_cancel_passes == {}
    assert runtime.ctrader_auth_blocked_accounts == set()
    assert runtime.ctrader_auth_blocked_reasons == {}
    assert runtime.ctrader_account_credential_signatures == {}
    assert runtime.active_shutdown is runtime.shutdown


def test_block_and_clear_ctrader_account() -> None:
    runtime = DaemonRuntime()
    runtime.block_ctrader_account("acc-1", "not authorized")
    assert "acc-1" in runtime.ctrader_auth_blocked_accounts
    assert runtime.ctrader_auth_blocked_reasons["acc-1"] == "not authorized"
    runtime.block_ctrader_account("acc-1", "new reason")
    assert runtime.ctrader_auth_blocked_reasons["acc-1"] == "new reason"
    runtime.clear_ctrader_block("acc-1")
    assert "acc-1" not in runtime.ctrader_auth_blocked_accounts
    assert "acc-1" not in runtime.ctrader_auth_blocked_reasons
    # Clearing an unblocked account is a no-op, not an error.
    runtime.clear_ctrader_block("never-blocked")


def test_credential_signature_reports_previous_and_stores_new() -> None:
    runtime = DaemonRuntime()
    assert runtime.update_credential_signature("acc-1", "sig-1") is None
    assert runtime.update_credential_signature("acc-1", "sig-1") == "sig-1"
    assert runtime.update_credential_signature("acc-1", "sig-2") == "sig-1"
    assert runtime.ctrader_account_credential_signatures["acc-1"] == "sig-2"


def test_pending_cancel_passes_count_and_prune() -> None:
    runtime = DaemonRuntime()
    assert runtime.record_pending_cancel_pass("dep-1") == 1
    assert runtime.record_pending_cancel_pass("dep-1") == 2
    assert runtime.record_pending_cancel_pass("dep-2") == 1
    runtime.drop_pending_cancel_passes_except({"dep-1"})
    assert runtime.pending_cancel_passes == {"dep-1": 2}
    runtime.clear_pending_cancel_pass("dep-1")
    assert runtime.pending_cancel_passes == {}
    runtime.clear_pending_cancel_pass("dep-1")  # no-op


def test_exit_lock_is_per_loop_account_and_symbol() -> None:
    runtime = DaemonRuntime()

    async def _probe() -> None:
        first = runtime.exit_lock("acc-1", "aapl")
        # The symbol is normalised; the account id is used verbatim.
        assert first is runtime.exit_lock("acc-1", "AAPL")
        assert first is not runtime.exit_lock("ACC-1", "AAPL")
        assert first is not runtime.exit_lock("acc-2", "AAPL")
        assert first is not runtime.exit_lock("acc-1", "MSFT")

    asyncio.run(_probe())


def test_submission_ledger_follows_active_shutdown() -> None:
    process_coordinator = _coordinator()
    injected = _coordinator()
    runtime = DaemonRuntime(shutdown=process_coordinator)

    assert runtime.begin_submission() is True
    runtime.end_submission()

    runtime.active_shutdown = injected
    injected.request("SIGTERM")
    assert runtime.begin_submission() is False
    # The process coordinator is untouched by the injected one's flag.
    assert process_coordinator.requested is False
    assert runtime.shutdown.begin_submission() is True
    runtime.shutdown.end_submission()


def test_current_runtime_raises_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_module, "_RUNTIME", None)
    with pytest.raises(RuntimeError, match="current_runtime"):
        current_runtime()


def test_ensure_runtime_installs_once_and_keeps_existing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_module, "_RUNTIME", None)
    first = ensure_runtime()
    assert isinstance(first, DaemonRuntime)
    assert ensure_runtime() is first
    custom = DaemonRuntime(shutdown=_coordinator())
    install_runtime(custom)
    assert current_runtime() is custom
    assert ensure_runtime() is custom


def test_install_runtime_refuses_a_mid_run_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G28 pre-mortem guard: swapping the process runtime while a run is live
    would split the submission gate across two coordinators, so
    ``install_runtime`` refuses until the run's count drops."""
    monkeypatch.setattr(runtime_module, "_RUNTIME", None)
    active = DaemonRuntime()
    install_runtime(active)
    token = active.begin_run()
    with pytest.raises(RuntimeError, match="install_runtime"):
        install_runtime(DaemonRuntime())
    # Re-installing the same object changes nothing and is allowed.
    install_runtime(active)
    assert current_runtime() is active
    active.end_run(token)
    replacement = DaemonRuntime()
    install_runtime(replacement)
    assert current_runtime() is replacement

    # A desynced count cannot wedge the guard: end_run ignores a token that
    # was never begun (or already ended) and an already-active incoming
    # runtime is refused too.
    active.end_run(token)  # already ended: ignored, count stays consistent
    assert active.active_run_count == 0
    active.end_run(object())  # foreign token: ignored
    assert active.active_run_count == 0
    busy = DaemonRuntime()
    busy.begin_run()
    with pytest.raises(RuntimeError, match="install_runtime"):
        install_runtime(busy)


def test_begin_run_current_resolves_and_marks_under_the_install_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``begin_run_current`` holds ``_RUNTIME_LOCK`` across resolve+``begin_run``.

    ``install_runtime`` checks ``run_is_active`` under the same lock; without
    it an install could land between the resolve and the run mark and the run
    would count against the replaced runtime. The lock is observed through a
    recording wrapper so the test fails if the ``with`` is dropped.
    """
    monkeypatch.setattr(runtime_module, "_RUNTIME", None)
    runtime = ensure_runtime()
    acquisitions = 0

    class _RecordingLock:
        def __init__(self) -> None:
            self._inner = threading.Lock()

        def __enter__(self) -> "_RecordingLock":
            nonlocal acquisitions
            acquisitions += 1
            self._inner.acquire()
            return self

        def __exit__(self, *exc: object) -> None:
            self._inner.release()

    monkeypatch.setattr(runtime_module, "_RUNTIME_LOCK", _RecordingLock())
    resolved, token = begin_run_current()
    try:
        assert resolved is runtime
        assert acquisitions == 1
        assert runtime.run_is_active() is True
    finally:
        runtime.end_run(token)
    assert runtime.run_is_active() is False


def test_install_runtime_rejects_non_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_module, "_RUNTIME", None)
    with pytest.raises(TypeError, match="DaemonRuntime"):
        install_runtime(None)  # type: ignore[arg-type]
    # Nothing was installed: current_runtime still fails closed.
    with pytest.raises(RuntimeError, match="current_runtime"):
        current_runtime()


def test_two_runtimes_are_independent() -> None:
    first = DaemonRuntime()
    second = DaemonRuntime()
    first.block_ctrader_account("acc-1", "reason")
    first.record_pending_cancel_pass("dep-1")
    assert second.ctrader_auth_blocked_accounts == set()
    assert second.pending_cancel_passes == {}
    assert second.shutdown is not first.shutdown
