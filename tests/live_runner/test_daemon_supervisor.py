"""The daemon supervisor: per-phase shutdown budgets, the DB-file lock path.

Improvement-run G21: every shutdown phase runs under a named, explicit time
budget; a phase that overruns is logged at ERROR with its name and elapsed
time and the shutdown goes on to the next phase - except the worker-thread
join, which keeps the single-instance lock and raises ``WorkerJoinTimeout``.
The lock path is the file SQLAlchemy really opens, resolved fail-closed.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import live_runner.daemon_supervisor as supervisor
from live_runner.shutdown import (
    DEFAULT_CLEANUP_TIMEOUT_SECONDS,
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    WORKER_JOIN_TIMEOUT_SECONDS,
    ShutdownCoordinator,
)

ACCOUNT_ID = "acct-1"
PHASE_BUDGET = 0.05
DRAIN_BUDGET = 0.05


def _empty_archive_stats() -> dict[str, int]:
    return {
        "queued": 0,
        "pending": 0,
        "closed_refused": 0,
        "written": 0,
        "dropped": 0,
        "write_errors": 0,
        "enqueue_errors": 0,
    }


def _new_coordinator() -> ShutdownCoordinator:
    return ShutdownCoordinator(force_exit_fn=lambda code: None)


class _RecordingScheduler:
    def __init__(self) -> None:
        self.stopped = 0

    async def stop(self) -> None:
        self.stopped += 1


class _RecordingAdapter:
    def __init__(self) -> None:
        self.disconnect_calls = 0

    def disconnect(self) -> None:
        self.disconnect_calls += 1


class _PhaseLogCapture(logging.Handler):
    """Captures records on the daemon's own logger (propagate is off)."""

    def __init__(self, logger: logging.Logger) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []
        logger.addHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def phase_errors(self) -> list[str]:
        return [
            str(getattr(record, "data", {}).get("phase"))
            for record in self.records
            if record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("phase")
        ]


@pytest.fixture
def phase_log() -> Any:
    capture = _PhaseLogCapture(supervisor.logger)
    try:
        yield capture
    finally:
        supervisor.logger.removeHandler(capture)


def _hung_task(release: asyncio.Event) -> asyncio.Task[None]:
    """A task that ignores every cancel until ``release`` is set."""

    async def _stubborn() -> None:
        while not release.is_set():
            try:
                await asyncio.wait_for(release.wait(), timeout=3600)
            except asyncio.CancelledError:
                continue

    return asyncio.ensure_future(_stubborn())


async def _cleanup(
    *,
    loop_tasks: tuple[asyncio.Task[None], ...] = (),
    active_listener_tasks: dict[str, asyncio.Task[None]] | None = None,
    active_adapters: dict[str, Any] | None = None,
    scheduler: Any = None,
    coordinator: ShutdownCoordinator | None = None,
    cleanup_timeout: float | None = PHASE_BUDGET,
) -> bool:
    coordinator = coordinator if coordinator is not None else _new_coordinator()
    coordinator.bind(asyncio.get_running_loop())
    return await supervisor.shutdown_cleanup(
        loop_tasks=loop_tasks,
        active_listener_tasks=active_listener_tasks or {},
        active_adapters=active_adapters or {},
        scheduler=scheduler if scheduler is not None else _RecordingScheduler(),
        shutdown=coordinator,
        drain_timeout=DRAIN_BUDGET,
        cleanup_timeout=cleanup_timeout,
    )


def _assert_bounded_and_named(
    phase_log: _PhaseLogCapture, phase: str, started: float
) -> None:
    elapsed = time.monotonic() - started
    worst_case = DRAIN_BUDGET + 6 * PHASE_BUDGET
    assert elapsed < worst_case + 2.0, (
        f"shutdown took {elapsed:.2f}s, past the {worst_case:.2f}s budget"
    )
    assert phase in phase_log.phase_errors, (
        f"no ERROR record naming phase {phase!r}; saw {phase_log.phase_errors}"
    )


class TestDrainBudget:
    def test_a_drain_that_never_finishes_is_bounded_and_named(
        self, phase_log: _PhaseLogCapture
    ) -> None:
        """In-flight broker work that never ends must not hold the shutdown open."""

        async def _probe() -> bool:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            coordinator.begin_submission()  # never ended: the drain cannot finish
            return await supervisor.shutdown_cleanup(
                loop_tasks=(),
                active_listener_tasks={},
                active_adapters={},
                scheduler=_RecordingScheduler(),
                shutdown=coordinator,
                drain_timeout=DRAIN_BUDGET,
                cleanup_timeout=PHASE_BUDGET,
            )

        started = time.monotonic()
        assert asyncio.run(_probe()) is False
        _assert_bounded_and_named(phase_log, "drain", started)
        drain_error = next(
            record
            for record in phase_log.records
            if record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("phase") == "drain"
        )
        # The drain reports elapsed like every bounded_phase does: an
        # operator debugging the timeout sees how long it actually ran.
        assert "elapsed_seconds" in getattr(drain_error, "data", {})

    def test_a_drain_failure_is_not_reset_by_later_phase_success(
        self,
    ) -> None:
        """``ok`` accumulates across the whole sequence: a drain timeout means
        broker work was left with an unknown outcome, and every phase after it
        succeeding must not report the shutdown as clean - the exit code is
        the operator's only signal."""

        async def _probe() -> bool:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            coordinator.begin_submission()  # never ended: the drain cannot finish
            return await supervisor.shutdown_cleanup(
                loop_tasks=(),
                active_listener_tasks={},
                active_adapters={},
                scheduler=_RecordingScheduler(),
                shutdown=coordinator,
                drain_timeout=DRAIN_BUDGET,
                cleanup_timeout=PHASE_BUDGET,
            )

        assert asyncio.run(_probe()) is False


class TestPhaseBudgets:
    """One test per shutdown phase: hang it, prove the budget holds and the
    shutdown still runs the phases after it."""

    @pytest.mark.timeout(30)
    def test_cancel_loops_overrun_is_bounded_and_later_phases_run(
        self, phase_log: _PhaseLogCapture
    ) -> None:
        release = asyncio.Event()

        async def _probe() -> tuple[bool, _RecordingScheduler, _RecordingAdapter]:
            scheduler = _RecordingScheduler()
            adapter = _RecordingAdapter()
            ok = await _cleanup(
                loop_tasks=(_hung_task(release),),
                active_adapters={ACCOUNT_ID: adapter},
                scheduler=scheduler,
            )
            # Release inside the loop: asyncio.run's own task cleanup would
            # otherwise wait on the stubborn task it can never cancel.
            release.set()
            await asyncio.sleep(0.1)
            return ok, scheduler, adapter

        started = time.monotonic()
        ok, scheduler, adapter = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "cancel_loops", started)
        assert scheduler.stopped == 1, "stop_scheduler must still run"
        assert adapter.disconnect_calls == 1, "disconnect_adapters must still run"

    @pytest.mark.timeout(30)
    def test_cancel_listeners_overrun_is_bounded_and_later_phases_run(
        self, phase_log: _PhaseLogCapture
    ) -> None:
        release = asyncio.Event()

        async def _probe() -> tuple[bool, _RecordingScheduler, _RecordingAdapter]:
            scheduler = _RecordingScheduler()
            adapter = _RecordingAdapter()
            ok = await _cleanup(
                active_listener_tasks={ACCOUNT_ID: _hung_task(release)},
                active_adapters={ACCOUNT_ID: adapter},
                scheduler=scheduler,
            )
            release.set()
            await asyncio.sleep(0.1)
            return ok, scheduler, adapter

        started = time.monotonic()
        ok, scheduler, adapter = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "cancel_listeners", started)
        assert scheduler.stopped == 1
        assert adapter.disconnect_calls == 1

    @pytest.mark.timeout(30)
    def test_stop_scheduler_overrun_is_bounded_and_later_phases_run(
        self, phase_log: _PhaseLogCapture
    ) -> None:
        release = asyncio.Event()

        class _HangingScheduler:
            async def stop(self) -> None:
                await release.wait()

        async def _probe() -> tuple[bool, _RecordingAdapter]:
            adapter = _RecordingAdapter()
            ok = await _cleanup(
                active_adapters={ACCOUNT_ID: adapter},
                scheduler=_HangingScheduler(),
            )
            release.set()
            await asyncio.sleep(0.1)
            return ok, adapter

        started = time.monotonic()
        ok, adapter = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "stop_scheduler", started)
        assert adapter.disconnect_calls == 1, "disconnect_adapters must still run"

    @pytest.mark.timeout(30)
    def test_disconnect_adapters_overrun_is_bounded_and_later_phases_run(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = asyncio.Event()
        closed: list[str] = []

        class _HangingAdapter:
            def disconnect(self) -> Any:
                async def _wait() -> None:
                    await release.wait()

                return _wait()

        class _FakeArchive:
            def close(self, timeout: float | None = None) -> None:
                closed.append("archive")

            def stats(self) -> dict[str, int]:
                return _empty_archive_stats()

        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: _FakeArchive())
        released: list[str] = []
        monkeypatch.setattr(
            "live_runner.shutdown.release_twisted_reactor_threads",
            lambda: released.append("reactor"),
        )

        async def _probe() -> bool:
            ok = await _cleanup(
                active_adapters={ACCOUNT_ID: _HangingAdapter()},
            )
            release.set()
            await asyncio.sleep(0.1)
            return ok

        started = time.monotonic()
        ok = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "disconnect_adapters", started)
        assert closed == ["archive"], "close_archive must still run"
        assert released == ["reactor"], "release_reactor must still run"

    @pytest.mark.timeout(30)
    def test_close_archive_overrun_is_bounded_and_later_phases_run(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = threading.Event()
        released: list[str] = []

        class _HangingArchive:
            def close(self, timeout: float | None = None) -> None:
                # Runs on a to_thread worker: blocking here is exactly the hang
                # the phase budget exists for. Released after the assertions.
                release.wait(timeout=30)

            def stats(self) -> dict[str, int]:
                return _empty_archive_stats()

        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: _HangingArchive())
        monkeypatch.setattr(
            "live_runner.shutdown.release_twisted_reactor_threads",
            lambda: released.append("reactor"),
        )

        async def _probe() -> bool:
            ok = await _cleanup()
            # The archive close runs on a to_thread worker: release it inside
            # the loop so the worker finishes before asyncio.run closes.
            release.set()
            await asyncio.sleep(0.1)
            return ok

        started = time.monotonic()
        ok = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "close_archive", started)
        assert released == ["reactor"], "release_reactor must still run"

    def test_signal_archive_records_still_queued_at_cleanup_end_fail_the_run(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The archive's writer is a daemon thread: records still queued when
        the cleanup ends are lost at process exit, so the run cannot report a
        clean shutdown - even though ``close_archive``'s own deadline passed."""

        class _BackloggedArchive:
            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                return {
                    "queued": 3,
                    "pending": 3,
                    "closed_refused": 0,
                    "written": 10,
                    "dropped": 0,
                    "write_errors": 0,
                    "enqueue_errors": 0,
                }

        monkeypatch.setattr(
            supervisor, "get_signal_archive", lambda: _BackloggedArchive()
        )

        assert asyncio.run(_cleanup()) is False
        assert "close_archive" in phase_log.phase_errors, (
            f"no ERROR record naming close_archive; saw {phase_log.phase_errors}"
        )

    def test_signal_archive_records_refused_after_close_are_loud_not_fatal(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A record refused because the archive was already closed during
        this cleanup is dropped by design - but it is still a record the
        audit trail lost, so the shutdown says so at ERROR without failing
        a cleanup that completed. The counter is cumulative, so only the
        delta across this cleanup counts: refusals from before the stop
        were already logged when they happened."""

        class _RefusingArchive:
            def __init__(self) -> None:
                self.calls = 0

            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                self.calls += 1
                stats = _empty_archive_stats()
                # Baseline read at cleanup start: clean. Final read: two
                # records refused after the archive closed mid-cleanup.
                stats["closed_refused"] = 0 if self.calls == 1 else 2
                return stats

        archive = _RefusingArchive()
        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: archive)

        assert asyncio.run(_cleanup()) is True
        assert any(
            record.levelno >= logging.ERROR
            and "refused" in record.getMessage()
            for record in phase_log.records
        ), (
            "no ERROR record for the refused records; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_refusals_from_before_cleanup_do_not_refire(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``closed_refused`` is cumulative for the process: a flat counter
        means the refusals happened before this stop and were already
        logged then - the shutdown must not page again on every later
        stop."""

        class _HistoricallyRefusingArchive:
            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                stats = _empty_archive_stats()
                stats["closed_refused"] = 3
                return stats

        monkeypatch.setattr(
            supervisor,
            "get_signal_archive",
            lambda: _HistoricallyRefusingArchive(),
        )

        assert asyncio.run(_cleanup()) is True
        assert not any(
            "refused" in record.getMessage() for record in phase_log.records
        ), (
            "a pre-cleanup refusal count re-fired at shutdown; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_dropped_records_during_cleanup_fail_the_run(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A record dropped because the queue was full *during this
        cleanup* is audit-trail loss this shutdown caused - unlike a
        pre-existing count it cannot have been reported already, so the
        run fails with the same alert class as write errors."""

        class _DroppingArchive:
            def __init__(self) -> None:
                self.calls = 0

            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                self.calls += 1
                stats = _empty_archive_stats()
                stats["dropped"] = 0 if self.calls == 1 else 4
                return stats

        archive = _DroppingArchive()
        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: archive)

        assert asyncio.run(_cleanup()) is False
        assert any(
            record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("alert")
            == "signal_archive_records_lost"
            for record in phase_log.records
        ), (
            "no ERROR record with the signal_archive_records_lost alert key; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_dropped_records_from_before_cleanup_do_not_fail(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``dropped`` is cumulative: a flat counter means the queue-full
        losses happened before this stop and were already logged when they
        happened - they must not fail every later shutdown."""

        class _HistoricallyDroppingArchive:
            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                stats = _empty_archive_stats()
                stats["dropped"] = 4
                return stats

        monkeypatch.setattr(
            supervisor,
            "get_signal_archive",
            lambda: _HistoricallyDroppingArchive(),
        )

        assert asyncio.run(_cleanup()) is True
        assert not any(
            getattr(record, "data", {}).get("alert")
            == "signal_archive_records_lost"
            for record in phase_log.records
        ), (
            "a pre-cleanup drop count fired the loss alert; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_enqueue_errors_during_cleanup_fail_the_run(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``record()`` that fails before the queue (the defensive
        ``except Exception`` path counts ``enqueue_errors``) never enters
        ``pending`` and is not a drop or a write error - without its own
        delta the record is lost silently and the run reports clean."""

        class _FailingArchive:
            def __init__(self) -> None:
                self.calls = 0

            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                self.calls += 1
                stats = _empty_archive_stats()
                stats["enqueue_errors"] = 0 if self.calls == 1 else 2
                return stats

        archive = _FailingArchive()
        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: archive)

        assert asyncio.run(_cleanup()) is False
        assert any(
            record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("alert")
            == "signal_archive_records_lost"
            for record in phase_log.records
        ), (
            "no ERROR record with the signal_archive_records_lost alert key; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_stats_missing_a_counter_fails_loudly(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every counter the loss check reads is load-bearing: a stats
        mapping without ``dropped`` must fail the run closed with the loss
        alert, not read as zero and pass silently - and not propagate a
        ``KeyError`` out of the shutdown ``finally``, where it would mask an
        in-flight crash's verdict. The real ``stats()`` always builds all
        keys, so this pins the fail-closed boundary against a broken archive
        rather than a reachable production state."""

        class _IncompleteArchive:
            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                stats = _empty_archive_stats()
                del stats["dropped"]
                return stats

        monkeypatch.setattr(
            supervisor, "get_signal_archive", lambda: _IncompleteArchive()
        )

        assert asyncio.run(_cleanup()) is False
        assert any(
            record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("alert")
            == "signal_archive_records_lost"
            for record in phase_log.records
        ), (
            "no ERROR record with the signal_archive_records_lost alert key; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_stats_raising_fails_closed_without_masking(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``stats()`` that raises anything at all - not just ``KeyError``
        - must fail the run closed with the loss alert. This runs inside the
        shutdown ``finally``: propagating would mask an in-flight crash's
        verdict, and passing silently would hide unverifiable loss state."""

        class _ExplodingStatsArchive:
            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                raise RuntimeError("stats lock wedged")

        archive = _ExplodingStatsArchive()
        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: archive)

        assert asyncio.run(_cleanup()) is False
        assert any(
            record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("alert")
            == "signal_archive_records_lost"
            for record in phase_log.records
        ), (
            "no ERROR record with the signal_archive_records_lost alert key; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_close_raising_fails_the_phase(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``close()`` that raises is a failed ``close_archive`` phase, not
        a swallowed warning: the phase machinery records it (with the
        traceback) and ``ok`` goes false, so the operator sees the phase
        failure and the archive-loss check still names any records the
        failed flush left behind."""

        class _ExplodingArchive:
            def close(self, timeout: float | None = None) -> None:
                raise RuntimeError("archive close exploded")

            def stats(self) -> dict[str, int]:
                return _empty_archive_stats()

        monkeypatch.setattr(
            supervisor, "get_signal_archive", lambda: _ExplodingArchive()
        )

        assert asyncio.run(_cleanup()) is False
        assert "close_archive" in phase_log.phase_errors, (
            f"no ERROR record naming close_archive; saw {phase_log.phase_errors}"
        )

    def _spy_archive_close_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> list[float | None]:
        seen: list[float | None] = []

        class _SpyArchive:
            def close(self, timeout: float | None = None) -> None:
                seen.append(timeout)

            def stats(self) -> dict[str, int]:
                return _empty_archive_stats()

        monkeypatch.setattr(
            supervisor, "get_signal_archive", lambda: _SpyArchive()
        )
        return seen

    def test_close_archive_inner_deadline_defaults_to_five_seconds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no env override the archive's own flush deadline stays the
        documented 5 s, still capped by the phase budget."""
        monkeypatch.delenv(
            supervisor.CLOSE_ARCHIVE_INNER_DEADLINE_ENV, raising=False
        )
        seen = self._spy_archive_close_timeout(monkeypatch)
        assert asyncio.run(_cleanup(cleanup_timeout=10.0)) is True
        assert seen == [5.0]

    def test_close_archive_inner_deadline_env_override_scales_the_flush(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An embedder on slow storage widens the archive flush deadline
        through ``TP_CLOSE_ARCHIVE_INNER_DEADLINE_SECONDS`` without a
        rebuild; the phase budget remains the outer bound via ``min``."""
        monkeypatch.setenv(
            supervisor.CLOSE_ARCHIVE_INNER_DEADLINE_ENV, "2.5"
        )
        seen = self._spy_archive_close_timeout(monkeypatch)
        assert asyncio.run(_cleanup(cleanup_timeout=10.0)) is True
        assert seen == [2.5]

    def test_close_archive_inner_deadline_never_exceeds_the_phase_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The env override is a request, not a grant: an operator value
        above the phase budget is clamped by the same ``min`` that keeps
        the default tighter than the phase."""
        monkeypatch.setenv(
            supervisor.CLOSE_ARCHIVE_INNER_DEADLINE_ENV, "50"
        )
        seen = self._spy_archive_close_timeout(monkeypatch)
        assert asyncio.run(_cleanup(cleanup_timeout=10.0)) is True
        assert seen == [10.0]

    @pytest.mark.parametrize("raw", ["abc", "0", "-1", "61"])
    def test_close_archive_inner_deadline_rejects_a_bad_env_value(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        """A malformed or out-of-range override is a permanent config
        refusal (``ShutdownBudgetError``, exit 5 at ``run_daemon`` entry),
        never a silent substitute and never a phase failure at shutdown."""
        monkeypatch.setenv(
            supervisor.CLOSE_ARCHIVE_INNER_DEADLINE_ENV, raw
        )
        with pytest.raises(supervisor.ShutdownBudgetError):
            supervisor.close_archive_inner_deadline_seconds()

    def test_signal_archive_write_errors_during_cleanup_fail_the_run(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A record whose write fails is still counted ``completed`` by the
        archive's writer, so ``pending`` reads zero while the audit trail
        lost it. The shutdown must fail on the write-error delta across this
        cleanup, not report a clean exit 0."""

        class _FailingArchive:
            def __init__(self) -> None:
                self.calls = 0

            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                self.calls += 1
                stats = _empty_archive_stats()
                # Baseline read at cleanup start: clean. Final read: two
                # records lost to write errors during the drain.
                stats["write_errors"] = 0 if self.calls == 1 else 2
                return stats

        archive = _FailingArchive()
        monkeypatch.setattr(supervisor, "get_signal_archive", lambda: archive)

        assert asyncio.run(_cleanup()) is False
        assert any(
            record.levelno >= logging.ERROR
            and getattr(record, "data", {}).get("alert")
            == "signal_archive_records_lost"
            for record in phase_log.records
        ), (
            "no ERROR record with the signal_archive_records_lost alert key; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_signal_archive_write_errors_from_before_cleanup_do_not_fail(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The write-error check is a delta across this cleanup: a record
        lost before the stop was already ERROR-logged when it happened, and
        must not fail every later shutdown."""

        class _HistoricallyFailingArchive:
            def close(self, timeout: float | None = None) -> None:
                pass

            def stats(self) -> dict[str, int]:
                stats = _empty_archive_stats()
                stats["write_errors"] = 5
                return stats

        monkeypatch.setattr(
            supervisor,
            "get_signal_archive",
            lambda: _HistoricallyFailingArchive(),
        )

        assert asyncio.run(_cleanup()) is True

    @pytest.mark.timeout(30)
    def test_release_reactor_overrun_is_bounded_and_recorded(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = threading.Event()

        def _hanging_release() -> None:
            release.wait(timeout=30)

        monkeypatch.setattr(
            "live_runner.shutdown.release_twisted_reactor_threads",
            _hanging_release,
        )

        async def _probe() -> tuple[bool, ShutdownCoordinator]:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            ok = await supervisor.shutdown_cleanup(
                loop_tasks=(),
                active_listener_tasks={},
                active_adapters={},
                scheduler=_RecordingScheduler(),
                shutdown=coordinator,
                drain_timeout=DRAIN_BUDGET,
                cleanup_timeout=PHASE_BUDGET,
            )
            release.set()
            await asyncio.sleep(0.1)
            return ok, coordinator

        started = time.monotonic()
        ok, coordinator = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "release_reactor", started)
        assert coordinator.reactor_release_abandoned is True

    @pytest.mark.timeout(30)
    def test_cleanup_timeout_none_uses_the_named_phase_budgets(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The production path - ``cleanup_timeout=None`` - must take the named
        budgets from ``SHUTDOWN_PHASE_BUDGETS``, not wait forever."""
        release = asyncio.Event()

        class _HangingScheduler:
            async def stop(self) -> None:
                await release.wait()

        async def _probe() -> tuple[bool, _RecordingAdapter]:
            adapter = _RecordingAdapter()
            scaled = tuple(
                (name, PHASE_BUDGET) for name, _ in supervisor.SHUTDOWN_PHASE_BUDGETS
            )
            monkeypatch.setattr(supervisor, "SHUTDOWN_PHASE_BUDGETS", scaled)
            ok = await _cleanup(
                scheduler=_HangingScheduler(),
                active_adapters={ACCOUNT_ID: adapter},
                cleanup_timeout=None,
            )
            release.set()
            await asyncio.sleep(0.1)
            return ok, adapter

        started = time.monotonic()
        ok, adapter = asyncio.run(_probe())
        assert ok is False
        _assert_bounded_and_named(phase_log, "stop_scheduler", started)
        assert adapter.disconnect_calls == 1, "later phases must still run"


class TestBoundedPhaseAndCancel:
    """Unit pins for ``bounded_phase`` and ``cancel_and_wait``: every outcome
    a phase can end in must map to the right ``ok`` bit, and a task that
    ignores its first cancel gets a second one."""

    def test_bounded_phase_reports_a_cancelled_phase_as_failed(self) -> None:
        """A phase cancelled from outside is not a clean phase: ``ok`` must
        stay ``False`` so the daemon exits ``EXIT_CLEANUP_TIMEOUT``."""

        async def _probe() -> bool:
            inner = asyncio.ensure_future(asyncio.sleep(3600))
            phase = asyncio.ensure_future(
                supervisor.bounded_phase(inner, timeout=30.0, phase="probe")
            )
            await asyncio.sleep(0)
            inner.cancel()
            return await phase

        assert asyncio.run(_probe()) is False

    def test_bounded_phase_cancels_the_hung_task_on_timeout(self) -> None:
        """A phase that overruns its budget must not keep running: the
        timeout path cancels the task, so nothing keeps working - or holding
        broker connections - past the documented worst case."""

        async def _hang() -> None:
            await asyncio.sleep(3600)

        async def _probe() -> asyncio.Task[None]:
            task = asyncio.ensure_future(_hang())
            await asyncio.sleep(0)  # let the task reach its sleep first
            assert (
                await supervisor.bounded_phase(task, timeout=0.05, phase="probe")
                is False
            )
            assert task.cancelling() >= 1, (
                "the timed-out phase task was never cancelled"
            )
            await asyncio.wait({task}, timeout=1.0)
            return task

        task = asyncio.run(_probe())
        assert task.cancelled()

    def test_bounded_phase_reports_an_internal_timeout_as_failed(self) -> None:
        """``cancel_and_wait`` and the bounded reactor release report their own
        deadline as ``TimeoutError``: that is a timed-out phase, not a crash -
        and not a success."""

        async def _probe() -> bool:
            async def _inner() -> None:
                raise TimeoutError("inner deadline")

            return await supervisor.bounded_phase(
                _inner(), timeout=30.0, phase="probe"
            )

        assert asyncio.run(_probe()) is False

    def test_bounded_phase_logs_the_chained_cause_of_a_timeout(
        self, phase_log: _PhaseLogCapture
    ) -> None:
        """``cancel_and_wait`` chains a task's crash onto its ``TimeoutError``
        (``raise timeout_error from failures[0]``) so the crash is not
        discarded. The phase verdict is the timeout, but the cause's
        traceback must still reach the log: an operator reading only
        "timed out" would never see the crash underneath it."""
        cause = RuntimeError("loop crashed while cancelling")

        async def _inner() -> None:
            try:
                raise cause
            except RuntimeError as exc:
                raise TimeoutError("phase deadline") from exc

        async def _probe() -> bool:
            return await supervisor.bounded_phase(
                _inner(), timeout=30.0, phase="probe"
            )

        assert asyncio.run(_probe()) is False
        assert any(
            record.exc_info is not None and record.exc_info[1] is cause
            for record in phase_log.records
        ), "the chained crash cause was not logged with its traceback"

    def test_cancel_and_wait_raises_a_tasks_shutdown_error(self) -> None:
        """A loop or listener that ends in an error while it is being
        cancelled did not stop cleanly: the phase must not report success."""

        async def _crash_on_cancel() -> None:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                raise RuntimeError("crashed while cancelling") from None

        async def _probe() -> None:
            task = asyncio.ensure_future(_crash_on_cancel())
            await asyncio.sleep(0)  # let the task reach its sleep first
            with pytest.raises(RuntimeError, match="crashed while cancelling"):
                await supervisor.cancel_and_wait([task], timeout=5.0)

        asyncio.run(_probe())

    def test_a_task_that_ignores_its_first_cancel_gets_a_second(self) -> None:
        """The phase is over at its deadline: a task still running gets a
        second cancel before ``TimeoutError`` is raised, so nothing keeps
        running unobserved after the budget."""
        ignored = False

        async def _stubborn() -> None:
            nonlocal ignored
            while True:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    if ignored:
                        raise
                    ignored = True

        async def _probe() -> asyncio.Task[None]:
            task = asyncio.ensure_future(_stubborn())
            await asyncio.sleep(0)  # let the task reach its sleep first
            with pytest.raises(TimeoutError):
                await supervisor.cancel_and_wait([task], timeout=0.05)
            return task

        task = asyncio.run(_probe())
        assert task.cancelling() >= 2


class TestShutdownGuards:
    """The ``shutdown_cleanup`` contract guards: the override may only shrink
    the documented budget, and the phase-name spellings must stay in sync."""

    @pytest.mark.parametrize(
        "bad_timeout", [0.0, -1.0, DEFAULT_CLEANUP_TIMEOUT_SECONDS + 1]
    )
    def test_an_out_of_range_cleanup_timeout_is_refused(
        self, bad_timeout: float
    ) -> None:
        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            with pytest.raises(ValueError, match="cleanup_timeout"):
                await supervisor.shutdown_cleanup(
                    loop_tasks=(),
                    active_listener_tasks={},
                    active_adapters={},
                    scheduler=_RecordingScheduler(),
                    shutdown=coordinator,
                    drain_timeout=DRAIN_BUDGET,
                    cleanup_timeout=bad_timeout,
                )

        asyncio.run(_probe())

    @pytest.mark.parametrize(
        "bad_timeout", [0.0, -1.0, DEFAULT_DRAIN_TIMEOUT_SECONDS + 1]
    )
    def test_an_out_of_range_drain_timeout_is_refused(
        self, bad_timeout: float
    ) -> None:
        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            with pytest.raises(ValueError, match="drain_timeout"):
                await supervisor.shutdown_cleanup(
                    loop_tasks=(),
                    active_listener_tasks={},
                    active_adapters={},
                    scheduler=_RecordingScheduler(),
                    shutdown=coordinator,
                    drain_timeout=bad_timeout,
                    cleanup_timeout=PHASE_BUDGET,
                )

        asyncio.run(_probe())

    @pytest.mark.parametrize(
        "bad_timeout",
        [0.0, -1.0, WORKER_JOIN_TIMEOUT_SECONDS + 1],
    )
    def test_an_out_of_range_worker_join_timeout_is_refused(
        self, bad_timeout: float
    ) -> None:
        """The worker join is the one documented budget with a per-call
        override: an override larger than ``WORKER_JOIN_TIMEOUT_SECONDS``
        would push a real shutdown past ``TimeoutStopSec`` exactly like an
        oversized drain or phase budget."""
        with pytest.raises(ValueError, match="worker_join_timeout"):
            supervisor.validate_shutdown_budgets(
                drain_timeout=DRAIN_BUDGET,
                cleanup_timeout=PHASE_BUDGET,
                worker_join_timeout=bad_timeout,
            )

    def test_a_renamed_phase_budget_table_falls_back_instead_of_raising(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``SHUTDOWN_PHASE_BUDGETS`` rename the body does not mirror must
        not raise inside the shutdown ``finally``: the ``ValueError`` would
        skip the drain and mask an in-flight crash's verdict. The cleanup
        falls back to the uniform per-phase budget, every phase still runs,
        and the drift is logged at ERROR. ``run_daemon`` still refuses the
        same drift at entry, before the lock."""
        monkeypatch.setattr(
            supervisor,
            "SHUTDOWN_PHASE_BUDGETS",
            (("cancel_loops_renamed", PHASE_BUDGET),),
        )

        async def _probe() -> bool:
            return await _cleanup(cleanup_timeout=None)

        assert asyncio.run(_probe()) is True
        assert any(
            record.levelno >= logging.ERROR
            and "budget" in record.getMessage()
            for record in phase_log.records
        ), (
            "no ERROR record for the drifted budget table; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_shutdown_phase_names_match_the_budget_table(self) -> None:
        """``SHUTDOWN_PHASE_NAMES`` is the guard's spelling of the phase
        contract: it must name exactly the phases ``SHUTDOWN_PHASE_BUDGETS``
        budgets, so a phase added to one side and not the other fails here at
        test time rather than only inside ``shutdown_cleanup``."""
        assert set(dict(supervisor.SHUTDOWN_PHASE_BUDGETS)) == set(
            supervisor.SHUTDOWN_PHASE_NAMES
        )

    def test_every_budgeted_phase_is_dispatched_by_shutdown_cleanup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A phase added to ``SHUTDOWN_PHASE_BUDGETS`` and
        ``SHUTDOWN_PHASE_NAMES`` but not to ``shutdown_cleanup``'s body would
        have a budget and never execute - the name-set test above cannot see
        that. Spying on ``bounded_phase`` proves every budgeted phase is
        dispatched, in the table's order, on every cleanup."""
        seen: list[str] = []

        async def _spy(awaitable: Any, *, timeout: float, phase: str) -> bool:
            seen.append(phase)
            close = getattr(awaitable, "close", None)
            if close is not None:
                close()
            return True

        monkeypatch.setattr(supervisor, "bounded_phase", _spy)

        async def _probe() -> bool:
            return await _cleanup()

        assert asyncio.run(_probe()) is True
        assert seen == [name for name, _ in supervisor.SHUTDOWN_PHASE_BUDGETS], (
            f"shutdown_cleanup dispatched {seen}; the budget table orders "
            f"{[n for n, _ in supervisor.SHUTDOWN_PHASE_BUDGETS]}"
        )

    def test_phase_budgets_over_the_documented_worst_case_are_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Raising one phase's budget past the summed worst case would let
        systemd SIGKILL the daemon before it reports - the runtime refuses
        the drift the budget-contract test also pins."""
        inflated = tuple(
            (name, DEFAULT_CLEANUP_TIMEOUT_SECONDS * 30)
            for name, _ in supervisor.SHUTDOWN_PHASE_BUDGETS
        )
        monkeypatch.setattr(supervisor, "SHUTDOWN_PHASE_BUDGETS", inflated)

        with pytest.raises(ValueError, match="worst case"):
            supervisor.validate_shutdown_budgets(
                drain_timeout=DRAIN_BUDGET, cleanup_timeout=None
            )


class TestSuperviseLoopTasks:
    def test_a_crashed_loop_propagates_and_stops_the_watch(self) -> None:
        async def _crash() -> None:
            raise RuntimeError("loop exploded")

        async def _idle() -> None:
            await asyncio.sleep(3600)

        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            crashed = asyncio.ensure_future(_crash())
            idle = asyncio.ensure_future(_idle())
            stop_waiter = asyncio.ensure_future(coordinator.wait())
            with pytest.raises(RuntimeError, match="loop exploded"):
                await supervisor.supervise_loop_tasks(
                    (crashed, idle), stop_waiter, coordinator
                )
            for task in (idle, stop_waiter):
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        asyncio.run(_probe())

    def test_a_second_crashed_loop_in_the_same_batch_is_retrieved(self) -> None:
        """Two loops crashing in one ``wait`` batch: the first propagates, and
        the other's exception must be retrieved too - an unretrieved task
        exception surfaces as a "never retrieved" warning at shutdown."""

        async def _crash(message: str) -> None:
            raise RuntimeError(message)

        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            first = asyncio.ensure_future(_crash("first exploded"))
            second = asyncio.ensure_future(_crash("second exploded"))
            stop_waiter = asyncio.ensure_future(coordinator.wait())
            with pytest.raises(RuntimeError):
                await supervisor.supervise_loop_tasks(
                    (first, second), stop_waiter, coordinator
                )
            assert first._log_traceback is False
            assert second._log_traceback is False
            stop_waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop_waiter

        asyncio.run(_probe())

    def test_shutdown_stops_the_watch_without_a_crash(self) -> None:
        async def _idle() -> None:
            await asyncio.sleep(3600)

        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            idle = asyncio.ensure_future(_idle())
            stop_waiter = asyncio.ensure_future(coordinator.wait())
            watcher = asyncio.ensure_future(
                supervisor.supervise_loop_tasks((idle,), stop_waiter, coordinator)
            )
            coordinator.request("test_stop")
            await asyncio.wait_for(watcher, timeout=1.0)
            idle.cancel()
            stop_waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await idle
            with pytest.raises(asyncio.CancelledError):
                await stop_waiter

        asyncio.run(_probe())

    def test_a_loop_that_crashed_as_the_stop_landed_still_raises(self) -> None:
        """A crash finishing in the same instant ``shutdown.requested`` flips
        must not be dropped: the watch drains the already-done tasks once
        after the loop exits, so the run reports the crash, not ``EXIT_OK``."""

        async def _crash() -> None:
            raise RuntimeError("loop exploded at stop")

        async def _idle() -> None:
            await asyncio.sleep(3600)

        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            crashed = asyncio.ensure_future(_crash())
            idle = asyncio.ensure_future(_idle())
            stop_waiter = asyncio.ensure_future(coordinator.wait())
            await asyncio.sleep(0)  # let the crash land before the stop
            coordinator.request("test_stop")
            with pytest.raises(RuntimeError, match="loop exploded at stop"):
                await supervisor.supervise_loop_tasks(
                    (crashed, idle), stop_waiter, coordinator
                )
            idle.cancel()
            with pytest.raises(asyncio.CancelledError):
                await idle
            await stop_waiter  # it completed when the stop was requested

        asyncio.run(_probe())

    def test_a_cancelled_loop_task_still_raises_cancelled_error(self) -> None:
        """``supervise_loop_tasks`` catches ``BaseException`` only to drain
        the done batch before re-raising - the exception object is raised
        unchanged, so a cancelled worker loop reaches the caller as
        ``CancelledError`` (the clean-cancel path), never wrapped or
        converted into a crash."""

        async def _idle() -> None:
            await asyncio.sleep(3600)

        async def _probe() -> None:
            coordinator = _new_coordinator()
            coordinator.bind(asyncio.get_running_loop())
            cancelled = asyncio.ensure_future(_idle())
            idle = asyncio.ensure_future(_idle())
            stop_waiter = asyncio.ensure_future(coordinator.wait())
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await supervisor.supervise_loop_tasks(
                    (cancelled, idle), stop_waiter, coordinator
                )
            idle.cancel()
            with pytest.raises(asyncio.CancelledError):
                await idle
            stop_waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop_waiter

        asyncio.run(_probe())


class TestWorkerJoin:
    def test_join_default_executor_raises_worker_join_timeout(self) -> None:
        """A worker thread that never returns must not hold the join open."""
        release = threading.Event()

        async def _probe() -> None:
            # The worker thread parks on the event for good; the join must give
            # up on it instead of waiting for the thread to return.
            worker = asyncio.ensure_future(asyncio.to_thread(release.wait))
            await asyncio.sleep(0.05)
            try:
                with pytest.raises(supervisor.WorkerJoinTimeout):
                    supervisor.join_default_executor(0.05)
            finally:
                release.set()
                await worker

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_probe())
        finally:
            release.set()
            loop.close()

    def test_a_loop_without_a_default_executor_fails_closed(
        self, phase_log: _PhaseLogCapture
    ) -> None:
        """A foreign loop object has no ``_default_executor`` to join, so the
        worker join cannot verify the workers are done. Releasing the lock
        unverified is the overlap it exists to prevent, so the join raises
        ``WorkerJoinTimeout`` - the lock stays held until the OS releases it -
        and the skip is loud, not silent."""

        async def _probe() -> None:
            loop = asyncio.get_running_loop()
            # CPython's loop always carries the attribute (``None`` until the
            # first ``to_thread``); deleting it simulates a foreign loop. It is
            # restored before the runner closes the loop, which reads it too.
            delattr(loop, "_default_executor")
            try:
                with pytest.raises(supervisor.WorkerJoinTimeout):
                    supervisor.join_default_executor(0.05)
            finally:
                loop._default_executor = None  # type: ignore[attr-defined]

        asyncio.run(_probe())
        assert any(
            record.levelno >= logging.ERROR
            and "worker" in record.getMessage().lower()
            for record in phase_log.records
        ), (
            "no ERROR record for the unverifiable join; "
            f"saw {[r.getMessage() for r in phase_log.records]}"
        )

    def test_require_verifiable_worker_join_accepts_the_running_loop(self) -> None:
        async def _probe() -> None:
            await supervisor.require_verifiable_worker_join()

        asyncio.run(_probe())

    def test_require_verifiable_worker_join_refuses_a_foreign_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A loop policy change (uvloop is in requirements, and its ``Loop``
        has no ``_default_executor`` - verified against the installed
        package) must fail once at ``run_daemon`` entry, not turn every
        graceful stop into a ``WorkerJoinTimeout`` that keeps the lock
        until process death."""

        class _ForeignLoop:
            pass

        _ForeignLoop.__module__ = "uvloop.loop"

        async def _probe() -> None:
            # Patched only around the check: the refusal lands before the
            # function's first ``await``, so the runner's own loop machinery
            # is never asked for a running loop it did not create.
            monkeypatch.setattr(
                asyncio, "get_running_loop", lambda: _ForeignLoop()
            )
            with pytest.raises(
                supervisor.WorkerJoinUnsupportedError, match="default executor"
            ):
                await supervisor.require_verifiable_worker_join()

        asyncio.run(_probe())

    def test_require_verifiable_worker_join_checks_the_attribute_not_the_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The contract is the executor attribute the join reads, not the
        loop's module name: a foreign-looking loop that lazily creates a
        working ``_default_executor`` passes, and an ``asyncio.*``-named loop
        without it is refused - the module-name heuristic could get both
        wrong."""

        class _ExecutorLoop:
            """Mimics CPython: ``_default_executor`` is ``None`` until the
            first ``run_in_executor(None, ...)`` populates it."""

            def __init__(self, real_loop: asyncio.AbstractEventLoop) -> None:
                self._real_loop = real_loop
                self._default_executor: Any = None

            async def run_in_executor(
                self, executor: Any, func: Any, *args: Any
            ) -> Any:
                if executor is None:
                    if self._default_executor is None:
                        self._default_executor = concurrent.futures.ThreadPoolExecutor(
                            max_workers=1
                        )
                    executor = self._default_executor
                return await self._real_loop.run_in_executor(executor, func, *args)

        _ExecutorLoop.__module__ = "uvloop.loop"

        class _AsyncioNamedLoop:
            pass

        _AsyncioNamedLoop.__module__ = "asyncio.base_events"

        async def _probe() -> None:
            real_loop = asyncio.get_running_loop()
            monkeypatch.setattr(
                asyncio,
                "get_running_loop",
                lambda: _ExecutorLoop(real_loop),
            )
            await supervisor.require_verifiable_worker_join()  # must not raise
            monkeypatch.setattr(
                asyncio, "get_running_loop", lambda: _AsyncioNamedLoop()
            )
            with pytest.raises(
                supervisor.WorkerJoinUnsupportedError, match="default executor"
            ):
                await supervisor.require_verifiable_worker_join()

        asyncio.run(_probe())

    def test_require_verifiable_worker_join_refuses_a_broken_executor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The attribute existing is not enough - its contents are the
        contract. A loop whose ``_default_executor`` is present but not a
        working executor must be refused at boot: discovering it at shutdown
        would mean the lock is already held and positions are open when the
        join fails closed."""

        class _BrokenExecutorLoop:
            _default_executor = object()  # present, but no submit/shutdown

            async def run_in_executor(
                self, executor: Any, func: Any, *args: Any
            ) -> Any:
                return None

        _BrokenExecutorLoop.__module__ = "asyncio.base_events"

        async def _probe() -> None:
            monkeypatch.setattr(
                asyncio, "get_running_loop", lambda: _BrokenExecutorLoop()
            )
            with pytest.raises(
                supervisor.WorkerJoinUnsupportedError,
                match="not a working executor",
            ):
                await supervisor.require_verifiable_worker_join()

        asyncio.run(_probe())

    def test_require_verifiable_worker_join_times_out_a_hung_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An executor that accepts work but never finishes it must not hang
        startup: the probe is bounded, and an overrun is the same fail-closed
        refusal as a missing executor - an operator gets a clear exit-5
        refusal, not a stuck process holding nothing."""

        class _HungExecutorLoop:
            _default_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1
            )

            async def run_in_executor(
                self, executor: Any, func: Any, *args: Any
            ) -> Any:
                await asyncio.sleep(3600)
                return None

        _HungExecutorLoop.__module__ = "asyncio.base_events"

        async def _probe() -> None:
            monkeypatch.setattr(
                asyncio, "get_running_loop", lambda: _HungExecutorLoop()
            )
            monkeypatch.setattr(
                supervisor, "WORKER_JOIN_STARTUP_PROBE_TIMEOUT_SECONDS", 0.05
            )
            with pytest.raises(
                supervisor.WorkerJoinUnsupportedError, match="did not finish"
            ):
                await supervisor.require_verifiable_worker_join()

        asyncio.run(_probe())

    def test_probe_timeout_env_override_tightens_the_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``TP_WORKER_JOIN_PROBE_TIMEOUT_SECONDS`` lets an operator widen
        the probe deadline on a slow host without a rebuild - and a value
        that tightens it below a slow-but-working probe refuses startup,
        proving the env is actually read."""

        class _SlowExecutorLoop:
            _default_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1
            )

            async def run_in_executor(
                self, executor: Any, func: Any, *args: Any
            ) -> Any:
                await asyncio.sleep(0.2)
                return None

        _SlowExecutorLoop.__module__ = "asyncio.base_events"

        async def _probe() -> None:
            monkeypatch.setattr(
                asyncio, "get_running_loop", lambda: _SlowExecutorLoop()
            )
            monkeypatch.setenv(
                supervisor.WORKER_JOIN_PROBE_TIMEOUT_ENV, "0.05"
            )
            with pytest.raises(
                supervisor.WorkerJoinUnsupportedError, match="did not finish"
            ):
                await supervisor.require_verifiable_worker_join()
            monkeypatch.setenv(
                supervisor.WORKER_JOIN_PROBE_TIMEOUT_ENV, "5"
            )
            await supervisor.require_verifiable_worker_join()  # must not raise

        asyncio.run(_probe())

    def test_probe_timeout_env_override_rejects_garbage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mistyped override must refuse startup (exit 5, not restart-
        looped), not silently fall back to the default or hang forever."""

        class _ExecutorLoop:
            _default_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1
            )

            async def run_in_executor(
                self, executor: Any, func: Any, *args: Any
            ) -> Any:
                return None

        _ExecutorLoop.__module__ = "asyncio.base_events"

        async def _probe() -> None:
            monkeypatch.setattr(
                asyncio, "get_running_loop", lambda: _ExecutorLoop()
            )
            monkeypatch.setenv(supervisor.WORKER_JOIN_PROBE_TIMEOUT_ENV, "soon")
            with pytest.raises(
                supervisor.WorkerJoinUnsupportedError,
                match=supervisor.WORKER_JOIN_PROBE_TIMEOUT_ENV,
            ):
                await supervisor.require_verifiable_worker_join()

        asyncio.run(_probe())

    def test_disconnect_adapter_is_checked_at_import_time(self) -> None:
        """The disconnect helper lives in this module, not ``daemon``:
        ``daemon`` imports this module, so a helper the shutdown phase needs
        on the far side of that import would need a function-local import
        resolved only at shutdown time - a rename would break every stop,
        not the import. ``daemon`` re-exports the same object, so its own
        call sites share one definition."""
        import live_runner.daemon as daemon

        assert daemon.disconnect_adapter is supervisor.disconnect_adapter


class TestLockPath:
    """The single-instance lock sits beside the file SQLAlchemy really opens."""

    def test_plain_absolute_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        db = tmp_path / "live.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db.as_posix()}")

        assert supervisor.daemon_lock_path() == db.with_name("live.db.lock")

    def test_relative_path_resolves_against_the_cwd(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABASE_URL", "sqlite:///rel-live.db")

        expected = (Path.cwd() / "rel-live.db").resolve().with_name("rel-live.db.lock")
        assert supervisor.daemon_lock_path() == expected

    @pytest.mark.skipif(
        os.name == "nt", reason="creating a symlink needs elevated privileges on Windows"
    )
    def test_symlink_to_the_db_resolves_to_the_real_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_db = tmp_path / "live.db"
        alias_db = tmp_path / "alias.db"
        alias_db.symlink_to(real_db)
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{alias_db.as_posix()}")

        assert supervisor.daemon_lock_path() == real_db.with_name("live.db.lock")

    def test_database_file_for_url_returns_the_resolved_file(
        self, tmp_path: Path
    ) -> None:
        """The resolver's own contract is a resolved path: callers comparing
        or auditing the file must see the real path, not the symlink alias.
        ``database_lock_path`` re-resolves downstream, but that does not
        excuse the resolver's own return value."""
        from shared.database import database_file_for_url

        real_db = tmp_path / "live.db"
        real_db.touch()
        alias_db = tmp_path / "alias.db"
        alias_db.symlink_to(real_db)

        resolved = database_file_for_url(f"sqlite:///{alias_db.as_posix()}")
        assert resolved == real_db.resolve()

    def test_file_uri_with_uri_mode(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        db = tmp_path / "live.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///file:{db.as_posix()}?uri=true")

        assert supervisor.daemon_lock_path() == db.with_name("live.db.lock")

    def test_file_uri_without_uri_mode_is_a_literal_filename(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``sqlite:///file:live.db`` without ``uri=true`` opens a file literally
        named ``file:live.db`` - the lock must sit beside THAT file."""
        monkeypatch.setenv("DATABASE_URL", "sqlite:///file:live.db")

        expected = Path("file:live.db").resolve().with_name("file:live.db.lock")
        assert supervisor.daemon_lock_path() == expected

    def test_database_file_for_url_refuses_a_non_sqlite_url_directly(self) -> None:
        """The fail-closed guard lives in ``database_file_for_url`` itself, not
        only in the ``live_db_path`` wrapper: a non-SQLite URL must raise, with
        credentials redacted from the message and the offending scheme named
        so the operator sees *why* it was refused."""
        from shared.database import DatabaseFileUnresolvableError, database_file_for_url

        with pytest.raises(DatabaseFileUnresolvableError) as excinfo:
            database_file_for_url("postgresql://user:pw@localhost/trading")
        message = str(excinfo.value)
        assert "pw" not in message
        assert "not a SQLite URL" in message
        assert "scheme" in message
        assert "postgresql" in message

    @pytest.mark.parametrize(
        "url",
        [
            "sqlite:///:memory:",
            "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true",
        ],
    )
    def test_database_file_for_url_names_in_memory_urls(
        self, url: str
    ) -> None:
        """An in-memory URL is refused with its own reason - "in-memory" - so
        an operator testing with ``:memory:`` is told the live daemon needs a
        file, not that the URL is malformed."""
        from shared.database import DatabaseFileUnresolvableError, database_file_for_url

        with pytest.raises(DatabaseFileUnresolvableError, match="in-memory SQLite"):
            database_file_for_url(url)

    def test_database_file_for_url_keeps_the_no_file_path_reason(
        self,
    ) -> None:
        """A bare ``sqlite://`` names no file for a different reason than
        ``:memory:``: the message must not call it in-memory."""
        from shared.database import DatabaseFileUnresolvableError, database_file_for_url

        with pytest.raises(DatabaseFileUnresolvableError) as excinfo:
            database_file_for_url("sqlite://")
        assert "no SQLite file path" in str(excinfo.value)
        assert "in-memory" not in str(excinfo.value)

    def test_engine_parity_divergence_refuses_at_resolution(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Runtime parity for plain paths: if SQLAlchemy's parser ever hands
        the driver a different filename than this resolver computed, startup
        refuses rather than placing the single-instance lock beside a file
        the daemon is not trading."""
        import shared.database as database
        from shared.database import (
            DatabaseFileUnresolvableError,
            database_file_for_url,
        )

        class _DivergentURL:
            database = "/somewhere/else.db"

        monkeypatch.setattr(database, "make_url", lambda url: _DivergentURL())
        with pytest.raises(
            DatabaseFileUnresolvableError, match="hands the driver"
        ):
            database_file_for_url("sqlite:////tmp/real.db")

    def test_engine_parity_parse_failure_names_the_parse_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When ``make_url`` itself cannot parse the URL the refusal must say
        the parser failed - not claim it handed the driver a different
        filename, which would send the operator chasing a divergence that
        does not exist."""
        import shared.database as database
        from shared.database import (
            DatabaseFileUnresolvableError,
            database_file_for_url,
        )

        def _boom(url: str) -> None:
            raise ValueError("bad url")

        monkeypatch.setattr(database, "make_url", _boom)
        with pytest.raises(
            DatabaseFileUnresolvableError, match="could not be parsed"
        ) as excinfo:
            database_file_for_url("sqlite:////tmp/real.db")
        assert excinfo.value.__cause__ is not None

    def test_file_uri_spellings_skip_the_make_url_parity_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``file:`` URIs are exempt from the ``make_url`` comparison: this
        resolver decodes them the way the driver does, which ``make_url``
        deliberately does not - the engine-parity tests are their
        enforcement."""
        import shared.database as database
        from shared.database import database_file_for_url

        class _DivergentURL:
            database = "file:anything-at-all"

        monkeypatch.setattr(database, "make_url", lambda url: _DivergentURL())
        target = tmp_path / "uri target.db"
        url = f"sqlite:///file:{target}?uri=true"
        assert database_file_for_url(url) == target.resolve()

    def test_a_non_localhost_file_uri_authority_is_refused(self) -> None:
        """``file://evil.example.com/db.db?uri=true`` names no local file:
        SQLite itself refuses non-localhost authorities, so the resolver must
        not invent ``/db.db`` for the lock to sit beside - and the refusal
        names the authority as the cause, not a generic missing path."""
        from shared.database import DatabaseFileUnresolvableError, database_file_for_url

        with pytest.raises(DatabaseFileUnresolvableError, match="authority"):
            database_file_for_url(
                "sqlite:///file://evil.example.com/db.db?uri=true"
            )

    def test_database_lock_path_resolves_a_symlinked_database(
        self, tmp_path: Path
    ) -> None:
        """``database_lock_path`` canonicalises itself: a symlinked database
        path must select the real file's lock, not a second lock beside the
        alias."""
        from shared.database import database_lock_path

        real = tmp_path / "real.db"
        real.touch()
        alias = tmp_path / "alias.db"
        alias.symlink_to(real)

        assert database_lock_path(alias) == real.with_name("real.db.lock")

    @pytest.mark.parametrize(
        "url",
        [
            "sqlite://",
            "sqlite:///:memory:",
            "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true",
            "postgresql://user:pw@localhost/trading",
        ],
    )
    def test_a_url_with_no_unambiguous_file_refuses(
        self, url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail closed: a guessed lock path would exclude nobody."""
        from shared.database import DatabaseFileUnresolvableError

        monkeypatch.setenv("DATABASE_URL", url)
        with pytest.raises(DatabaseFileUnresolvableError):
            supervisor.daemon_lock_path()


class TestRunDaemonRefusal:
    """``run_daemon`` fails closed on a ``DATABASE_URL`` naming no file."""

    def test_an_unresolvable_url_refuses_before_any_lock(
        self, phase_log: _PhaseLogCapture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refusal is logged and the error propagates: ``daemon.main``
        re-raises it and ``daemon_cli`` maps it to ``EXIT_START_REFUSED`` -
        a misconfiguration is loud, not a guess and not a crash."""
        import live_runner.daemon as daemon
        from shared.database import DatabaseFileUnresolvableError

        monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/trading")
        with pytest.raises(DatabaseFileUnresolvableError):
            asyncio.run(daemon.run_daemon())
        assert any(
            "Refusing to start" in record.getMessage()
            for record in phase_log.records
        ), "the refusal must reach the operator log"

    def test_an_out_of_range_worker_join_timeout_refuses_before_the_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``run_daemon`` validates the worker-join override at entry, like the
        drain and cleanup budgets - before the lock, so a bad override can
        never mask an in-flight crash from the shutdown ``finally``."""
        import live_runner.daemon as daemon

        monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
        with pytest.raises(ValueError, match="worker_join_timeout"):
            asyncio.run(
                daemon.run_daemon(
                    worker_join_timeout_seconds=WORKER_JOIN_TIMEOUT_SECONDS + 1
                )
            )

    def test_a_drifted_phase_budget_table_refuses_before_the_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The phase table is validated at entry like the numeric budgets: a
        drifted ``SHUTDOWN_PHASE_BUDGETS`` must fail before the lock, never
        from inside the shutdown ``finally`` where it could mask a crash and
        skip the drain."""
        import live_runner.daemon as daemon

        inflated = tuple(
            (name, DEFAULT_CLEANUP_TIMEOUT_SECONDS * 30)
            for name, _ in supervisor.SHUTDOWN_PHASE_BUDGETS
        )
        monkeypatch.setattr(supervisor, "SHUTDOWN_PHASE_BUDGETS", inflated)
        with pytest.raises(ValueError, match="worst case"):
            asyncio.run(daemon.run_daemon())

    def test_run_daemon_locked_validates_budgets_before_starting(self) -> None:
        """``_run_daemon_locked`` repeats the budget validation for callers
        that reach it directly: a bad override fails before accounts are
        loaded or any service starts."""
        import live_runner.daemon as daemon

        async def _probe() -> None:
            with pytest.raises(ValueError, match="drain_timeout"):
                await daemon._run_daemon_locked(
                    drain_timeout_seconds=DEFAULT_DRAIN_TIMEOUT_SECONDS + 1,
                    install_signal_handlers=False,
                )

        asyncio.run(_probe())


class TestEngineParity:
    """The resolved path must equal the file the engine actually creates.

    ``file:`` URIs are the deliberate exemption from the startup
    ``make_url`` parity check in ``shared.database.database_file_for_url``:
    the resolver decodes them the way the sqlite driver does, which
    ``make_url`` deliberately does not - comparing the two would
    false-positive. This class is their enforcement instead: every pinned
    spelling here creates a real engine and asserts the lock sits beside
    the file SQLite really opens.
    """

    @pytest.mark.parametrize(
        "url_template",
        [
            "sqlite:///{name}.db",
            "sqlite+pysqlite:///{name}.db",
            "sqlite:///file:{name}.db?uri=true",
            "sqlite:///{name}.db?timeout=30",
            # Driver-prefixed spelling keeps ``%XX`` verbatim too: the
            # dialect prefix changes nothing about filename handling.
            "sqlite+pysqlite:///{name}%20enc.db",
            # ``#`` stays verbatim in a plain path even when the query carries
            # ``uri=true``: the flag only matters behind a ``file:`` prefix.
            "sqlite:///{name}#frag.db?uri=true",
            # ``uri=true`` without a ``file:`` prefix changes nothing either:
            # the driver still hands ``%XX`` to the filesystem verbatim.
            "sqlite:///{name}%20enc.db?uri=true",
        ],
    )
    def test_lock_path_matches_the_file_the_engine_creates(
        self, url_template: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sqlalchemy import create_engine, text

        from shared.database import database_file_for_url

        monkeypatch.chdir(tmp_path)
        url = url_template.format(name="parity")
        engine = create_engine(url, connect_args={"check_same_thread": False})
        try:
            with engine.connect() as conn:
                conn.execute(text("CREATE TABLE t (x INTEGER)"))
                conn.commit()
        finally:
            engine.dispose()
        created = [p for p in tmp_path.iterdir() if p.is_file()]
        assert len(created) == 1, f"engine created {created} for {url}"
        assert database_file_for_url(url) == created[0].resolve()

    def test_percent_encoding_is_not_decoded_for_plain_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SQLAlchemy hands ``my%20db.db`` to SQLite verbatim: the file on disk
        keeps the percent signs, so the lock must too."""
        from sqlalchemy import create_engine, text

        from shared.database import database_file_for_url

        monkeypatch.chdir(tmp_path)
        url = "sqlite:///my%20db.db"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        try:
            with engine.connect() as conn:
                conn.execute(text("CREATE TABLE t (x INTEGER)"))
                conn.commit()
        finally:
            engine.dispose()
        assert (tmp_path / "my%20db.db").is_file()
        assert database_file_for_url(url) == (tmp_path / "my%20db.db").resolve()

    def test_percent_encoding_is_decoded_inside_a_file_uri(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In ``uri=true`` mode SQLite itself decodes ``%20`` in the filename."""
        from sqlalchemy import create_engine, text

        from shared.database import database_file_for_url

        monkeypatch.chdir(tmp_path)
        url = "sqlite:///file:my%20uri.db?uri=true"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        try:
            with engine.connect() as conn:
                conn.execute(text("CREATE TABLE t (x INTEGER)"))
                conn.commit()
        finally:
            engine.dispose()
        assert (tmp_path / "my uri.db").is_file()
        assert database_file_for_url(url) == (tmp_path / "my uri.db").resolve()

    def test_hash_is_part_of_a_plain_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``#`` is not URL syntax to the SQLite driver: ``db#x.db`` is the
        literal filename, so the lock must sit beside THAT file."""
        from sqlalchemy import create_engine, text

        from shared.database import database_file_for_url

        monkeypatch.chdir(tmp_path)
        url = "sqlite:///hash#frag.db"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        try:
            with engine.connect() as conn:
                conn.execute(text("CREATE TABLE t (x INTEGER)"))
                conn.commit()
        finally:
            engine.dispose()
        assert (tmp_path / "hash#frag.db").is_file()
        assert database_file_for_url(url) == (tmp_path / "hash#frag.db").resolve()

    def test_hash_truncates_a_file_uri_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inside a ``file:`` URI in ``uri=true`` mode SQLite treats ``#`` as a
        fragment delimiter: ``file:hash#frag.db`` opens ``hash``."""
        from sqlalchemy import create_engine, text

        from shared.database import database_file_for_url

        monkeypatch.chdir(tmp_path)
        url = "sqlite:///file:hash#frag.db?uri=true"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        try:
            with engine.connect() as conn:
                conn.execute(text("CREATE TABLE t (x INTEGER)"))
                conn.commit()
        finally:
            engine.dispose()
        assert (tmp_path / "hash").is_file()
        assert database_file_for_url(url) == (tmp_path / "hash").resolve()

    def test_hash_is_verbatim_in_a_literal_file_prefix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``uri=true`` the ``file:`` prefix is part of the literal
        filename, ``#`` included: the engine opens ``file:lit#x.db``."""
        from sqlalchemy import create_engine, text

        from shared.database import database_file_for_url

        monkeypatch.chdir(tmp_path)
        url = "sqlite:///file:lit#x.db"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        try:
            with engine.connect() as conn:
                conn.execute(text("CREATE TABLE t (x INTEGER)"))
                conn.commit()
        finally:
            engine.dispose()
        assert (tmp_path / "file:lit#x.db").is_file()
        assert database_file_for_url(url) == (tmp_path / "file:lit#x.db").resolve()
