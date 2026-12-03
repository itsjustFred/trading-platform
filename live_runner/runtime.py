"""The live daemon's mutable process state, held in one injectable object.

Improvement-run G28 (part 2; evidence ARCH-LIVE-05, LR1-D01): ``daemon.py``
kept its runtime state in module globals, which made every test couple to
where the code lives and turned the planned #283 file split into a trap - a
helper moved to another module would silently read a different (empty) copy
of the state. ``DaemonRuntime`` is the single owner of that state; the daemon
builds one at process start (``initialize_runtime`` -> ``ensure_runtime``)
and every reader goes through ``current_runtime()``.

Nothing here runs at import: the module holds a class and a ``None`` global,
so importing it - like importing ``live_runner.daemon`` - stays side-effect
free (#499).

What lives here and why:

* ``ctrader_auth_blocked_accounts`` / ``ctrader_auth_blocked_reasons`` -
  accounts whose broker authorization failed terminally. They are skipped by
  adapter (re)connects and reported - never silently - by the kill switch.
* ``ctrader_account_credential_signatures`` - the last seen cTrader
  credential signature per account; a change clears the auth block above.
* ``pending_cancel_passes`` - consecutive STOPPED-enforcement passes that
  found an order still ``pending_cancel``; drives the WARNING -> ERROR
  escalation in ``live_runner.kill_switch``.
* ``shutdown`` / ``active_shutdown`` - the process-wide
  :class:`~live_runner.shutdown.ShutdownCoordinator` and the coordinator the
  submission gate currently follows. ``run_daemon`` swaps ``active_shutdown``
  to an injected coordinator for the run and restores ``shutdown`` after,
  exactly as the module-level ``_SHUTDOWN``/``_ACTIVE_SHUTDOWN`` pair did.
* ``exit_locks`` - per event loop, account and symbol exit locks.
* ``unresolved_flag_grace`` - the in-memory grace before a durable
  ``lot_position_unresolved`` reconciliation flag may be written (#422).

The containers are mutated in place, never rebound, so a reader that fetches
``runtime.ctrader_auth_blocked_accounts`` once per call sees every update.
"""

from __future__ import annotations

import asyncio
import threading
import weakref

from live_runner.ledger.flag_grace import UnresolvedFlagGrace
from live_runner.shutdown import ShutdownCoordinator

_RUNTIME: DaemonRuntime | None = None
# Guards the check-then-set in ``ensure_runtime``.
_RUNTIME_LOCK = threading.Lock()

#: Market-closure slack - weekends and holiday closures on session-based
#: feeds - added to a per-observation gap bound (#551): one week is enough
#: that a persistent condition observed on consecutive bars is never reset.
#: Callers pass a per-observation bound of one signal-timeframe bar plus
#: this margin; the instance bound is the fallback that keeps the grace
#: bounded even if a call site omits the override.
LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS = 7 * 24 * 60 * 60


class DaemonRuntime:
    """One daemon process's mutable state.

    ``shutdown`` is a coordinator with the production ``force_exit`` unless one
    is injected; tests pass one whose forced exit fails the test instead of
    exiting.
    ``active_shutdown`` starts equal to ``shutdown`` - the state
    ``_ACTIVE_SHUTDOWN`` had before ``run_daemon`` swaps in an injected
    coordinator for the duration of a run.
    """

    def __init__(self, *, shutdown: ShutdownCoordinator | None = None) -> None:
        self.pending_cancel_passes: dict[str, int] = {}
        self.ctrader_auth_blocked_accounts: set[str] = set()
        self.ctrader_auth_blocked_reasons: dict[str, str] = {}
        self.ctrader_account_credential_signatures: dict[str, str] = {}
        self.shutdown = (
            shutdown if shutdown is not None else ShutdownCoordinator()
        )
        self.active_shutdown = self.shutdown
        self.exit_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Lock]
        ] = weakref.WeakKeyDictionary()
        # Grace before the daemon writes a durable ``lot_position_unresolved``
        # flag (#422): in-memory, per process, reset with the runtime. Keys
        # are ``(account_id, SYMBOL, deployment_id, target_signal_id)``.
        # The daemon observes a refused exit once per bar of the
        # deployment's signal timeframe, so the gap bound is passed per
        # observation from ``_lot_unresolved_gap_bound_seconds`` (#551):
        # per-bar spacing never resets the episode, but a refusal gone
        # stale by far more than a bar does - the 2nd refused bar at least
        # 60 s after the first flags. The instance bound is the market
        # margin alone, the fallback for any call site that omits the
        # override.
        self.unresolved_flag_grace: UnresolvedFlagGrace[
            tuple[str, str, str, str]
        ] = UnresolvedFlagGrace(
            max_gap_seconds=LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS
        )

    # -- cTrader auth block ----------------------------------------------------

    def block_ctrader_account(self, account_id: str, reason: str) -> None:
        """Mark ``account_id`` auth-blocked with the operator-visible reason."""
        self.ctrader_auth_blocked_accounts.add(account_id)
        self.ctrader_auth_blocked_reasons[account_id] = reason

    def clear_ctrader_block(self, account_id: str) -> None:
        """Lift the auth block (and its stored reason) for ``account_id``."""
        self.ctrader_auth_blocked_accounts.discard(account_id)
        self.ctrader_auth_blocked_reasons.pop(account_id, None)

    def update_credential_signature(
        self, account_id: str, signature: str
    ) -> str | None:
        """Store the account's credential signature; return the previous one.

        ``None`` means first sighting. The caller compares previous and new to
        decide whether the credentials rotated (which clears the auth block).
        """
        previous = self.ctrader_account_credential_signatures.get(account_id)
        self.ctrader_account_credential_signatures[account_id] = signature
        return previous

    # -- STOPPED pending-cancel escalation --------------------------------------

    def record_pending_cancel_pass(self, deployment_id: str) -> int:
        """Count one more pass that found ``deployment_id`` still cancelling."""
        passes = self.pending_cancel_passes.get(deployment_id, 0) + 1
        self.pending_cancel_passes[deployment_id] = passes
        return passes

    def clear_pending_cancel_pass(self, deployment_id: str) -> None:
        """Drop the count once the deployment's cancels settled (or stamped)."""
        self.pending_cancel_passes.pop(deployment_id, None)

    def drop_pending_cancel_passes_except(self, deployment_ids: set[str]) -> None:
        """Forget counts for deployments that are no longer STOPPED.

        The count belongs to one STOPPED episode: a deployment that left
        STOPPED (or was deleted) must not carry a stale count into a later
        episode, where it would inflate the escalation.
        """
        for deployment_id in list(self.pending_cancel_passes):
            if deployment_id not in deployment_ids:
                del self.pending_cancel_passes[deployment_id]

    # -- exit locks -------------------------------------------------------------

    def exit_lock(self, account_id: str, symbol: str) -> asyncio.Lock:
        """The lock serialising exits of every deployment on one account+symbol.

        Keyed by the running event loop so locks never leak across loops (the
        dict is weak on the loop, so a finished loop's locks are collected).
        """
        locks = self.exit_locks.setdefault(asyncio.get_running_loop(), {})
        # Account ids are canonical and used verbatim - only the symbol is
        # normalised, matching the pre-G28 ``_EXIT_LOCKS`` key contract.
        return locks.setdefault(
            (str(account_id), str(symbol).upper()), asyncio.Lock()
        )

    # -- shutdown ledger ---------------------------------------------------------

    def begin_submission(self) -> bool:
        """Register in-flight broker work, or refuse it once shutdown was requested."""
        return self.active_shutdown.begin_submission()

    def end_submission(self) -> None:
        """Unregister it once the broker has answered."""
        self.active_shutdown.end_submission()


def ensure_runtime() -> DaemonRuntime:
    """The installed runtime, creating and installing one on first use.

    Called by ``initialize_runtime`` - the process-init seam every entry point
    (``main``, ``run_daemon``, smoke scripts) already runs - so a real process
    always has a runtime before any state is touched, while a bare import still
    creates nothing.
    """
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is None:
            _RUNTIME = DaemonRuntime()
        return _RUNTIME


def current_runtime() -> DaemonRuntime:
    """The installed runtime; raises rather than silently inventing one.

    A caller that reaches daemon state without ``initialize_runtime`` having
    run has a bug in its entry point - a fresh object here would hide it behind
    state nobody else can see. Resolve it where it is used: ``_RUNTIME`` is
    ``None`` until ``initialize_runtime`` runs, so binding it at import time
    would raise there instead.
    """
    if _RUNTIME is None:
        raise RuntimeError(
            "live_runner.runtime.current_runtime() called before a "
            "DaemonRuntime was installed; entry points must call "
            "live_runner.daemon.initialize_runtime() first"
        )
    return _RUNTIME
