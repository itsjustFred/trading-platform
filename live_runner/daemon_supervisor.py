"""The live daemon's lifecycle supervisor: supervision and the ordered shutdown.

Improvement-run G21: the daemon's lifecycle used to be spread across
``live_runner.daemon`` - the loop that watches the worker tasks, the ordered
shutdown phases, the worker-thread join and the single-instance lock path.
This module owns all of it so the lifecycle has one home and one place where
every wait is bounded:

* :func:`supervise_loop_tasks` is the supervision loop: it watches the daemon's
  worker loops and re-raises the first crash, exactly like the ``gather`` it
  replaced.
* :func:`shutdown_cleanup` is the ordered shutdown. The drain comes first,
  then the six phases in :data:`SHUTDOWN_PHASE_BUDGETS` order, each under its
  own named budget. A phase that overruns is logged at ERROR with its name and
  elapsed time and the shutdown goes on to the next phase; the run reports
  ``False`` so the daemon exits ``EXIT_CLEANUP_TIMEOUT``.
* :func:`join_default_executor` is the writer-thread phase: worker threads
  still running after ``WORKER_JOIN_TIMEOUT_SECONDS`` raise
  :class:`WorkerJoinTimeout` and the single-instance lock stays held - a
  worker that may still write must never share the database with the next
  daemon. It reads CPython's private ``_default_executor`` to find the
  ``to_thread`` pool: production runs CPython only (an assumption, not an
  enforced constraint), and a foreign loop fails closed the same way - the
  join cannot verify its workers are done, so the lock stays held rather
  than releasing unverified. The check/join pair assumes a loop whose
  ``run_in_executor(None, ...)`` pool *is* the ``_default_executor``
  attribute - true for CPython. A foreign loop that populated
  ``_default_executor`` with a pool its ``to_thread`` does not use would
  pass the attribute check yet fail the join at shutdown (exit 4 instead
  of the startup exit 5); settling that needs a foreign-loop test matrix,
  which is why uvloop stays out of the supported set.
* :func:`daemon_lock_path` derives the lock file from the database file
  ``shared.db.core.live_db_path`` resolves - the file SQLAlchemy really
  opens - and refuses URLs that name no file unambiguously.
* :func:`sync_services_loop` is the service-sync supervision loop.

What deliberately stays in ``live_runner.daemon``: the worker loops themselves
(``sync_deployments_loop``, ``_poll_balances``, ``_backfill_commissions_loop``
and the trailing/reconciliation/internal loops it starts). They are the
supervised work, not the supervision, and they close over daemon-private
helpers - moving them verbatim is a separate, larger split.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Awaitable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from live_runner.base_adapter import BaseLiveAdapter, adapter_implements
from live_runner.broker_order_conflicts import enforce_broker_order_conflict_halts
from live_runner.shutdown import (
    CLEANUP_PHASE_COUNT,
    DEFAULT_CLEANUP_TIMEOUT_SECONDS,
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    WORKER_JOIN_TIMEOUT_SECONDS,
    ShutdownCoordinator,
    release_twisted_reactor_threads_bounded,
)
from live_runner.signal_archive import get_signal_archive
from shared.db.core import database_lock_path, live_db_path
from shared.logging import get_logger
from shared.services_store import list_services

if TYPE_CHECKING:
    from scheduler.scheduler import ServiceScheduler

logger = get_logger("live-runner")


def daemon_lock_path() -> Path:
    """The single-instance lock file: a sibling of the SQLite file this daemon trades (#310).

    Resolved through ``shared.db.core.live_db_path`` and
    ``shared.db.core.database_lock_path`` - the file SQLAlchemy really opens
    (``DATABASE_URL`` when it names a SQLite file, ``DATA_DIR/backtests.db`` when no
    ``DATABASE_URL`` is set), already canonicalised through ``realpath`` so a symlinked
    database or data directory selects one lock, not two. A ``DATABASE_URL`` that names no
    file unambiguously raises ``DatabaseFileUnresolvableError``: the daemon refuses to start
    rather than take a lock beside a database it is not trading.
    """
    return database_lock_path(live_db_path())


# ---------------------------------------------------------------------------
# Named per-phase shutdown budgets (G21)
#
# Every phase of the ordered shutdown gets its own explicit budget, declared
# once here. ``shutdown_cleanup``'s ``cleanup_timeout`` argument is the uniform
# override tests and embedders use to scale the whole sequence down; ``None``
# (the ``run_daemon`` default) means these named budgets apply. The values are
# all ``DEFAULT_CLEANUP_TIMEOUT_SECONDS`` today - what changed is that each
# phase's deadline is now a named constant in one place, so a phase can be
# given its own budget without touching the arithmetic in
# ``live_runner.shutdown.WORST_CASE_SHUTDOWN_SECONDS`` - but only in the same
# change that updates the runbook and ``tests/test_shutdown_budget_contract.py``,
# which count one ``DEFAULT_CLEANUP_TIMEOUT_SECONDS`` per phase.
# ---------------------------------------------------------------------------

#: Budget for cancelling the daemon's worker loops (deployment sync, service
#: sync, balance poller, trailing stops, commission backfill, broker
#: reconciliation, internal strategies).
CANCEL_LOOPS_BUDGET_SECONDS = DEFAULT_CLEANUP_TIMEOUT_SECONDS
#: Budget for cancelling the per-account listener tasks.
CANCEL_LISTENERS_BUDGET_SECONDS = DEFAULT_CLEANUP_TIMEOUT_SECONDS
#: Budget for ``ServiceScheduler.stop``.
STOP_SCHEDULER_BUDGET_SECONDS = DEFAULT_CLEANUP_TIMEOUT_SECONDS
#: Budget for disconnecting every broker adapter concurrently.
DISCONNECT_ADAPTERS_BUDGET_SECONDS = DEFAULT_CLEANUP_TIMEOUT_SECONDS
#: Budget for flushing and closing the raw-signal archive.
CLOSE_ARCHIVE_BUDGET_SECONDS = DEFAULT_CLEANUP_TIMEOUT_SECONDS
#: The deadline handed to ``SignalArchive.close`` inside the close_archive
#: phase - deliberately tighter than the phase budget, which stays the
#: outer bound if the archive ignores it.
CLOSE_ARCHIVE_INNER_DEADLINE_SECONDS = 5.0
#: Budget for releasing the Twisted reactor's thread pool (cTrader).
RELEASE_REACTOR_BUDGET_SECONDS = DEFAULT_CLEANUP_TIMEOUT_SECONDS

#: Sentinel for ``getattr(loop, "_default_executor", ...)``: distinguishes
#: "foreign loop, attribute absent" (fail closed) from "CPython, executor
#: not created yet" (``None``, nothing to join).
_EXECUTOR_ATTRIBUTE_MISSING = object()

#: The ordered shutdown phases and their budgets: name -> seconds. The order
#: is the contract - ``tests/test_shutdown_budget_contract.py`` pins it, and
#: pins the values against ``WORST_CASE_SHUTDOWN_SECONDS``.
SHUTDOWN_PHASE_BUDGETS: tuple[tuple[str, float], ...] = (
    ("cancel_loops", CANCEL_LOOPS_BUDGET_SECONDS),
    ("cancel_listeners", CANCEL_LISTENERS_BUDGET_SECONDS),
    ("stop_scheduler", STOP_SCHEDULER_BUDGET_SECONDS),
    ("disconnect_adapters", DISCONNECT_ADAPTERS_BUDGET_SECONDS),
    ("close_archive", CLOSE_ARCHIVE_BUDGET_SECONDS),
    ("release_reactor", RELEASE_REACTOR_BUDGET_SECONDS),
)

#: The phase names ``shutdown_cleanup`` looks up in the budgets mapping -
#: the guard's spelling of the phase contract, an independent list from the
#: :data:`SHUTDOWN_PHASE_BUDGETS` table keys kept as a module constant so
#: ``test_shutdown_phase_names_match_the_budget_table`` can pin the two
#: spellings against each other at test time. Deriving the guard's expected
#: set from ``SHUTDOWN_PHASE_BUDGETS`` itself would make the check
#: tautological: a renamed phase would pass validation and then fail as a
#: ``KeyError`` halfway through the sequence, after the drain.
SHUTDOWN_PHASE_NAMES: frozenset[str] = frozenset(
    {
        "cancel_loops",
        "cancel_listeners",
        "stop_scheduler",
        "disconnect_adapters",
        "close_archive",
        "release_reactor",
    }
)


def shutdown_phase_budgets(cleanup_timeout: float | None) -> dict[str, float]:
    """The per-phase budget mapping :func:`shutdown_cleanup` spends.

    Built at call time so a scaled :data:`SHUTDOWN_PHASE_BUDGETS` (tests,
    embedders) is honoured. The table is validated here - phase names and
    summed worst case - so :func:`validate_shutdown_budgets` refuses a
    drifted table at ``run_daemon`` entry, before the lock and long before
    the shutdown ``finally``: a ``ValueError`` raised inside that ``finally``
    would mask an in-flight crash and skip the drain. The name check is
    deliberately *not* derived from ``SHUTDOWN_PHASE_BUDGETS``: ``budgets``
    is built from that table, so comparing it to itself would be
    tautological - :data:`SHUTDOWN_PHASE_NAMES` is the second spelling the
    literal ``budgets[...]`` lookups in ``shutdown_cleanup`` rely on, and
    ``test_shutdown_phase_names_match_the_budget_table`` pins the two
    spellings together.
    """
    budgets = (
        dict(SHUTDOWN_PHASE_BUDGETS)
        if cleanup_timeout is None
        else {name: cleanup_timeout for name, _ in SHUTDOWN_PHASE_BUDGETS}
    )
    if set(budgets) != SHUTDOWN_PHASE_NAMES:
        raise ShutdownBudgetError(
            "shutdown phase budgets out of sync with shutdown_cleanup: "
            f"{sorted(budgets)}"
        )
    worst_case = CLEANUP_PHASE_COUNT * DEFAULT_CLEANUP_TIMEOUT_SECONDS
    total = sum(budgets.values())
    if total > worst_case:
        raise ShutdownBudgetError(
            f"shutdown phase budgets sum to {total}s, over the documented "
            f"worst case of {worst_case}s; a larger per-phase budget needs "
            "``TimeoutStopSec``, the runbook and the budget contract raised "
            "together, or systemd SIGKILLs the daemon before it reports"
        )
    return budgets


def validate_shutdown_budgets(
    *,
    drain_timeout: float,
    cleanup_timeout: float | None,
    worker_join_timeout: float | None = None,
) -> None:
    """Refuse shutdown budgets that cannot honour the documented worst case.

    Both budgets may only *shrink* the runbook's figures: a larger drain or
    per-phase budget would push a real shutdown past ``TimeoutStopSec``, so
    systemd SIGKILLs the daemon before the exit code - the record that a
    broker outcome was left unknown - reaches the journal, and ``0`` would
    fail every wait instantly. ``run_daemon`` calls this at entry so a bad
    override fails before the run (never masking an in-flight crash from the
    shutdown ``finally``); :func:`shutdown_cleanup` calls it again for
    direct callers. ``worker_join_timeout`` is the one budget
    ``shutdown_cleanup`` does not spend itself - ``run_daemon`` passes the
    override it will hand to :func:`join_default_executor`.
    """
    if not 0 < drain_timeout <= DEFAULT_DRAIN_TIMEOUT_SECONDS:
        raise ShutdownBudgetError(
            "drain_timeout may only shrink the documented drain budget "
            f"(0 < drain_timeout <= {DEFAULT_DRAIN_TIMEOUT_SECONDS}); "
            f"got {drain_timeout!r}"
        )
    if cleanup_timeout is not None and not (
        0 < cleanup_timeout <= DEFAULT_CLEANUP_TIMEOUT_SECONDS
    ):
        raise ShutdownBudgetError(
            "cleanup_timeout may only shrink the documented per-phase budget "
            f"(0 < cleanup_timeout <= {DEFAULT_CLEANUP_TIMEOUT_SECONDS}); "
            f"got {cleanup_timeout!r}"
        )
    if worker_join_timeout is not None and not (
        0 < worker_join_timeout <= WORKER_JOIN_TIMEOUT_SECONDS
    ):
        raise ShutdownBudgetError(
            "worker_join_timeout may only shrink the documented worker-join "
            f"budget (0 < worker_join_timeout <= {WORKER_JOIN_TIMEOUT_SECONDS}); "
            f"got {worker_join_timeout!r}"
        )
    # The phase table is part of the same contract: refuse a drifted or
    # over-budget table here, at entry - ``run_daemon`` and
    # ``_run_daemon_locked`` both call this before their ``try``/``finally`` -
    # so it can never raise from inside the shutdown ``finally`` and mask an
    # in-flight crash or skip the drain.
    shutdown_phase_budgets(cleanup_timeout)


async def bounded_phase(
    awaitable: Awaitable[object], *, timeout: float, phase: str
) -> bool:
    """Run one cleanup phase with a deadline; never raises. False = failed/timed out.

    The phase runs as its own task and the deadline is a bounded ``wait`` on it,
    not an ``asyncio.timeout`` around the ``await``: a coroutine that swallows the
    cancellation the timeout delivers would otherwise keep the cleanup - and with
    it the exit code - waiting past the documented budget. A phase still running
    at the deadline is cancelled and abandoned, and its eventual outcome is
    retrieved so it cannot surface as a stray "never retrieved" warning.

    Every outcome is logged at ERROR with the phase name and the elapsed time,
    so an operator can see which phase overran and by how much.
    """
    started = time.monotonic()
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    elapsed = time.monotonic() - started
    timing = {
        "phase": phase,
        "timeout_seconds": timeout,
        "elapsed_seconds": round(elapsed, 3),
    }
    if not done:
        task.cancel()
        task.add_done_callback(lambda finished: _retrieve_abandoned_phase(finished, phase))
        logger.error("Shutdown phase timed out", extra={"data": timing})
        return False
    if task.cancelled():
        logger.error("Shutdown phase was cancelled", extra={"data": timing})
        return False
    error = task.exception()
    if error is None:
        return True
    if isinstance(error, TimeoutError):
        # The phase bounded its own wait and reported the timeout (this is what
        # ``cancel_and_wait`` and the bounded reactor release do), so it is
        # recorded as a timeout rather than as a crash. ``cancel_and_wait``
        # chains a task's crash onto that timeout (``raise ... from
        # failures[0]``): the verdict stays the timeout, but the cause's
        # traceback is logged too, or the crash would be invisible behind
        # the timeout line.
        logger.error("Shutdown phase timed out", extra={"data": timing})
        if error.__cause__ is not None:
            logger.error(
                "Shutdown phase timed out with a chained failure",
                extra={"data": {**timing, "error": str(error.__cause__)}},
                exc_info=error.__cause__,
            )
        return False
    logger.error(
        "Shutdown phase failed",
        extra={"data": {**timing, "error": str(error)}},
        exc_info=error,
    )
    return False


def _retrieve_abandoned_phase(task: asyncio.Task[object], phase: str) -> None:
    """Retrieve an abandoned phase's outcome; never let it escape silently."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "An abandoned shutdown phase ended with an error",
            extra={"data": {"phase": phase, "error": str(error)}},
            exc_info=error,
        )


async def cancel_and_wait(tasks: Iterable[asyncio.Task[None]], *, timeout: float) -> None:
    """Cancel every task and wait for the cancels, at most ``timeout``.

    The wait must carry its own deadline: ``asyncio.gather`` cannot be timed out
    from outside. A task that ignores its cancellation keeps the gather - and the
    coroutine awaiting it - alive, so a deadline put on *this* wait never fires.
    That is exactly the unbounded cleanup the shutdown budget rules out, so the
    deadline lives in the wait itself: what is still unfinished at the end gets a
    second cancel and is reported with ``TimeoutError``, which the caller records
    as a timed-out phase.

    Nothing here sends broker work: the tasks are cancelled, so whatever they
    were doing stops (a broker request already in flight is drained before this
    phase, and none can start after the stop flag).
    """
    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    if not pending:
        return
    done, unfinished = await asyncio.wait(pending, timeout=timeout)
    failures: list[BaseException] = []
    for task in done:
        # Retrieve whatever ended the task so a crashed loop is not an unretrieved
        # exception at interpreter shutdown. A task that was cancelled ends
        # cancelled, which is not reported.
        if task.cancelled():
            continue
        error = task.exception()
        if error is not None:
            logger.error("A task ended with an error during shutdown", exc_info=error)
            failures.append(error)
    for task in unfinished:
        # A second cancel: the first was ignored, and this phase is over.
        task.cancel()
    if unfinished:
        timeout_error = TimeoutError(
            f"{len(unfinished)} task(s) did not finish after being cancelled"
        )
        if failures:
            # Tasks that failed AND tasks that ignored the cancel are both
            # real: the timeout is the phase's verdict, but the failure must
            # not be discarded - chain it so the crash stays visible.
            raise timeout_error from failures[0]
        raise timeout_error
    if failures:
        # A loop or listener that ended in an error while it was being cancelled
        # did not stop cleanly, so the shutdown must not report a clean exit.
        raise failures[0]


async def disconnect_adapter(
    adapter: BaseLiveAdapter,
    *,
    account_id: str,
    reason: str,
) -> bool:
    """Disconnect one adapter. Returns ``False`` if the disconnect failed.

    A failure is logged here and reported to the caller: the deployment sync
    path only wants the log, while the shutdown counts it as a failed phase (a
    session that did not close is not a clean stop).

    Lives in this module, not ``live_runner.daemon``: ``daemon`` imports this
    module, so a helper the shutdown phase needs cannot live on the far side
    of that import without a function-local import that is only resolved at
    shutdown time - a rename would then break every stop, not the import.
    """
    if not adapter_implements(adapter, BaseLiveAdapter.disconnect):
        # ``disconnect`` is abstract on ``BaseLiveAdapter``, so this is only
        # reachable for a duck-typed adapter that never implemented it - and
        # a session that cannot be closed is NOT a clean stop: reporting
        # success here would leave the broker connection open while the
        # shutdown phase claims it closed.
        logger.error(
            "Adapter has no disconnect implementation; its broker session "
            "cannot be verified closed",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                    "reason": reason,
                }
            },
        )
        return False
    try:
        result = adapter.disconnect()
        if inspect.isawaitable(result):
            await result
    except NotImplementedError as exc:
        # A contract violation, not a transient failure: the override exists
        # but refuses to run, so the session's state is as unverifiable as a
        # missing method - ERROR like that branch, not a WARNING.
        logger.error(
            "Adapter disconnect is not implemented; its broker session "
            "cannot be verified closed",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                    "reason": reason,
                    "error": str(exc),
                }
            },
        )
        return False
    except Exception as exc:  # except-kind: loop-survival
        logger.warning(
            "Adapter disconnect failed",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                    "reason": reason,
                    "error": str(exc),
                }
            },
        )
        return False
    return True


async def shutdown_cleanup(
    *,
    loop_tasks: tuple[asyncio.Task[None], ...],
    active_listener_tasks: dict[str, asyncio.Task[None]],
    active_adapters: dict[str, BaseLiveAdapter],
    scheduler: ServiceScheduler,
    shutdown: ShutdownCoordinator,
    drain_timeout: float,
    cleanup_timeout: float | None = None,
) -> bool:
    """Bounded shutdown sequence. Returns True when every phase completed in time.

    The drain comes first and covers every kind of in-flight broker work (an
    order submission, a stop amendment, a stopped-deployment sweep, a
    kill-switch sweep): cancelling any of them mid-request would leave the
    broker outcome unknown. Only after it is anything cancelled, and by then
    no broker request can be started.

    The drain gets ``drain_timeout``; each of the
    ``live_runner.shutdown.CLEANUP_PHASE_COUNT`` phases below gets its budget
    from :data:`SHUTDOWN_PHASE_BUDGETS` - or ``cleanup_timeout`` for every phase
    when the caller passes a uniform override (tests scale the whole sequence
    down that way). So a shutdown always finishes inside the worst case the
    runbook documents - including here: a phase that neither completes nor is
    cancelled is reported and abandoned, never waited for. One phase that
    overran makes the run report ``False`` and the daemon exit
    ``EXIT_CLEANUP_TIMEOUT``.

    SAFETY: this only stops the daemon and closes its own connections. It must
    never cancel or close broker orders or positions (no ``close_all_positions``,
    ``cancel_open_orders`` or equivalent): they belong to the strategy exits and
    the operator, and a restart must find the account as it was left. The only
    broker mutations a shutdown lets run are ones the daemon had already started
    before the stop flag - and it lets them finish.

    ``active_adapters`` is mutated: the mapping is cleared once the disconnect
    phase starts so a timed-out phase cannot leave the caller believing its
    adapters are still live. Callers must not inspect it after this returns.

    Budget validation is split deliberately: out-of-range numeric overrides
    still raise for direct callers, but a drifted phase table fails soft.
    ``run_daemon`` refuses both at entry, before the lock - yet this function
    also runs inside the shutdown ``finally``, where a ``ValueError`` would
    skip the drain and mask an in-flight crash's verdict. On table drift the
    cleanup falls back to a uniform per-phase budget so every phase still
    runs under a deadline; the refusal is logged as an ERROR.
    """
    if (
        not 0 < drain_timeout <= DEFAULT_DRAIN_TIMEOUT_SECONDS
        or (
            cleanup_timeout is not None
            and not 0 < cleanup_timeout <= DEFAULT_CLEANUP_TIMEOUT_SECONDS
        )
    ):
        # Out-of-range numeric overrides are caller bugs, not table drift:
        # refuse them with the canonical message before the fail-soft path
        # below can see them (``validate_shutdown_budgets`` checks the
        # numeric budgets before the table, so an override error wins).
        validate_shutdown_budgets(
            drain_timeout=drain_timeout, cleanup_timeout=cleanup_timeout
        )
    try:
        # Built and validated at call time by ``shutdown_phase_budgets``: a
        # test or embedder that scales the named budgets sees its values
        # here, and a drifted table fails before the drain.
        budgets = shutdown_phase_budgets(cleanup_timeout)
    except ValueError as exc:
        logger.error(
            "Shutdown phase budget table drifted during cleanup; falling "
            "back to the uniform per-phase budget so the drain still runs",
            extra={"data": {"phase": "budgets", "error": str(exc)}},
        )
        per_phase = (
            cleanup_timeout
            if cleanup_timeout is not None
            and 0 < cleanup_timeout <= DEFAULT_CLEANUP_TIMEOUT_SECONDS
            else DEFAULT_CLEANUP_TIMEOUT_SECONDS
        )
        # Keyed on ``SHUTDOWN_PHASE_NAMES`` - the names the phase body looks
        # up - not on the drifted table: a renamed table entry must still
        # give every real phase its fallback budget.
        budgets = {
            name: per_phase for name in sorted(SHUTDOWN_PHASE_NAMES)
        }
    ok = True
    # 1. Let the broker work that is already in flight finish: an order
    #    submission a listener task owns, a trailing-stop amendment, a stopped
    #    deployment's cancel/flatten sweep, a kill-switch sweep. All of them
    #    register on the
    #    coordinator's in-flight ledger, so the drain waits for them here -
    #    before anything is cancelled. Cancelling one of them would leave the
    #    broker outcome unknown. Nothing new can start meanwhile: the stop flag
    #    is set before this runs and the gate refuses new broker work, so the
    #    ledger can only shrink.
    drain_started = time.monotonic()
    if not await shutdown.wait_idle(drain_timeout):
        ok = False
        logger.error(
            "Shutdown timed out waiting for in-flight broker work (order "
            "submissions, stop amendments, stopped-deployment and kill-switch "
            "sweeps); their broker outcome is unknown and needs reconciliation",
            extra={
                "data": {
                    "phase": "drain",
                    "in_flight": shutdown.inflight,
                    "timeout_seconds": drain_timeout,
                    "elapsed_seconds": round(
                        time.monotonic() - drain_started, 3
                    ),
                }
            },
        )

    # 2. (cancel_loops) Stop the loops that would start new adapters/listeners or
    #    poll balances. Every broker mutation they could run is either finished
    #    or refused by the gate, so cancelling them starts no broker request.
    #    Bounded like any other phase: a loop task that ignores its first cancel
    #    must not hold the shutdown - and with it the exit code - open.
    #    ``bounded_phase`` keeps the other phases' contract; the wait inside
    #    ``cancel_and_wait`` is what actually bounds this one, because a gather
    #    cannot be timed out from outside. The inner wait and the outer phase
    #    deadline deliberately carry the same budget: whichever fires first the
    #    phase is over either way, and the inner wait's second cancel is the
    #    last thing that runs before the phase is abandoned.
    ok &= await bounded_phase(
        cancel_and_wait(loop_tasks, timeout=budgets["cancel_loops"]),
        timeout=budgets["cancel_loops"],
        phase="cancel_loops",
    )

    # 3. (cancel_listeners) Stop listening for signals / executions.
    ok &= await bounded_phase(
        cancel_and_wait(
            [*active_listener_tasks.values()],
            timeout=budgets["cancel_listeners"],
        ),
        timeout=budgets["cancel_listeners"],
        phase="cancel_listeners",
    )

    # 4. (stop_scheduler) Stop the service scheduler.
    ok &= await bounded_phase(
        scheduler.stop(), timeout=budgets["stop_scheduler"], phase="stop_scheduler"
    )

    async def _disconnect_all_adapters() -> None:
        # Disconnect only: closes the daemon's own sessions. Orders and
        # positions at the broker are left untouched. Concurrently and under the
        # one phase deadline: disconnecting one account after another meant a
        # single slow session spent the whole budget and left the rest connected.
        # The dict is cleared first so a timeout cannot make the caller think the
        # adapters are still live.
        adapters = list(active_adapters.items())
        active_adapters.clear()
        results = await asyncio.gather(
            *(
                disconnect_adapter(adapter, account_id=account_id, reason="shutdown")
                for account_id, adapter in adapters
            ),
            return_exceptions=True,
        )
        # ``strict=True``: the gather returns one result per adapter, so a
        # mismatch is a bug, not a length to tolerate silently.
        for (account_id, adapter), result in zip(adapters, results, strict=True):
            if isinstance(result, BaseException):
                raise RuntimeError(
                    f"adapter disconnect failed for account {account_id} "
                    f"({type(adapter).__name__}): {result}"
                ) from result
            if result is False:
                raise RuntimeError(
                    f"adapter disconnect failed for account {account_id} "
                    f"({type(adapter).__name__})"
                )

    # 5. (disconnect_adapters) Close every broker connection.
    ok &= await bounded_phase(
        _disconnect_all_adapters(),
        timeout=budgets["disconnect_adapters"],
        phase="disconnect_adapters",
    )

    # 6. (close_archive) Flush the raw-signal archive: records still queued by
    #    the just-cancelled listeners must reach disk before exit. Off the
    #    event loop: close() joins the writer thread, so it runs under the same
    #    bounded phase as everything else. Best-effort like the daemon's own
    #    shutdown on main: a failed flush is logged, never fatal to the exit
    #    code. ``CLOSE_ARCHIVE_INNER_DEADLINE_SECONDS`` is the archive's own
    #    flush deadline - deliberately tighter than the phase budget, which
    #    stays the outer bound if the archive ignores it.
    async def _close_signal_archive() -> None:
        try:
            await asyncio.to_thread(
                get_signal_archive().close,
                timeout=CLOSE_ARCHIVE_INNER_DEADLINE_SECONDS,
            )
        except Exception:  # except-kind: loop-survival
            logger.warning(
                "Signal archive close failed during shutdown",
                exc_info=True,
            )

    ok &= await bounded_phase(
        _close_signal_archive(),
        timeout=budgets["close_archive"],
        phase="close_archive",
    )

    # 7. (release_reactor) Release the Twisted reactor's thread pool (cTrader) so
    #    the process can exit. It is a cleanup phase like the others, because it
    #    is the one that can block for good: the reactor's shutdown never fires
    #    here, so the release joins workers that may sit in a stuck broker
    #    request. It runs off the loop under the same deadline, so a release that
    #    does not come back is reported as a failed phase instead of hanging the
    #    daemon in front of its exit code. The abandonment is recorded as well:
    #    the pool's workers are non-daemon threads, which is one of the reasons
    #    ``main`` leaves the process immediately instead of letting the
    #    interpreter finish.
    if not await bounded_phase(
        release_twisted_reactor_threads_bounded(budgets["release_reactor"]),
        timeout=budgets["release_reactor"],
        phase="release_reactor",
    ):
        shutdown.note_abandoned_reactor_release()
        ok = False

    return ok


async def supervise_loop_tasks(
    loop_tasks: tuple[asyncio.Task[None], ...],
    stop_waiter: asyncio.Task[None],
    shutdown: ShutdownCoordinator,
) -> None:
    """Watch the daemon's worker loops until shutdown is requested or one crashes.

    The supervision loop of ``run_daemon``: it waits on the worker tasks and the
    shutdown waiter together, so a signal is noticed the moment it lands instead
    of after the slowest loop iteration, and a crashed loop re-raises here -
    exactly like the ``gather`` it replaced - rather than being silently dropped
    while the others keep trading.
    """
    pending: set[asyncio.Task[None]] = set(loop_tasks)
    while pending and not shutdown.requested:
        done, _ = await asyncio.wait(
            {*pending, stop_waiter}, return_when=asyncio.FIRST_COMPLETED
        )
        failure: BaseException | None = None
        for task in done:
            if task is stop_waiter:
                continue
            pending.discard(task)
            try:
                task.result()  # re-raise a crashed loop, exactly like gather did
            except BaseException as exc:  # noqa: BLE001  # except-kind: loop-survival - collected, then re-raised after the batch is drained
                # ``BaseException`` is deliberate: whatever a task died with -
                # including ``CancelledError`` or ``GeneratorExit`` - is
                # collected and re-raised *unchanged* below, so a cancelled
                # loop still reaches ``run_daemon``'s ``CancelledError``
                # handler as a cancellation, never as a crash. The catch
                # exists only to keep retrieving the rest of this done batch
                # first: a second crashed loop must not be left "never
                # retrieved" for the interpreter to warn about at shutdown.
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
    # The watch can also end with tasks that finished in the same instant the
    # stop was requested: retrieve them once so a crash is re-raised here
    # rather than dropped - and never left "never retrieved" for ``os._exit``
    # to hide entirely.
    failure = None
    for task in [task for task in pending if task.done()]:
        pending.discard(task)
        try:
            task.result()
        except BaseException as exc:  # noqa: BLE001  # except-kind: loop-survival - collected, then re-raised after the drain
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure


class ShutdownBudgetError(ValueError):
    """A shutdown budget override or table cannot honour the documented worst case.

    A ``ValueError`` subclass so existing ``pytest.raises(ValueError)``
    pins keep working, but distinct so ``daemon_cli`` can map it to
    ``EXIT_START_REFUSED``: a bad budget is a permanent start refusal
    (retrying changes nothing), not a crash worth ``Restart=always``.
    """


class WorkerJoinTimeout(RuntimeError):
    """The daemon's worker threads are still running after the join budget ran out.

    Raised instead of releasing the single-instance lock: a worker thread that is still running
    may still write to the one database this process was allowed to touch, so the lock stays held
    and the operating system releases it when this process dies (see ``run_daemon``).
    """


class WorkerJoinUnsupportedError(RuntimeError):
    """The event loop cannot expose a default executor the worker join can verify.

    Raised by ``require_verifiable_worker_join`` at ``run_daemon`` entry: a
    loop without ``_default_executor`` (a foreign implementation such as
    uvloop) would turn every graceful stop into a ``WorkerJoinTimeout`` that
    keeps the single-instance lock until process death. ``daemon.main``
    re-raises it and ``daemon_cli`` maps it to ``EXIT_START_REFUSED`` - a
    permanent refusal, not a crash, so ``RestartPreventExitStatus=5`` stops
    systemd retrying a condition that cannot succeed.
    """


def require_verifiable_worker_join() -> None:
    """Refuse to run the daemon on a loop whose workers the join cannot verify.

    ``join_default_executor`` reads the loop's ``_default_executor`` at
    shutdown and fails closed when it is absent. CPython's asyncio loops
    always carry the attribute (``None`` until the first ``to_thread``);
    a foreign loop implementation does not - uvloop is pinned at 0.22.1
    in ``requirements.txt`` and its ``Loop`` has no such attribute
    (verified against that version). Running under one would turn every
    graceful stop into a ``WorkerJoinTimeout`` that keeps the
    single-instance lock until process death, so the check runs once here,
    at ``run_daemon`` entry before the lock.
    """
    loop = asyncio.get_running_loop()
    if not hasattr(loop, "_default_executor"):
        raise WorkerJoinUnsupportedError(
            "the live daemon requires an event loop that exposes a default "
            "executor for ``asyncio.to_thread`` work; got "
            f"{type(loop).__module__}.{type(loop).__qualname__} - a loop "
            "policy change (uvloop is the known incompatible one) must be "
            "validated against the shutdown worker join before the daemon "
            "runs under it"
        )


def join_default_executor(timeout: float) -> None:
    """Wait for the loop's worker threads, bounded by ``timeout`` seconds.

    ``asyncio.to_thread`` runs its body on the loop's default executor, and cancelling the await
    never stops that thread: it finishes the call it is inside and only then returns. So the daemon
    joins its worker threads before it lets the single-instance lock go - but the join has to end,
    because a thread inside a call that never returns would otherwise wait here forever, holding
    the lock the next daemon needs.

    The join runs on a dedicated thread so it can be timed out from here: ``shutdown(wait=True)``
    offers no deadline of its own. That thread is a daemon thread, so a join that expires leaves
    no non-daemon thread behind to hold the interpreter's exit path open again.
    """
    loop = asyncio.get_running_loop()
    executor: Any = getattr(
        loop, "_default_executor", _EXECUTOR_ATTRIBUTE_MISSING
    )
    if executor is _EXECUTOR_ATTRIBUTE_MISSING:
        # CPython's loop object stores the executor it created for ``to_thread`` under a private
        # attribute, so this is the one spelling of the check available. An attribute absent
        # altogether is a foreign loop implementation: ``to_thread`` work on it would sit on a
        # pool this code cannot see, so the join cannot verify the workers are done and the lock
        # must not be released unverified - the same fail-closed outcome as an expired budget,
        # kept until the OS releases it on process death.
        logger.error(
            "Live daemon cannot join its worker threads: the event loop does not expose a "
            "default executor, so ``asyncio.to_thread`` work may still be running; the "
            "single-instance lock stays held",
            extra={
                "data": {
                    "loop_type": type(loop).__name__,
                    "single_instance_lock": "kept",
                }
            },
        )
        raise WorkerJoinTimeout(
            "the event loop does not expose a default executor, so the "
            "daemon's worker threads cannot be verified stopped"
        )
    if executor is None:
        # ``None`` means CPython has not created the executor yet - no
        # ``to_thread`` work was ever submitted, so there are no worker
        # threads to join. Logged so an operator can tell "never used" from
        # "join already ran" when auditing a shutdown.
        logger.debug(
            "Live daemon worker join: loop has no default executor yet; "
            "no worker threads exist to join",
            extra={"data": {"loop_type": type(loop).__name__}},
        )
        return
    finished = threading.Event()
    failure: list[BaseException] = []

    def _join() -> None:
        try:
            executor.shutdown(wait=True)
        except BaseException as exc:  # noqa: BLE001  # except-kind: loop-survival - relayed to the loop thread below
            failure.append(exc)
        finally:
            finished.set()

    joiner = threading.Thread(target=_join, name="live-daemon-worker-join", daemon=True)
    joiner.start()
    if not finished.wait(timeout):
        logger.critical(
            "Live daemon is giving up on its worker threads after %ss",
            timeout,
            extra={
                "data": {
                    "join_budget_seconds": timeout,
                    "single_instance_lock": "kept",
                }
            },
        )
        raise WorkerJoinTimeout(
            f"the daemon's worker threads are still running after {timeout}s; their work may "
            "still be in flight and its outcome is unknown"
        )
    if failure:
        # The only thing that lands here is an exception from ``executor.shutdown`` itself,
        # raised on the joiner thread and relayed to this one. A signal does not: it is
        # delivered to the main thread, which is parked in ``finished.wait`` and sees the
        # interrupt directly - the same "workers may still be writing" outcome as an expired
        # budget, handled by the caller's ``BaseException`` branch.
        raise failure[0]


#: Bound on one broker-order-conflict halt enforcement pass. The call is a
#: couple of SQL statements against the local SQLite; even a locked database
#: resolves in seconds, so 30 s is orders of magnitude of headroom while
#: still bounding the abandoned ``asyncio.to_thread`` worker - an unbounded
#: wait would pin a default-executor worker until ``join_default_executor``'s
#: budget at shutdown (fail-closed but late). The abandoned thread still
#: finishes the call it is inside (``to_thread`` cannot kill it) and is
#: accounted by that same join. While it runs, no later tick starts a second
#: one (``_ConflictEnforceWorker``, #660), so a wedged database pins one
#: thread, not one per tick.
CONFLICT_ENFORCE_TIMEOUT_SECONDS = 30.0

#: Consecutive enforcement failures that each get the ERROR alert before the
#: loop escalates once and then backs off. Three ticks is ~3 minutes of
#: failures: long enough to ride out a transient lock or checkpoint, short
#: enough to escalate a real outage (disk full, corruption) while the
#: per-tick ERRORs are still fresh. The count resets on the first success,
#: so a NEW outage alerts from its first tick again.
CONFLICT_ENFORCE_ALERT_THRESHOLD = 3

SERVICE_SYNC_INTERVAL_SECONDS = 60


def _report_conflict_enforce_failure(
    consecutive_failures: int, error: str
) -> None:
    """Alert on a failed halt enforcement, backing off while it persists.

    The first ``CONFLICT_ENFORCE_ALERT_THRESHOLD`` consecutive failures each
    log the ERROR an operator must see; the next one escalates once at
    CRITICAL; failures beyond that stay at INFO - still in the journal at
    the usual production level, but without re-paging every 60 s tick for
    one unchanged outage. Any success resets the count (the caller owns it),
    so the next outage starts over.
    """
    if consecutive_failures <= CONFLICT_ENFORCE_ALERT_THRESHOLD:
        logger.error(
            "ALERT: could not enforce the broker order id conflict halts; an "
            "untracked broker order may exist and a deployment may be trading",
            extra={
                "data": {
                    "alert": "live_broker_order_id_conflict_enforce_failed",
                    "error": error,
                    "consecutive_failures": consecutive_failures,
                }
            },
        )
    elif consecutive_failures == CONFLICT_ENFORCE_ALERT_THRESHOLD + 1:
        logger.critical(
            "ALERT: broker order id conflict halt enforcement has now failed "
            "%d consecutive ticks; per-tick alerts back off until it "
            "recovers",
            consecutive_failures,
            extra={
                "data": {
                    "alert": "live_broker_order_id_conflict_enforce_failed",
                    "error": error,
                    "consecutive_failures": consecutive_failures,
                }
            },
        )
    else:
        logger.info(
            "Broker order id conflict halt enforcement still failing "
            "(%d consecutive); per-tick alert backed off",
            consecutive_failures,
            extra={
                "data": {
                    "error": error,
                    "consecutive_failures": consecutive_failures,
                }
            },
        )


def _log_rehalted(halted: list[dict[str, Any]], *, late: bool = False) -> None:
    """The INFO summary naming the deployments an enforcement pass re-halted."""
    logger.info(
        "Re-halted %d deployment(s) for unresolved broker order id conflicts%s "
        "(deployment_ids=%s)",
        len(halted),
        " (by a pass that finished after its timeout)" if late else "",
        [row["deployment_id"] for row in halted],
        extra={"data": {"halted": halted, "late": late}},
    )


class _ConflictEnforceWorker:
    """The one enforcement worker a ``sync_services_loop`` may have running (#660).

    ``asyncio.wait`` bounds the tick without cancelling the ``to_thread`` task,
    so a worker abandoned at its timeout stays visible here until its thread
    actually returns. While it runs no second one starts: on a wedged database
    another thread could not enforce what the first cannot, and each tick would
    otherwise add one more unkillable thread for the shutdown join to wait out.
    """

    def __init__(self) -> None:
        self.task: asyncio.Future[list[dict[str, Any]]] | None = None

    def busy(self) -> bool:
        if self.task is None:
            return False
        if not self.task.done():
            return True
        # Collect a finished abandoned worker's outcome: its tick reported only the
        # timeout, so a re-halt it wrote late still gets its INFO summary, a late
        # failure is logged, and asyncio never sees an unretrieved exception.
        # A cancelled task (shutdown only) may still have its thread inside the
        # call; nothing is left to collect from it.
        task, self.task = self.task, None
        if task.cancelled():
            return False
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "The conflict enforcement pass abandoned at its timeout later failed: %r",
                exc,
                extra={"data": {"error": str(exc)}},
            )
        elif task.result():
            _log_rehalted(task.result(), late=True)
        return False


async def _run_conflict_halt_enforcement(
    worker: _ConflictEnforceWorker,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """One bounded pass of ``enforce_broker_order_conflict_halts``.

    Returns ``(halted, None)`` on success - ``halted`` the rows the pass
    re-paused - or ``(None, error)`` on failure, timeout, or while the worker
    a previous tick abandoned is still running, so the loop can count and
    report it without a nested try. ``CancelledError`` propagates: a cancelled
    loop must stay a cancellation, never a reported failure.
    """
    if worker.busy():
        return None, (
            "the previous enforcement is still running after its "
            f"{CONFLICT_ENFORCE_TIMEOUT_SECONDS}s timeout; not starting another "
            "worker beside it"
        )
    task = asyncio.ensure_future(asyncio.to_thread(enforce_broker_order_conflict_halts))
    worker.task = task
    try:
        done, _pending = await asyncio.wait({task}, timeout=CONFLICT_ENFORCE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        return None, f"timed out after {CONFLICT_ENFORCE_TIMEOUT_SECONDS}s"
    worker.task = None
    try:
        halted = task.result()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # except-kind: loop-survival
        return None, str(exc)
    return halted, None


async def sync_services_loop(
    scheduler: ServiceScheduler,
    *,
    interval_seconds: int = SERVICE_SYNC_INTERVAL_SECONDS,
) -> None:
    # Per-process by design, like the runner's pending-cancel pass counts: a
    # daemon restart resets the backoff and a persistent outage re-escalates
    # from its first tick - the restart itself is the operator-visible event
    # that re-arms the alert.
    consecutive_enforce_failures = 0
    enforce_worker = _ConflictEnforceWorker()
    while True:
        # Fail closed (#126): a deployment with an unresolved broker order id conflict
        # stays halted. This is the tick that re-pauses it if a status write, a restore
        # or an older build left it trading, so the halt is never only the one write
        # that happened when the conflict was recorded.
        #
        # First in the iteration and inside its own `try`, because the rest of the tick
        # can fail on its own: service discovery, a bad service row or a credential
        # reload raised before this point would skip the re-halt entirely, and a warning
        # about a failed service sync is not something anyone reads as "a deployment
        # with an untracked broker order went back to trading".
        halted, error = await _run_conflict_halt_enforcement(enforce_worker)
        if error is not None:
            # The halt is the safety property. Failing to write it must be loud, and it
            # must not stop this loop from going on to keep the services in sync.
            consecutive_enforce_failures += 1
            _report_conflict_enforce_failure(consecutive_enforce_failures, error)
        else:
            consecutive_enforce_failures = 0
            if halted:
                # The alert itself is ERROR, from the enforcement: this tick only records
                # that the halt was re-asserted.
                _log_rehalted(halted)
        try:
            services = await asyncio.to_thread(list_services)
            await scheduler.sync_services(services)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: loop-survival
            logger.warning(
                "Service sync iteration failed",
                extra={"data": {"error": str(exc)}},
            )
        await asyncio.sleep(interval_seconds)
