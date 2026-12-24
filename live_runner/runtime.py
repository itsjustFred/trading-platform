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
  The block is a backoff, not a verdict: a refused authorization can also be a
  broker outage answering wrongly, so ``release_due_ctrader_blocks`` lets one
  connect attempt through per backoff interval.
* ``token_refresh_budgets`` - per account, whether it may still rotate the
  token pair all cTrader accounts share (``live_runner/token_refresh_budget.py``).
* ``ctrader_account_credential_signatures`` - the last seen cTrader
  credential signature per account; a change releases the auth block above.
* ``pending_cancel_passes`` - consecutive STOPPED-enforcement passes that
  found an order still ``pending_cancel``; drives the WARNING -> ERROR
  escalation in ``live_runner.kill_switch``.
* ``shutdown`` / ``active_shutdown`` - the process-wide
  :class:`~live_runner.shutdown.ShutdownCoordinator` and the coordinator the
  submission gate currently follows. ``run_daemon`` swaps ``active_shutdown``
  to an injected coordinator for the run and restores ``shutdown`` after,
  exactly as the module-level ``_SHUTDOWN``/``_ACTIVE_SHUTDOWN`` pair did.
* ``exit_locks`` - per event loop, account and symbol exit locks.
* ``deployment_entry_quarantine`` / ``quarantine_alerted`` - the G05
  quarantine registry: ``deployment_id`` -> the validation reason a stored
  row failed, rebuilt every sync tick by ``_load_db_accounts_and_deployments``;
  and ``deployment_id`` -> the reason already alerted at ERROR, so a row
  reports once per reason instead of every tick. Entries are refused by the
  entry gate's ``deployment_quarantine`` step; the row itself stays managed.
* ``processor_config_warned`` - ``deployment_id`` -> the reason already logged
  for a stored row whose signal processor refuses its config (#800). Such a
  row is only reported, never quarantined.
* ``unresolved_flag_grace`` - the in-memory grace before a durable
  ``lot_position_unresolved`` reconciliation flag may be written (#422).

The containers are mutated in place, never rebound, so a reader that fetches
``runtime.ctrader_auth_blocked_accounts`` once per call sees every update -
``deployment_entry_quarantine`` is cleared and re-updated with no await
between, so the entry gate never reads a half-built map.
"""

from __future__ import annotations

import asyncio
import threading
import time
import weakref

from live_runner.ledger.flag_grace import UnresolvedFlagGrace
from live_runner.shutdown import ShutdownCoordinator
from live_runner.token_refresh_budget import TokenRefreshBudget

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

#: Backoff between connect attempts for an auth-blocked cTrader account. The
#: first retry comes quickly, because a refusal during a broker outage clears
#: within minutes; the cap keeps a genuinely revoked account from hammering
#: the broker while still recovering without a daemon restart.
CTRADER_AUTH_RETRY_BASE_SECONDS = 60.0
CTRADER_AUTH_RETRY_MAX_SECONDS = 15 * 60.0


class DaemonRuntime:
    """One daemon process's mutable state.

    ``shutdown`` is a coordinator with the production ``force_exit`` unless one
    is injected; tests pass one whose forced exit fails the test instead of
    exiting.
    ``active_shutdown`` starts equal to ``shutdown`` - the state
    ``_ACTIVE_SHUTDOWN`` had before ``run_daemon`` swaps in an injected
    coordinator for the duration of a run.
    ``deployment_entry_quarantine`` maps a stored deployment id to the reason
    it failed validation (rebuilt each sync tick); ``quarantine_alerted`` maps
    it to the reason already reported at ERROR, for once-per-reason dedup.
    ``unresolved_flag_grace`` is the in-memory grace before a durable
    ``lot_position_unresolved`` reconciliation flag may be written (#422).
    """

    def __init__(self, *, shutdown: ShutdownCoordinator | None = None) -> None:
        self.pending_cancel_passes: dict[str, int] = {}
        # (deployment_id, account_id) pairs that already emitted the
        # shared-account STOPPED refusal this episode (#422): the refusal
        # repeats every tick while the account stays unproven, so the ERROR
        # logs once per deployment per account per STOPPED episode instead of
        # every tick - repointing the deployment at a second unproven account
        # still earns that account its own first alert.
        self.shared_account_stop_refusals: set[tuple[str, str]] = set()
        # (deployment_id, kind) -> passes the scoped shared-account STOPPED
        # sweep stayed blocked on ``kind`` (cancel incomplete, positions
        # unresolved, ...), cumulative within the STOPPED episode - a clean
        # pass never resets it. The sweep retries every tick for as long
        # as the deployment is unstamped - possibly forever - so the per-pass
        # ERRORs escalate instead of repeating: WARNING while the count is
        # below the threshold, then exactly one ERROR per episode per kind.
        self.scoped_stop_blocked_passes: dict[tuple[str, str], int] = {}
        self.scoped_stop_blocked_alerted: set[tuple[str, str]] = set()
        self.ctrader_auth_blocked_accounts: set[str] = set()
        self.ctrader_auth_blocked_reasons: dict[str, str] = {}
        # Refusals of the current outage (survives a released block and a
        # connect until the session has settled, so the backoff keeps growing)
        # and the monotonic time at which the current block may be retried.
        self.ctrader_auth_failure_counts: dict[str, int] = {}
        self.ctrader_auth_retry_at: dict[str, float] = {}
        # When the refusals began (monotonic) and which accounts were already
        # reported at ERROR for it; both end with the failure count.
        self.ctrader_auth_outage_since: dict[str, float] = {}
        self.ctrader_auth_outage_paged: set[str] = set()
        #: Per account, because it has to outlive the adapter of one attempt.
        self.token_refresh_budgets: dict[str, TokenRefreshBudget] = {}
        self.ctrader_account_credential_signatures: dict[str, str] = {}
        self.shutdown = (
            shutdown if shutdown is not None else ShutdownCoordinator()
        )
        self.active_shutdown = self.shutdown
        self.exit_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Lock]
        ] = weakref.WeakKeyDictionary()
        # G05 quarantine (see module docstring): deployment_id -> reason.
        self.deployment_entry_quarantine: dict[str, str] = {}
        self.quarantine_alerted: dict[str, str] = {}
        # #800 (see module docstring): deployment_id -> reason already logged.
        self.processor_config_warned: dict[str, str] = {}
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

    def block_ctrader_account(self, account_id: str, reason: str) -> bool:
        """Mark ``account_id`` auth-blocked with the operator-visible reason.

        Each new block after a released one doubles the wait before the next
        connect attempt. Blocking an already blocked account only updates the
        reason: one refusal reported by several callers is one failure.

        Returns whether this refusal has to page: once per outage, when the
        account is refused again a full first backoff after the first refusal.
        The second refusal alone is not enough, because our own token refresh
        causes one within seconds.
        """
        self.ctrader_auth_blocked_reasons[account_id] = reason
        if account_id in self.ctrader_auth_blocked_accounts:
            return False
        self.token_refresh_budget(account_id).restart_quiet_period()
        self.ctrader_auth_blocked_accounts.add(account_id)
        failures = self.ctrader_auth_failure_counts.get(account_id, 0) + 1
        self.ctrader_auth_failure_counts[account_id] = failures
        delay = CTRADER_AUTH_RETRY_BASE_SECONDS
        for _ in range(failures - 1):
            delay = min(delay * 2, CTRADER_AUTH_RETRY_MAX_SECONDS)
            if delay >= CTRADER_AUTH_RETRY_MAX_SECONDS:
                break
        now = time.monotonic()
        self.ctrader_auth_retry_at[account_id] = now + delay
        since = self.ctrader_auth_outage_since.setdefault(account_id, now)
        if (
            now - since < CTRADER_AUTH_RETRY_BASE_SECONDS
            or account_id in self.ctrader_auth_outage_paged
        ):
            return False
        self.ctrader_auth_outage_paged.add(account_id)
        return True

    def clear_ctrader_block(self, account_id: str) -> bool:
        """Forget the auth block and its backoff for ``account_id``.

        Returns whether the outage that ends here had paged.
        """
        self.ctrader_auth_blocked_accounts.discard(account_id)
        self.ctrader_auth_blocked_reasons.pop(account_id, None)
        self.ctrader_auth_failure_counts.pop(account_id, None)
        self.ctrader_auth_retry_at.pop(account_id, None)
        self.ctrader_auth_outage_since.pop(account_id, None)
        paged = account_id in self.ctrader_auth_outage_paged
        self.ctrader_auth_outage_paged.discard(account_id)
        self.token_refresh_budget(account_id).reset()
        return paged

    def token_refresh_budget(self, account_id: str) -> TokenRefreshBudget:
        return self.token_refresh_budgets.setdefault(account_id, TokenRefreshBudget())

    def allow_refresh_for_entered_credentials(
        self, account_id: str, refresh_token: str
    ) -> None:
        """Give the account its refresh back if the refresh token is not our own.

        A token one of our refreshes was granted answers nothing new. One that
        somebody entered can work even if the access token is expired.
        """
        if all(
            budget.granted_refresh_token != refresh_token
            for budget in self.token_refresh_budgets.values()
        ):
            self.token_refresh_budget(account_id).reset()

    def note_ctrader_session_ok(self, account_id: str) -> bool:
        """A broker request succeeded; end the outage once the session has held.

        A connect alone proves little: the broker can accept it and refuse the
        account at the next request. Returns whether the outage that ends here
        had paged.
        """
        if (
            account_id not in self.ctrader_auth_blocked_accounts
            and self.token_refresh_budget(account_id).is_settled()
        ):
            return self.clear_ctrader_block(account_id)
        return False

    def release_due_ctrader_blocks(self) -> list[str]:
        """Unblock accounts whose backoff has elapsed; return their ids.

        Accounts without a recorded retry time stay blocked.
        """
        now = time.monotonic()
        due = sorted(
            account_id
            for account_id in self.ctrader_auth_blocked_accounts
            if self.ctrader_auth_retry_at.get(account_id, float("inf")) <= now
        )
        for account_id in due:
            self.release_ctrader_block(account_id)
        return due

    def release_ctrader_block(self, account_id: str) -> None:
        """Allow one more connect attempt for ``account_id``.

        The failure count stays, so another refusal waits longer.
        :meth:`clear_ctrader_block` resets it: when the session has settled
        (:meth:`note_ctrader_session_ok`), or when the account has no active
        deployment any more. The time spent blocked is no quiet time.
        """
        self.token_refresh_budget(account_id).restart_quiet_period()
        self.ctrader_auth_blocked_accounts.discard(account_id)
        self.ctrader_auth_blocked_reasons.pop(account_id, None)
        self.ctrader_auth_retry_at.pop(account_id, None)

    def update_credential_signature(
        self, account_id: str, signature: str
    ) -> str | None:
        """Store the account's credential signature; return the previous one.

        ``None`` means first sighting. The caller compares previous and new to
        decide whether the credentials rotated (which releases the auth block).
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

    def drop_shared_account_stop_refusals_except(
        self, deployment_ids: set[str]
    ) -> None:
        """Forget refusal alerts for deployments that are no longer STOPPED.

        Same episode rule as :meth:`drop_pending_cancel_passes_except`: a
        deployment that left STOPPED (or was deleted) must get a fresh ERROR
        if it is stopped again on the same unproven account.
        """
        for key in list(self.shared_account_stop_refusals):
            if key[0] not in deployment_ids:
                self.shared_account_stop_refusals.discard(key)

    # -- scoped shared-account STOPPED escalation -------------------------------

    def record_scoped_stop_blocked_pass(
        self, deployment_id: str, kind: str
    ) -> int:
        """Count one more pass the scoped sweep stayed blocked on ``kind``."""
        key = (str(deployment_id), str(kind))
        passes = self.scoped_stop_blocked_passes.get(key, 0) + 1
        self.scoped_stop_blocked_passes[key] = passes
        return passes

    def scoped_stop_blocked_escalation_due(
        self, deployment_id: str, kind: str, threshold: int
    ) -> bool:
        """Whether this pass earns the episode's one ERROR for ``kind``.

        True exactly once per ``(deployment_id, kind)`` per STOPPED episode:
        the first pass whose count reaches ``threshold``. Callers log WARNING
        on every pass and ERROR only when this returns True, so a blocker
        that persists for days cannot flood the ERROR channel.
        """
        key = (str(deployment_id), str(kind))
        if key in self.scoped_stop_blocked_alerted:
            return False
        if self.scoped_stop_blocked_passes.get(key, 0) < threshold:
            return False
        self.scoped_stop_blocked_alerted.add(key)
        return True

    def drop_scoped_stop_blocked_except(
        self, deployment_ids: set[str]
    ) -> None:
        """Forget scoped-stop escalation state for deployments no longer STOPPED.

        Same episode rule as :meth:`drop_pending_cancel_passes_except`: a
        deployment that left STOPPED (or was deleted) starts its next
        STOPPED episode with fresh WARNING->ERROR escalation.
        """
        for key in list(self.scoped_stop_blocked_passes):
            if key[0] not in deployment_ids:
                del self.scoped_stop_blocked_passes[key]
        for key in list(self.scoped_stop_blocked_alerted):
            if key[0] not in deployment_ids:
                self.scoped_stop_blocked_alerted.discard(key)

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
