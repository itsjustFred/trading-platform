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

The containers are mutated in place, never rebound, so a reader that fetches
``runtime.ctrader_auth_blocked_accounts`` once per call sees every update.
"""

from __future__ import annotations

import asyncio
import threading
import weakref

from live_runner.shutdown import ShutdownCoordinator

_RUNTIME: DaemonRuntime | None = None
# Guards the check-then-set in ``ensure_runtime``/``install_runtime`` so two
# concurrent installers can never orphan a runtime (G28 pre-mortem).
_RUNTIME_LOCK = threading.Lock()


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
        # ``run_daemon`` brackets a run with ``begin_run``/``end_run`` so
        # ``install_runtime`` can refuse a mid-run replacement (G28). The
        # lock makes the check in ``install_runtime`` race-free, and each
        # ``begin_run`` returns a token only that run's ``end_run`` accepts,
        # so a stray second ``end_run`` cannot desync the count.
        self.active_run_count = 0
        self._run_count_lock = threading.Lock()
        self._run_tokens: set[object] = set()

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

    # -- run bracket -------------------------------------------------------------

    def begin_run(self) -> object:
        """Mark a daemon run live; returns the token ``end_run`` must present.

        ``install_runtime`` refuses replacements until the matching
        ``end_run`` brings the count back to zero.
        """
        token = object()
        with self._run_count_lock:
            self.active_run_count += 1
            self._run_tokens.add(token)
        return token

    def end_run(self, token: object) -> None:
        """End the run ``begin_run`` marked with ``token``.

        A token that was never begun (or already ended) is ignored, so a
        stray second ``end_run`` cannot drive the count negative or free the
        guard while a run is still live. Never raises: it runs in
        ``run_daemon``'s exit ``finally``, where an exception would mask the
        run's own outcome.
        """
        with self._run_count_lock:
            if token in self._run_tokens:
                self._run_tokens.discard(token)
                self.active_run_count = max(0, self.active_run_count - 1)

    def run_is_active(self) -> bool:
        """Whether a run is live (read under the same lock as the updates)."""
        with self._run_count_lock:
            return self.active_run_count > 0

    # -- shutdown ledger ---------------------------------------------------------

    def begin_submission(self) -> bool:
        """Register in-flight broker work, or refuse it once shutdown was requested."""
        return self.active_shutdown.begin_submission()

    def end_submission(self) -> None:
        """Unregister it once the broker has answered."""
        self.active_shutdown.end_submission()


def install_runtime(runtime: DaemonRuntime) -> None:
    """Install ``runtime`` as the process runtime (replaces any previous one).

    Contract: call this (or let ``ensure_runtime`` create it) BEFORE any
    daemon run starts. Replacing the runtime while ``run_daemon`` is live is
    refused with ``RuntimeError`` - the run keeps the runtime it resolved at
    start for its ``active_shutdown`` swap/restore while every other reader
    resolves ``current_runtime()`` at use, so a mid-run swap would split the
    submission gate across two coordinators.

    Lock order: ``_RUNTIME_LOCK`` may be held while acquiring a runtime's
    ``_run_count_lock`` (``run_is_active``, ``begin_run``), never the reverse.
    Callers must not hold ``_run_count_lock`` while calling this.
    """
    if not isinstance(runtime, DaemonRuntime):
        raise TypeError(
            f"install_runtime expects a DaemonRuntime, got {type(runtime).__name__}"
        )
    global _RUNTIME
    with _RUNTIME_LOCK:
        existing = _RUNTIME
        if existing is not runtime and (
            (existing is not None and existing.run_is_active())
            or runtime.run_is_active()
        ):
            raise RuntimeError(
                "live_runner.runtime.install_runtime() refused: a daemon run "
                "is active on a runtime; install before run_daemon starts"
            )
        _RUNTIME = runtime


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
    state nobody else can see. Resolve it per use, never cache the result at
    import or module level: ``install_runtime`` can replace the object, and a
    cached reference would keep reading the stale one.
    """
    if _RUNTIME is None:
        raise RuntimeError(
            "live_runner.runtime.current_runtime() called before a "
            "DaemonRuntime was installed; entry points must call "
            "live_runner.daemon.initialize_runtime() first"
        )
    return _RUNTIME


def begin_run_current() -> tuple[DaemonRuntime, object]:
    """Resolve the installed runtime and mark a run live, atomically.

    ``run_daemon`` uses this so the resolve and ``begin_run`` cannot be split
    by a concurrent ``install_runtime``: both happen under ``_RUNTIME_LOCK``,
    the same lock ``install_runtime`` holds while it checks
    ``run_is_active``. Lock order is always ``_RUNTIME_LOCK`` then the
    runtime's ``_run_count_lock`` - ``begin_run``/``end_run``/``run_is_active``
    never take ``_RUNTIME_LOCK``, so no cycle exists. Returns the runtime and
    the run token ``end_run`` must present.
    """
    with _RUNTIME_LOCK:
        if _RUNTIME is None:
            raise RuntimeError(
                "live_runner.runtime.begin_run_current() called before a "
                "DaemonRuntime was installed; entry points must call "
                "live_runner.daemon.initialize_runtime() first"
            )
        runtime = _RUNTIME
        return runtime, runtime.begin_run()
