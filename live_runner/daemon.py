from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import logging
import math
import os
import sys
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

if __name__ == "__main__":
    # `python -m live_runner.daemon` runs THIS module, imports first: everything below (pandas, the
    # broker SDKs, the database stores, the logger factory, Sentry) loads before any statement in
    # this file. Answering the CLI here, before those imports, is what makes `--help` side-effect
    # free: an agent - or an operator typo in a script - exits with usage instead of opening the
    # live database, running the migrations and starting a second daemon (#310).
    #
    # Nested inside this guard, above the heavy imports: this path loads only
    # `live_runner.daemon_cli`, which imports the standard library alone.
    from live_runner.daemon_cli import main as _daemon_cli_main

    raise SystemExit(_daemon_cli_main(sys.argv[1:]))


import live_runner.daemon_supervisor as daemon_supervisor
from live_runner.account_order_lock import (
    AccountOrderLockTimeoutError,
    account_lock_held_by_current_task,
    account_order_lock,
    account_order_placement,
)
from live_runner.account_routing import validate_live_account_routes
from live_runner.accounts_env import (
    DEFAULT_ACCOUNTS_ENV,
    parse_bool_env,
)
from live_runner.accounts_env import (
    load as load_accounts_env_values,
)
from live_runner.accounts_env import (
    mtime as accounts_env_mtime,
)
from live_runner.accounts_env import (
    resolve_path as resolve_accounts_env_path,
)
from live_runner.accounts_store import (
    get_live_account,
    list_live_accounts,
    save_live_balance,
)
from live_runner.base_adapter import (
    EXIT_ONLY_RISK_SIZING_MODE,
    EXIT_REPROTECTION_METADATA_KEY,
    LIVE_QUOTE_FUTURE_SKEW_SECONDS,
    QUOTE_TIME_RULE_IN_FUTURE,
    QUOTE_TIME_RULE_INVALID,
    QUOTE_TIME_RULE_MISSING,
    QUOTE_TIME_RULE_STALE,
    BaseLiveAdapter,
    BrokerOrderRejectedError,
    ControlOutcome,
    LivePipValue,
    LiveQuote,
    adapter_implements,
    coerce_positive_live_qty,  # noqa: F401 - entry gate delegates via daemon attrs
    is_order_not_submitted,
    is_unbounded_tp,  # noqa: F401 - entry gate delegates via daemon attrs
    live_quote_time_rule,
    order_not_submitted,
    read_adapter_qty_tolerance,
    validate_live_quote_prices,
)
from live_runner.broker_reconciliation import run_broker_reconciliation_loop
from live_runner.brokers import find_broker_spec
from live_runner.brokers.ctrader import REFRESH_TOKEN_ENV
from live_runner.brokers.ctrader import resolve_credentials as _resolve_ctrader_credentials_impl
from live_runner.control_state import (
    clear_live_deployment_stopped_enforced,
    list_live_loss_breaker_states,
    list_stopped_enforced_deployment_ids,
    mark_live_deployment_stopped_enforced,
)
from live_runner.ctrader_adapter import (
    CTraderApiError,
    CTraderAuthTerminalError,
    CTraderLiveAdapter,
    _is_terminal_auth_error,
)
from live_runner.daemon_supervisor import (
    ShutdownBudgetError,
    WorkerJoinTimeout,
    WorkerJoinUnsupportedError,
    daemon_lock_path,
    disconnect_adapter,
    join_default_executor,
    require_verifiable_worker_join,
    shutdown_cleanup,
    supervise_loop_tasks,
    validate_shutdown_budgets,
)
from live_runner.deployment_policy import (
    DEFAULT_SIGNAL_SOURCE,
    RETIRED_DISCORD_SIGNAL_SOURCE,
    normalize_deployment_status,
    normalize_signal_source,
    untradeable_signal_source_reason,
)
from live_runner.deployment_validation import validate_deployment
from live_runner.deployments_store import (
    LIVE_DISPATCH_ENTRY_STATUSES,
    LIVE_DISPATCH_EXIT_STATUSES,
    LIVE_SUBMISSION_CLAIM_TTL_SECONDS,
    claim_live_deployment_submission,
    list_live_deployments,
    list_live_deployments_for_account,
    release_live_deployment_submission,
    renew_live_deployment_submission,
)
from live_runner.exit_signals import (
    DEFAULT_QTY_TOLERANCE,
    EXIT_POSITION_SIDE_KEY,
    FULL_EXIT,
    ExitBelowStepError,
    ExitInFlightError,
    ExitInstruction,
    LedgerMismatchError,
    LotPositionUnresolvedError,
    NothingToExitError,
    broker_position_qty,
    ensure_ledgers_match_broker,
    exit_instruction_from_metadata,
    exit_intent_metadata,
    floor_exit_qty_to_step,
    is_exit_intent,
    is_exit_order,
    resolve_exit_order,
    usable_qty_tolerance,
)
from live_runner.internal_strategy_runner import (
    SUBMIT_OUTCOME_IGNORED,
    SUBMIT_OUTCOME_REFUSED,
    SUBMIT_OUTCOME_SUBMITTED,
    SUBMIT_OUTCOME_UNKNOWN,
    internal_runner_untradeable_reason,
    run_internal_strategy_loop,
)
from live_runner.kill_switch import (
    PENDING_CANCEL_ESCALATION_PASSES,
    SCOPED_STOP_BLOCKED_ESCALATION_PASSES,
    KillSwitchMode,
    KillSwitchState,
    LiveHaltError,
    enforce_live_kill_switch,
    read_kill_switch_state,
    refuse_entry_while_halted,  # noqa: F401 - entry gate delegates via daemon attrs
    sweep_pending_entry_cancels,
)
from live_runner.ledger.store import (
    LiveUnfilledEntryOrder,
    flag_live_ledger_reconciliation,
    get_account_net_filled_qty_by_deployment,
    get_live_signal_metadata,
    list_account_unfilled_exit_orders,
    list_live_deployment_entry_signal_ids,
    list_live_deployment_open_position_lots,
    list_live_deployment_order_refs_by_symbol,
    list_live_deployment_pending_entry_orders,
    list_live_deployment_signal_symbols,
    list_live_deployment_unfilled_entry_orders,
    list_live_deployment_unfilled_exit_orders,
    save_live_signal_rejection,
)
from live_runner.ledger.writer import LedgerReconciliationCause, flag_reconciliation
from live_runner.loss_breaker import (
    LossBreakerBreachError,
    account_deployment_trading_pnls,
    account_loss_breaker_limits,  # noqa: F401 - entry gate delegates via daemon attrs
    account_loss_breaker_scope,  # noqa: F401 - entry gate delegates via daemon attrs
    deployment_loss_breaker_limits,  # noqa: F401 - entry gate delegates via daemon attrs
    deployment_loss_breaker_scope,
    forget_pnl_unmeasurable_page_gaps,
    observe_account_loss_breaker_equity,
    refuse_entry_if_loss_breaker_latched,
    refuse_entry_if_loss_breaker_tripped,  # noqa: F401 - entry gate delegates via daemon attrs
    set_accounts_env_file,
)
from live_runner.pending_entries import (
    PENDING_ENTRY_SUPERSEDES_KEY,
    is_pending_entry_signal,
    pending_cancel_targets_by_symbol,
    pending_entry_spec,  # noqa: F401 - entry gate delegates via daemon attrs
)
from live_runner.pre_submit_caps import (
    PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS,  # noqa: F401 - entry gate delegates via daemon attrs
    enforce_pre_submit_caps,  # noqa: F401 - entry gate delegates via daemon attrs
    safe_max_leverage,  # noqa: F401 - entry gate delegates via daemon attrs
)
from live_runner.promotion import (
    enforce_promotion_gate,  # noqa: F401 - entry gate delegates via daemon attrs
    is_real_money,  # noqa: F401 - entry gate delegates via daemon attrs
)
from live_runner.protective_stop_maintenance import (
    run_protective_stop_maintenance_loop,
)
from live_runner.runtime import (
    LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS,
    current_runtime,
    ensure_runtime,
)
from live_runner.shutdown import (
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    EXIT_CLEANUP_TIMEOUT,
    EXIT_CRASH,
    EXIT_OK,
    EXIT_PATH_TIMEOUT_SECONDS,
    FORCED_EXIT_CODE,
    SENTRY_FLUSH_TIMEOUT_SECONDS,
    WORKER_JOIN_TIMEOUT_SECONDS,
    ShutdownCoordinator,
    SubmissionRefusedError,
    close_the_loop_bounded,
)
from live_runner.signal_archive import SignalDecisionRecorder
from live_runner.signal_sources.execution_timing import (
    _require_recognised_timeframe,
    timeframe_age_budget_seconds,
    timeframe_seconds,
)
from live_runner.trailing_stops import (
    LiveTrailingStopManager,
    adapter_live_trailing_modes,  # noqa: F401 - entry gate delegates via daemon attrs
    run_trailing_stops_loop,
    validate_adapter_trailing_timeframe,  # noqa: F401 - entry gate delegates via daemon attrs
)
from risk import (
    RiskConfig,
    RiskEngine,
    TradeSignal,
    coerce_setting_float,
    coerce_setting_int,
    effective_max_notional_per_trade,
)
from risk.live import (
    deployment_position_limits,
    entry_deviation_sl_fraction,
    entry_gate_settings,
    resolve_live_levels,
)
from risk.models import realized_risk_amount, realized_risk_percent
from risk.signal_levels import (
    UnknownSignalLevelKeysError,
    unknown_level_keys,  # noqa: F401 - entry gate delegates via daemon attrs
)
from scheduler.scheduler import ServiceScheduler
from shared.alerts import SHUTDOWN_FLUSH_SECONDS, close_alert_sink, install_alert_sink
from shared.alpaca_symbols import crypto_pair_key
from shared.constants import normalize_timeframe
from shared.db.core import DatabaseFileUnresolvableError
from shared.fill_keys import canonical_utc_timestamp
from shared.heartbeat import run_heartbeat_loop, stop_heartbeat
from shared.logging import ensure_log_dir, get_logger
from shared.models import (
    LiveAccountConfig,
    LiveBalanceRecord,
    LiveDeploymentConfig,
    LiveSignal,
    Service,
    ServiceStatus,
    ServiceType,
)
from shared.money import is_bool_value
from shared.sentry import capture_exception, flush_sentry, initialize_sentry
from shared.services_store import (
    list_services,
    update_service_status,
)
from shared.single_instance import (
    SingleInstanceError,
    SingleInstanceLock,
    keep_for_process_lifetime,
)
from shared.trailing import (
    ANY_BROKER,
    TRAILING_SL_CONFIG_METADATA_KEY,  # noqa: F401 - entry gate delegates via daemon attrs
    validate_live_deployment_trailing_mode,
    validate_trailing_sl_config,  # noqa: F401 - entry gate delegates via daemon attrs
)

# No I/O at import (G28): Sentry is initialised by ``initialize_runtime`` from
# the entry points (``main``/``run_daemon``), and ``get_logger`` creates its
# file only on the first emitted record, so importing this module - helpers,
# ``--help`` before the daemon_cli split, smoke scripts, tests - touches
# neither Sentry nor the filesystem.
logger = get_logger("live-runner")

_ACCOUNT_NOT_AUTHORIZED_LOG = (
    "Account %s not authorized for token; blocked and retried with a backoff"
)
# Not named after cTrader: an "unauthorized" answer from Alpaca takes the same
# block and backoff.
_ACCOUNT_AUTH_OUTAGE_LOG = (
    "The broker keeps refusing an account; it is neither traded nor monitored "
    "until a retry succeeds"
)
_ACCOUNT_AUTH_OUTAGE_OVER_LOG = "The broker accepts the account again"

BALANCE_POLL_INTERVAL_SECONDS = 60
DEPLOYMENT_POLL_INTERVAL_SECONDS = 10
# A broker-side ``pending_cancel`` order normally settles within seconds. A STOPPED
# deployment stays unstamped while one is listed (it could still fill); after
# PENDING_CANCEL_ESCALATION_PASSES consecutive enforcement passes (~1 minute at the
# poll interval) the WARNING becomes an ERROR so a stuck cancel reaches an operator.
# The kill switch's sweep applies the same rule to its own per-account counter.
# The per-deployment pass counts live on the DaemonRuntime
# (``runtime.pending_cancel_passes``), not in a module global (G28).


def initialize_runtime() -> None:
    """Process-level initialisation that must not run at import (G28).

    Everything the daemon used to do as an import side effect lives here and
    is called explicitly by the entry points: ``main`` (the CLI path through
    ``daemon_cli``) and ``run_daemon`` (the async entry embedders and tests
    drive directly). ``initialize_sentry`` is idempotent, so calling it from
    both is harmless; the order is unchanged - Sentry is up before the first
    log record, alert install or broker connect, exactly as the old
    import-time call guaranteed.

    It is deliberately NOT called from the order path: a logging or Sentry
    problem must never refuse an order (an exit that should flatten a
    position is sent even when ``LOG_DIR`` is broken). A process that drives
    ``prepare_order_with_risk``/``submit_order_with_risk`` without
    ``main``/``run_daemon`` - ``scripts/live_smoke.py`` is the in-repo
    example - must call ``initialize_runtime()`` itself first. Any NEW
    entry point added to this module MUST do the same - the AST pin in
    ``tests/test_live_no_import_side_effects.py`` only covers the names
    listed above, so the obligation lives here until the guard learns to
    enumerate. Keep it cheap and idempotent - do NOT add non-idempotent
    startup work (alert sink installs, DB connects, thread spawns) here;
    that belongs in ``run_daemon``/``main``.
    """
    # The daemon's mutable process state (G28 part 2): built here, at the one
    # seam every entry point already runs, so ``current_runtime()`` never has
    # to invent one. First, before anything that can raise: a logging or
    # Sentry problem must never leave the order path without a runtime.
    # Idempotent - an already-installed runtime is kept.
    ensure_runtime()
    # ``ensure_log_dir`` restores the fail-fast the old import-time
    # ``get_logger`` mkdir gave: a bad LOG_DIR raises here at startup rather
    # than silently dropping records at first emit.
    # (``exist_ok=True`` makes repeat calls cheap.)
    ensure_log_dir()
    initialize_sentry("live-runner")


def _is_terminal_ctrader_runtime_error(exc: BaseException | str) -> bool:
    if isinstance(exc, CTraderAuthTerminalError):
        return True
    if isinstance(exc, CTraderApiError) and _is_terminal_auth_error(
        exc.error_code, str(exc)
    ):
        return True
    message = str(exc).strip().lower()
    if not message:
        return False
    return any(
        marker in message
        for marker in (
            "trading account is not authorized",
            "account not authorized",
            "not authorized",
            "invalid token",
            "token invalid",
            "unauthorized",
        )
    )


def _is_ctrader_pending_deferred_error(exc: BaseException) -> bool:
    message = str(exc).strip().lower()
    if not message:
        return False
    if "deferred" not in message:
        return False
    return message.startswith("(15")


def _adapter_is_ready(adapter: BaseLiveAdapter) -> bool:
    if adapter._connected is False:
        return False
    if adapter._authenticated is False:
        return False
    return True


def _adapter_is_demo(adapter: BaseLiveAdapter) -> bool:
    """Whether this adapter provably routes to a demo/paper account.

    Fail closed on every uncertainty: an unknown adapter type, a missing flag,
    or a flag that is not literally ``True`` is not demo. The adapter's own
    ``is_demo`` property resolves the flag through the broker registry
    (Alpaca ``paper``, cTrader ``demo``).

    Deliberately reads the adapter and not ``LiveAccountConfig.is_demo``: the
    account row's flag is not populated by ``ensure_live_account``, so gating on
    it would reject every account. The adapter is also the object that actually
    sends orders, so its own flag is the closer one to the risk.
    """
    return adapter.is_demo is True


def _trailing_eligible_adapters(
    adapters: Mapping[str, BaseLiveAdapter],
) -> dict[str, BaseLiveAdapter]:
    """Adapters whose broker-side stops the trailing loop (#167) may amend.

    The same bar every order has to clear: connected, and provably
    demo/paper. The real-money hard block therefore also covers stop
    amendments, not only new orders.
    """
    return {
        account_id: adapter
        for account_id, adapter in list(adapters.items())
        if _adapter_is_ready(adapter) and _adapter_is_demo(adapter)
    }


def _protective_maintenance_eligible_adapters(
    adapters: Mapping[str, BaseLiveAdapter],
) -> dict[str, BaseLiveAdapter]:
    """Adapters whose protective stops the maintenance pass may heal.

    Ready adapters of ANY money mode - deliberately NOT
    ``_trailing_eligible_adapters``. This pass only restores or replaces
    protection an entry already carries (and closes a position whose
    recorded stop is already through the market); it never opens exposure.
    The platform's real-money hard block lives at adapter construction -
    a real-money adapter never connects, so it never reaches this loop at
    all - and when that block is lifted this loop is the coverage real
    accounts need: without it a real position's stop would die at the
    broker's ~90-day aged cancel with no replacement until the next
    connect. Maintainer decision (PR #435 re-review, section 5).
    """
    return {
        account_id: adapter
        for account_id, adapter in list(adapters.items())
        if _adapter_is_ready(adapter)
    }


def _raw_bool_text(value: object) -> str | None:
    """Normalize a config value to text for boolean parsing.

    None means "not configured" so the caller's default applies; an empty
    string is deliberately NOT collapsed to None — a typo'd/blank value must
    surface as a strict-parse error instead of silently enabling the default.
    """
    if value is None:
        return None
    return str(value)


def _accounts_env_file(accounts_env: Path | str | None) -> Path:
    """Resolve a named-or-default accounts env file at call time.

    The three loops below used to freeze ``accounts_env: Path = DEFAULT_ACCOUNTS_ENV`` in their
    signatures, which bound the path at import time and ignored every later redirect of the module
    constant. Resolving here keeps the default honest.
    """
    return resolve_accounts_env_path(accounts_env, default=DEFAULT_ACCOUNTS_ENV)


def _load_accounts_env_values(accounts_env: Path) -> dict[str, str]:
    return load_accounts_env_values(accounts_env)


def _accounts_env_mtime(accounts_env: Path) -> int | None:
    return accounts_env_mtime(accounts_env)


def _recover_failed_services() -> list[Service]:
    """Retry FAILED services on startup; never resurrect PAUSED/STOPPED ones.

    PAUSED/STOPPED encode operator intent and must survive a daemon restart.
    FAILED is system state (e.g. transient auth/network) and is safe to retry.
    DISCORD_BOT rows are skipped entirely: Discord signal ingestion was
    removed, so nothing can run one again and a FAILED row stays FAILED.
    """
    services = list_services()
    for service in services:
        if service.status != ServiceStatus.FAILED:
            continue
        if service.type == ServiceType.DISCORD_BOT:
            # Discord signal ingestion was removed: nothing can run a discord
            # bot service again, so a FAILED row stays FAILED rather than
            # flipping to a RUNNING nothing executes.
            continue
        # The write is conditional on the row still not being PAUSED, so a
        # pause that landed after the list read wins. Only arm the reconnect
        # floor when the service actually moved to RUNNING.
        recovered = update_service_status(
            str(service.id),
            ServiceStatus.RUNNING,
            respect_operator_intent=True,
        )
        if recovered is None or recovered.status != ServiceStatus.RUNNING:
            logger.info(
                "Not recovering a service whose operator paused it",
                extra={"data": {"service_id": str(service.id)}},
            )
    return list_services()


def _resolve_ctrader_credentials(
    env_values: Mapping[str, str],
) -> tuple[str, str, str, str, bool] | None:
    return _resolve_ctrader_credentials_impl(env_values)


def _ctrader_credentials_signature(env_values: Mapping[str, str]) -> str:
    credentials = _resolve_ctrader_credentials(env_values)
    if credentials is None:
        return "missing"
    app_id, app_secret, access_token, refresh_token, demo = credentials
    payload = "\0".join((app_id, app_secret, access_token, refresh_token, str(demo)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ctrader_credentials_signature_safe(env_values: Mapping[str, str]) -> str:
    """Credential signature that survives a strict-parse config error.

    A typo'd boolean in `.accounts.env` must not abort the deployment sync
    iteration for every account (the loop's only handler is the generic
    `except Exception`). A stable error signature instead blocks rotation —
    the account is skipped when its adapter is (re)created, which surfaces
    the invalid value through the per-account error log.
    """
    try:
        return _ctrader_credentials_signature(env_values)
    except ValueError:
        return "invalid-credentials"


def _refresh_ctrader_blocked_state_for_accounts(
    accounts: list[LiveAccountConfig],
    env_values: Mapping[str, str],
) -> set[str]:
    runtime = current_runtime()
    changed_account_ids: set[str] = set()
    for account in accounts:
        if account.broker != "ctrader":
            continue
        account_id = account.id
        signature = _ctrader_credentials_signature_safe(env_values)
        previous = runtime.update_credential_signature(account_id, signature)
        if previous is None or previous == signature:
            continue
        changed_account_ids.add(account_id)
        if account_id in runtime.ctrader_auth_blocked_accounts:
            logger.info(
                "cTrader account credentials changed; releasing auth block",
                extra={"data": {"account_id": account_id}},
            )
        # Released, not cleared: the change can be our own token refresh, made
        # while the broker was refusing this account. A reset failure count
        # would restart the backoff, and refresh again, on every attempt.
        runtime.release_ctrader_block(account_id)
        runtime.allow_refresh_for_entered_credentials(
            account_id, str(env_values.get(REFRESH_TOKEN_ENV) or "").strip()
        )
    return changed_account_ids


def _clear_ctrader_blocked_state(account_id: str) -> None:
    current_runtime().clear_ctrader_block(account_id)


def _forget_unneeded_ctrader_outages(needed_account_ids: set[str]) -> None:
    """Drop the refusal history of accounts no deployment needs any more.

    Without an adapter, ``_disconnect_inactive_adapters`` never sees them. A
    deployment started later would inherit the old outage: a long first wait,
    and no page because that outage already had one. ``needed_account_ids`` has
    to include the blocked accounts that are still needed.
    """
    for account_id in (
        current_runtime().ctrader_auth_failure_counts.keys() - needed_account_ids
    ):
        _clear_ctrader_blocked_state(account_id)


def _block_ctrader_account(account_id: str, exc: BaseException | str) -> None:
    if not isinstance(exc, CTraderAuthTerminalError) and not _is_terminal_ctrader_runtime_error(
        exc
    ):
        return
    reason = str(exc).strip() or "cTrader authorization failed"
    if current_runtime().block_ctrader_account(account_id, reason):
        logger.error(
            _ACCOUNT_AUTH_OUTAGE_LOG,
            extra={
                "data": {
                    "account_id": account_id,
                    "alert": "account_auth_outage",
                    "error": reason,
                }
            },
        )


async def _release_due_ctrader_blocks(
    active_tasks: dict[str, asyncio.Task[None]],
) -> None:
    """Let auth-blocked accounts try to connect again once their backoff is over.

    A listener that is still running belongs to the adapter the block
    discarded. It ends here: ``_start_missing_tasks`` would take it for the
    listener of the account's next adapter and leave that one without any.
    """
    released = current_runtime().release_due_ctrader_blocks()
    for account_id in released:
        logger.info(
            "cTrader auth block backoff elapsed; retrying the account",
            extra={"data": {"account_id": account_id}},
        )
    await _cancel_listener_tasks(released, active_tasks)


async def _cancel_listener_tasks(
    account_ids: Iterable[str], active_tasks: dict[str, asyncio.Task[None]]
) -> None:
    """Cancel the accounts' execution listeners and wait until they ended.

    A listener that already ended stays in the map: its exception is logged by
    ``_cleanup_finished_listener_tasks``.
    """
    cancelled_tasks: list[asyncio.Task[None]] = []
    for account_id in sorted(account_ids):
        task = active_tasks.get(account_id)
        if task is not None and not task.done():
            del active_tasks[account_id]
            task.cancel()
            cancelled_tasks.append(task)
    if cancelled_tasks:
        await asyncio.gather(*cancelled_tasks, return_exceptions=True)


def _risk_config_for_deployment(deployment: LiveDeploymentConfig) -> RiskConfig:
    # Improvement-run G03: the settings -> RiskConfig mapping lives in
    # ``RiskConfig.from_settings``, so the live defaults are the dataclass
    # fields instead of a second copy of the literals here.
    return RiskConfig.from_settings(deployment.settings)


def _deployment_allows_short(deployment: LiveDeploymentConfig) -> bool:
    settings = deployment.settings or {}
    configured = deployment.signal_config or {}
    value = configured.get("allow_short", settings.get("allow_short", False))
    return parse_bool_env("allow_short", _raw_bool_text(value), default=False)


def _deployment_signal_timeframe(deployment: LiveDeploymentConfig) -> str:
    """The deployment's own signal timeframe, resolved by the model."""
    return deployment.signal_timeframe


def _live_account_broker_login(account_id: str) -> str:
    """Return the broker-reported account number for a local account id.

    Alpaca reports an account number (e.g. ``PA35HB6T7815``) and cTrader a
    ctid; both live in ``broker_login``/``ctid``. Routing checks compare against
    that broker identity because the local id is a different identifier space.
    Returns an empty string when the account is unknown, which makes routing
    validation fail closed.
    """
    try:
        account = get_live_account(str(account_id))
    except Exception as exc:  # except-kind: money-decision
        # `exception()` and not `error()`: this is an unexpected failure on the
        # routing path, and the traceback is the only thing that says whether the
        # account lookup itself blew up or something below it did. The empty
        # string returned here makes routing fail closed, so without the
        # traceback the operator sees a refusal with no cause.
        logger.exception(
            "Could not resolve broker identity for account",
            extra={"data": {"account_id": account_id, "error": repr(exc)}},
        )
        return ""
    if account is None:
        return ""
    return str(getattr(account, "broker_login", "") or getattr(account, "ctid", "") or "")


# The budget derivation lives in `execution_timing.timeframe_age_budget_seconds`
# so `signal_is_fresh` and this gate share one source of truth - a duplicated
# constant here is what let the two freshness answers drift apart (#488).
_timeframe_age_budget_seconds = timeframe_age_budget_seconds


def _refuse_unrecognised_entry_timeframe(timeframe: str, *, is_exit: bool) -> None:
    """Refuse an entry whose timeframe label the execution vocabulary lacks.

    Runs before the stamp checks on purpose: a signal with no
    ``received_at`` skips the age gate entirely, and an unrecognised label
    must not slip through that skip (#522). Exits are never refused - a
    refused exit leaves the position open - and ``tick``/empty are
    recognised labels with no bar length.
    """
    if is_exit or normalize_timeframe(timeframe) in {"", "tick"}:
        return
    _require_recognised_timeframe(timeframe, "_validate_signal_age_before_wait")


def _unpinned_age_budget_seconds(timeframe: str, *, is_exit: bool) -> float:
    """Bar-length budget behind the ``max(300.0, 2 * budget)`` age gate.

    ``timeframe_age_budget_seconds`` refuses labels outside
    ``VALID_TIMEFRAMES``; on the exit path that refusal is downgraded to
    the 300s default every unlisted label had before the vocabulary check,
    because a refused exit leaves the position open (#522).
    """
    try:
        return _timeframe_age_budget_seconds(timeframe)
    except ValueError:
        if not is_exit:
            raise
        return 300.0


def _validate_signal_age_before_wait(
    signal: TradeSignal,
    deployment: LiveDeploymentConfig,
    *,
    timeframe: str,
    require_producer_timestamp: bool,
    is_exit: bool,
) -> None:
    """Fail closed on a signal that is already too old to trade.

    The candle-close wait can span minutes, so a signal that arrives stale (or
    with no producer timestamp at all) would otherwise be executed at the
    candle-close price on information that is no longer valid. The budget scales
    with the deployment's signal timeframe unless the operator pinned
    ``max_signal_age_seconds``.

    ``require_producer_timestamp`` is a required keyword, not a default, so a
    new caller has to state its policy instead of inheriting one: a producer
    that always stamps ``received_at`` asks for the fail-closed branch, one
    that does not passes False and only the stale/future checks apply.
    ``is_exit`` is required for the same reason: the timeframe-vocabulary
    refusal applies to entries only, because a refused exit leaves the
    position open (#522 maintainer decision).
    """
    raw_metadata = getattr(signal, "metadata", None)
    metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    configured = (deployment.signal_config or {}).get("max_signal_age_seconds")
    if configured is None:
        _refuse_unrecognised_entry_timeframe(timeframe, is_exit=is_exit)
    received_raw = str(metadata.get("received_at") or "").strip()
    if not received_raw:
        if require_producer_timestamp:
            raise ValueError("Signal is missing received_at")
        return
    try:
        received_at = datetime.fromisoformat(received_raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Signal has an invalid received_at timestamp") from exc
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=timezone.utc)
    if configured is None:
        max_age = max(
            300.0, 2.0 * _unpinned_age_budget_seconds(timeframe, is_exit=is_exit)
        )
    else:
        # An operator-pinned budget wins over the vocabulary check (#522):
        # the pin already answers the staleness question the label cannot,
        # so an unknown label is not refused and the pinned budget applies.
        # Through the shared coercer: a boolean or a non-finite value is a
        # config error, not a budget. `float(True)` silently means one
        # second.
        max_age = coerce_setting_float(configured, field_name="max_signal_age_seconds")
    if max_age <= 0:
        raise ValueError("max_signal_age_seconds must be positive")
    age_seconds = (datetime.now(timezone.utc) - received_at).total_seconds()
    if age_seconds < -300:
        raise ValueError("Signal timestamp is more than 5 minutes in the future")
    if age_seconds > max_age:
        raise ValueError(
            f"Signal is stale: age={age_seconds:.1f}s exceeds {max_age:.1f}s"
        )


#: Bound on one attribution read, which costs a broker round-trip per open
#: position. Its own name, not the pre-submit caps' constant, so that a future
#: divergence between the two budgets is a one-line change at a named site
#: instead of an edit to a shared constant that silently re-tunes both. The
#: value is derived from the pre-submit caps' budget today, so there is one
#: number to tune while they agree.
ATTRIBUTION_FETCH_TIMEOUT_SECONDS = PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS

#: The per-deployment count was measured by attribution on a shared hedged
#: book: positions whose openers resolve exclusively to this deployment's
#: entry signals, plus every position the resolution leaves unresolved
#: (fail closed - an unclassifiable position may be this deployment's own).
ATTRIBUTED_BASIS = "attributed"
#: The book cannot be split per deployment, so the ACCOUNT count was used as
#: this deployment's count. The number is the cap's measurement either way;
#: the basis only says which rule produced it, so a refusal cannot describe a
#: sibling's or a manual position as this deployment's own.
ACCOUNT_COUNT_BASIS = "account_count"
#: No count was measured at all, so no rule produced one. Returned beside a
#: ``None`` count, where the caps have nothing to check - a value that must
#: never be mistaken for either of the two rules above, because a refusal
#: built on it would describe positions that were never counted.
UNKNOWN_BASIS = "unknown"


#: Which setting each cap scope reads. Keyed by the exhaustive scope Literal, so
#: a new scope (or a misspelled one) fails type-checking instead of silently
#: falling back to one of the two keys and misnaming which limit bound.
_CAP_KEYS: dict[str, str] = {
    "account": "max_positions",
    "deployment": "max_deployment_positions",
}


class PositionLimitError(ValueError):
    """An open-position cap refused a live entry (#422).

    ``scope`` names which cap bound: ``"account"`` is ``max_positions`` -
    every open broker position on the account, whoever opened it - and
    ``"deployment"`` is ``max_deployment_positions`` - this deployment's
    positions. ``count`` and ``limit`` carry the measured count and the cap
    so the refusal says exactly what was full, and ``basis`` says which rule
    measured the deployment count, because on a book that cannot be split per
    deployment that count is the account count.
    """

    def __init__(
        self,
        *,
        scope: Literal["account", "deployment"],
        count: int,
        limit: int,
        account_id: str,
        deployment_id: str,
        symbol: str,
        basis: str = ATTRIBUTED_BASIS,
    ) -> None:
        self.scope = scope
        self.count = count
        self.limit = limit
        self.account_id = account_id
        self.deployment_id = deployment_id
        self.symbol = symbol
        self.basis = basis
        cap_key = _CAP_KEYS[scope]
        if scope == "account":
            what = "open broker positions on the account"
        elif basis == ACCOUNT_COUNT_BASIS:
            what = (
                "open broker positions on the account, counted as this "
                "deployment's because the book cannot be split per deployment"
            )
        else:
            what = (
                "open positions attributable to this deployment, plus any "
                "that could not be classified as foreign to it"
            )
        super().__init__(
            f"Refusing live entry for {symbol!r}: {count} {what} meets the "
            f"{scope} position cap {cap_key}={limit} "
            f"(account '{account_id}', deployment '{deployment_id}')"
        )


class UnmeasurablePositionsError(ValueError):
    """A configured position cap has no position count to check (#610)."""


def configured_position_caps(settings: Mapping[str, Any] | None) -> list[str]:
    """The position-cap keys the deployment's ``settings`` set explicitly.

    The built-in ``max_positions`` default does not count as configured.
    """
    values = settings or {}
    return [key for key in _CAP_KEYS.values() if values.get(key) is not None]


def _check_position_caps(
    signal: LiveSignal,
    deployment: LiveDeploymentConfig,
    *,
    current_positions: int | None,
    deployment_positions: int | None,
    deployment_positions_basis: str | None,
) -> None:
    """Refuse the entry when either open-position cap is full (#422).

    Split out of :func:`size_live_signal_for_submission` so sizing stays
    about sizing: the two caps, their counting rules and the pair of counts
    they need are one named unit. ``max_positions`` is the ACCOUNT-wide cap -
    every open broker position counts, whoever opened it; the risk engine's
    own position_limit check stays as the backstop for callers that bypass
    this function. ``max_deployment_positions`` counts THIS deployment's
    positions - attributed ones plus every unclassifiable one on a shared
    hedged book (fail closed), the account count everywhere else, which is
    why ``deployment_positions_basis`` travels with the count into the
    refusal.
    """
    trusted_positions = (
        coerce_setting_int(
            current_positions, field_name="current_positions", minimum=0
        )
        if current_positions is not None
        else 0
    )
    limits = deployment_position_limits(deployment.settings)
    if current_positions is not None and trusted_positions >= limits.account:
        raise PositionLimitError(
            scope="account",
            count=trusted_positions,
            limit=limits.account,
            account_id=deployment.account_id,
            deployment_id=str(deployment.id),
            symbol=signal.symbol,
        )
    if current_positions is None and deployment_positions is not None:
        # The other direction, so the pair cannot be satisfied with half of it:
        # a caller that measured this deployment's share but not the account's
        # would leave ``max_positions`` unchecked while looking complete.
        raise ValueError(
            "current_positions is required when deployment_positions is "
            "supplied: the account-wide cap measures every open position, and "
            "a one-sided count would leave it unchecked"
        )
    trusted_deployment_positions: int | None = None
    if deployment_positions is not None:
        trusted_deployment_positions = coerce_setting_int(
            deployment_positions,
            field_name="deployment_positions",
            minimum=0,
        )
    elif current_positions is not None and limits.deployment < limits.account:
        # The deployment cap is configured to bind below the account cap, so the
        # account count alone cannot measure it. Substituting the account count
        # would be right on a netted book and wrong on a shared hedged one,
        # where it charges siblings' and manual positions to this deployment and
        # refuses its entries while it holds none of its own; skipping the check
        # would leave the configured cap silently unenforced. Neither is
        # guessable here - the book shape is a broker read - so the omission is
        # refused loudly instead of being resolved into one of the two wrong
        # answers.
        #
        # Keyed off the CAP rather than off the count, deliberately: a
        # count-keyed branch is "unreachable" on the production path (the gate
        # always passes both counts), and an unreachable branch is exactly the
        # one a later edit drops. A cap-keyed one is a contract every caller of
        # the public sizing function has to satisfy whatever the count is, so
        # it fails loudly the day a caller forgets instead of silently skipping
        # a configured cap.
        raise ValueError(
            "deployment_positions is required when max_deployment_positions "
            "is below max_positions: this deployment's own open-position count "
            "cannot be derived from the account count, which on a book that can "
            "be split per deployment also counts its siblings' positions"
        )
    if deployment_positions is not None and deployment_positions_basis not in (
        ATTRIBUTED_BASIS,
        ACCOUNT_COUNT_BASIS,
    ):
        # One contract, checked once: a supplied count travels with the rule
        # that measured it. The wording of a deployment-scope refusal is the only
        # operator-facing statement of which rule applied, so it cannot be
        # defaulted - describing an account count as "attributable to this
        # deployment" sends the operator hunting positions it does not own.
        raise ValueError(
            f"deployment_positions_basis is required when deployment_positions "
            f"is supplied and must be {ATTRIBUTED_BASIS!r} or "
            f"{ACCOUNT_COUNT_BASIS!r}, got {deployment_positions_basis!r}"
        )
    if trusted_deployment_positions is not None and (
        trusted_deployment_positions >= limits.deployment
    ):
        # The count is supplied and the measuring rule validated above, so the
        # basis is a known literal here.
        basis = deployment_positions_basis or ATTRIBUTED_BASIS
        raise PositionLimitError(
            scope="deployment",
            count=trusted_deployment_positions,
            limit=limits.deployment,
            account_id=deployment.account_id,
            deployment_id=str(deployment.id),
            symbol=signal.symbol,
            basis=basis,
        )


def size_live_signal_for_submission(
    signal: LiveSignal,
    deployment: LiveDeploymentConfig,
    *,
    account_balance: float,
    current_exposure: float = 0.0,
    pip_value: float | None = None,
    current_positions: int | None = None,
    deployment_positions: int | None = None,
    deployment_positions_basis: str | None = None,
    broker_max_leverage: float | None = None,
) -> LiveSignal:
    """Size a live entry with the deployment's risk config.

    Levels come from :func:`risk.live.resolve_live_levels`, the one resolver the
    submission path also uses (#125): entry is metadata ``entry_price`` else
    ``theoretical_price``, SL/TP the shared metadata aliases. Only trade
    descriptors (levels, ATR, timeframe) are read from the untrusted payload.

    Args:
        pip_value: Trusted account-currency P&L of one qty unit per 1.0 price
            move (#146), from the broker or the caller. Never read from signal
            metadata. ``None`` means 1.0, which is only right for a USD-quoted
            share/coin in a USD account; :func:`prepare_order_with_risk`, the
            only production caller, always passes a broker-resolved value.
        current_positions: Open-position count from the broker. ``None`` when
            the broker cannot report positions; the payload's
            ``current_positions`` is never used in its place. The entry gate
            refuses that case before sizing if a position cap is configured
            (#610).
        deployment_positions: Open positions charged to THIS deployment
            (#422), from ``_deployment_open_positions_count`` - attributed
            plus unclassifiable on a shared hedged book. ``None`` only
            when the account count itself is unknown - then the per-deployment
            cap is unchecked, exactly like the account cap is when
            ``current_positions`` is ``None``. Otherwise it always carries a
            count to check: the attributed-plus-unresolved one on a shared
            hedged book, and the account count everywhere else, so the cap
            still binds there.
        deployment_positions_basis: How that count was measured
            (:data:`ATTRIBUTED_BASIS` or :data:`ACCOUNT_COUNT_BASIS`). Required
            whenever a deployment-scope refusal can be raised, because the
            wording IS the operator-facing statement of which rule measured the
            count: describing an account count as "attributable to this
            deployment" sends the operator hunting positions it does not own.
            A caller that omits it while supplying a count that binds the
            deployment cap is refused rather than worded by default.
        broker_max_leverage: The broker's maximum leverage for the account and
            symbol (#240), already resolved by the caller (``None``/unusable
            fails closed to 1x). It bounds ``max_notional_per_trade`` above 1:
            the effective notional ceiling is
            ``min(configured, broker_max_leverage)``.

    The returned metadata carries the engine's quantity/risk figures and
    ``resolved_stop_loss``: the stop the engine actually sized on (the signal
    stop, or the fallback it resolved). Any payload value under that key is
    overwritten so it cannot diverge from the sized distance.
    """
    metadata: dict[str, object] = dict(signal.metadata or {})
    entry_price, stop_loss, take_profit = resolve_live_levels(signal)
    # Broker truth only. A payload count is dropped, not forwarded.
    metadata.pop("current_positions", None)
    trusted_positions = 0
    if current_positions is not None:
        trusted_positions = coerce_setting_int(
            current_positions, field_name="current_positions", minimum=0
        )
        metadata["current_positions"] = trusted_positions
    _check_position_caps(
        signal,
        deployment,
        current_positions=current_positions,
        deployment_positions=deployment_positions,
        deployment_positions_basis=deployment_positions_basis,
    )
    resolved_timeframe = (
        str(metadata.get("timeframe") or deployment.timeframe).strip() or deployment.timeframe
    )
    resolved_pip = (
        1.0
        if pip_value is None
        else coerce_setting_float(pip_value, field_name="pip_value", minimum=0.0)
    )

    trade_signal = TradeSignal(
        action=signal.action,
        symbol=signal.symbol,
        entry_price=entry_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        timeframe=resolved_timeframe,
        # Whitelist what the engine may read: the payload's ATR is a trade
        # descriptor; position state is broker truth.
        metadata={
            "atr": metadata.get("atr"),
            "current_positions": trusted_positions,
            "enforce_stop_direction": True,
        },
    )
    risk_config = _risk_config_for_deployment(deployment)
    sized_order = RiskEngine(risk_config).calculate_position_size(
        signal=trade_signal,
        account_balance=float(account_balance),
        pip_value=resolved_pip,
        current_exposure=float(current_exposure),
        # #240: max_notional_per_trade may exceed 1 (leverage); the broker
        # maximum for the account and asset bounds it, 1x when unknown.
        max_notional_per_trade=effective_max_notional_per_trade(
            risk_config.max_notional_per_trade, broker_max_leverage
        ),
    )

    metadata["qty"] = float(sized_order.position_size)
    metadata["explicit_qty"] = float(sized_order.position_size)
    # #84: live metadata carries the realized stop-loss amount (differs from
    # the policy figure on notional-cap).
    metadata["risk_amount"] = float(realized_risk_amount(sized_order))
    metadata["risk_percent"] = float(realized_risk_percent(sized_order, account_balance))
    metadata["risk_reward_ratio"] = (
        float(sized_order.risk_reward_ratio)
        if sized_order.risk_reward_ratio is not None
        else None
    )
    metadata["risk_timeframe"] = resolved_timeframe
    sized_stop = sized_order.resolved_stop_loss
    if sized_stop is not None:
        metadata["resolved_stop_loss"] = float(sized_stop)
    else:
        metadata.pop("resolved_stop_loss", None)
    return signal.model_copy(update={"metadata": metadata})


#: Gate settings and their defaults are validated by
#: :func:`risk.live.entry_gate_settings` (#125).

#: How far a quote time may lie in the future before it is treated as a clock
#: or feed fault rather than skew between our clock and the broker's. The rule
#: itself lives in :func:`live_runner.base_adapter.live_quote_time_rule` so the
#: entry gate, the pip-value conversion check and the pre-submit caps (#302)
#: share one implementation.
ENTRY_QUOTE_FUTURE_SKEW_SECONDS = LIVE_QUOTE_FUTURE_SKEW_SECONDS


def _utc_now() -> datetime:
    """The gate's clock (a seam so tests can freeze it)."""
    return datetime.now(timezone.utc)

#: Float slack for the gate comparison. Prices are decimal, so a quote exactly
#: at the threshold (e.g. (100 - 99.6) / 4) must not be rejected by binary
#: rounding noise (0.10000000000000142 > 0.1). 1e-9 of the stop distance is far
#: below any tradable price increment.
_ENTRY_DEVIATION_TOLERANCE = 1e-9

#: Metadata keys the entry-deviation gate writes. Always all of them, so a
#: payload value under one of these names can never survive to persistence.
_ENTRY_QUOTE_METADATA_KEYS = (
    "entry_quote_bid",
    "entry_quote_ask",
    "entry_quote_side",
    "entry_quote_price",
    "entry_quote_time",
    "entry_quote_source",
    "entry_quote_time_source",
    "entry_quote_age_seconds",
    "max_entry_quote_age_seconds",
    "entry_deviation_sl_fraction",
    "entry_deviation_direction",
    "max_entry_deviation_sl_fraction",
    "entry_gate_rejection_rule",
)

#: Rejection rules of the entry-deviation gate, checked in this order. Quote
#: freshness comes first: a quote that is not current says nothing about where
#: the market is, so no price rule may be judged on it. The crossed-level rules
#: come next: they name the more specific problem when the quote has also moved
#: further than the deviation limit.
ENTRY_GATE_RULE_QUOTE_TIME_MISSING = QUOTE_TIME_RULE_MISSING
ENTRY_GATE_RULE_QUOTE_TIME_INVALID = QUOTE_TIME_RULE_INVALID
ENTRY_GATE_RULE_QUOTE_TIME_IN_FUTURE = QUOTE_TIME_RULE_IN_FUTURE
ENTRY_GATE_RULE_QUOTE_STALE = QUOTE_TIME_RULE_STALE
ENTRY_GATE_RULE_AT_STOP_LOSS = "quote_at_or_beyond_stop_loss"
ENTRY_GATE_RULE_AT_TAKE_PROFIT = "quote_at_or_beyond_take_profit"
ENTRY_GATE_RULE_TOWARD_STOP_LOSS = "deviation_toward_stop_loss"
ENTRY_GATE_RULE_AWAY_FROM_STOP_LOSS = "deviation_away_from_stop_loss"

#: Attribute carrying the gate's quote/deviation record on a rejection
#: exception (#134), so the refusal can be persisted with the snapshot it was
#: judged against. Same marker pattern as ``order_not_submitted``.
_ENTRY_GATE_RECORD_ATTR = "_entry_gate_record"


def _entry_gate_record(exc: BaseException) -> dict[str, object] | None:
    """The quote record a gate rejection carries, if it carries one."""
    record = getattr(exc, _ENTRY_GATE_RECORD_ATTR, None)
    return record if isinstance(record, dict) else None


def _entry_gate_rejection_rule(
    action: str,
    *,
    quote_price: float,
    stop_loss: float,
    take_profit: float | None,
    deviation: float,
    max_fraction: float,
) -> str | None:
    """Which gate rule, if any, rejects a quote (#125, revised decision)."""
    buy = action == "buy"
    if (quote_price <= stop_loss) if buy else (quote_price >= stop_loss):
        return ENTRY_GATE_RULE_AT_STOP_LOSS
    if take_profit is not None and (
        (quote_price >= take_profit) if buy else (quote_price <= take_profit)
    ):
        return ENTRY_GATE_RULE_AT_TAKE_PROFIT
    if abs(deviation) - max_fraction > _ENTRY_DEVIATION_TOLERANCE:
        return (
            ENTRY_GATE_RULE_TOWARD_STOP_LOSS
            if deviation > 0
            else ENTRY_GATE_RULE_AWAY_FROM_STOP_LOSS
        )
    return None


def _quote_time_rule(
    timestamp: object, *, now: datetime, max_age_seconds: float
) -> tuple[str | None, float | None]:
    """Freshness verdict and age in seconds for a quote time (#125 review).

    Fails closed: a missing time, anything but a timezone-aware datetime, a
    time beyond the clock-skew allowance in the future, or a quote older than
    the limit all reject. The rule itself is shared with the pre-submit caps
    in :func:`live_runner.base_adapter.live_quote_time_rule`.
    """
    return live_quote_time_rule(timestamp, now=now, max_age_seconds=max_age_seconds)


def _validated_quote_prices(quote: object, *, symbol: str) -> tuple[float, float]:
    """The entry gate's quote check (#125).

    The rules live in :func:`~live_runner.base_adapter.validate_live_quote_prices`
    because cTrader's conversion chain (#146) validates the very same shape to
    size an entry from it; only the wording is this layer's.
    """
    return validate_live_quote_prices(quote, symbol=symbol, label="Broker quote")


# Upper bound for one quote fetch of the entry-deviation gate (#125). Above the
# adapters' own limits (cTrader: subscribe 10 s + quote 5 s), so it only cuts off
# a call that has no bound of its own (Alpaca's REST quote).
ENTRY_QUOTE_FETCH_TIMEOUT_SECONDS = 20.0


def _entry_quote_record(
    adapter: BaseLiveAdapter,
    signal: LiveSignal,
    quote: LiveQuote,
    *,
    bid: float,
    ask: float,
    max_age: float,
    extra: dict[str, object],
) -> tuple[dict[str, object], str | None, float | None]:
    """Persisted quote figures shared by the entry gates (#125, #527).

    Returns ``(record, freshness_rule, quote_age)``; ``extra`` carries the
    gate-specific keys (deviation figures, pending level) merged before
    ``entry_gate_rejection_rule``.
    """
    side = "ask" if signal.action == "buy" else "bid"
    quote_price = ask if signal.action == "buy" else bid
    quote_time = quote.timestamp if isinstance(quote, LiveQuote) else None
    time_rule, quote_age = _quote_time_rule(
        quote_time, now=_utc_now(), max_age_seconds=max_age
    )
    record: dict[str, object] = {
        "entry_quote_bid": bid,
        "entry_quote_ask": ask,
        "entry_quote_side": side,
        "entry_quote_price": quote_price,
        "entry_quote_time": quote_time.isoformat() if isinstance(quote_time, datetime) else None,
        "entry_quote_source": str(quote.source or type(adapter).__name__),
        "entry_quote_time_source": str(quote.timestamp_source or ""),
        "entry_quote_age_seconds": quote_age,
        "max_entry_quote_age_seconds": max_age,
        **extra,
        "entry_gate_rejection_rule": None,
    }
    return record, time_rule, quote_age


async def _check_entry_deviation(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    *,
    entry_price: float,
    stop_loss: float,
    take_profit: float | None,
) -> dict[str, object]:
    """Gate a live entry against the current broker quote (#125).

    The signal entry is compared with the side the market order fills
    against (ask for a buy, bid for a sell), as a fraction of the SL distance.
    It rejects (revised maintainer decision) when the quote is

    * at or beyond the SL (buy: ask <= SL, sell: bid >= SL),
    * at or beyond the TP, when one is set (buy: ask >= TP, sell: bid <= TP),
    * further than ``max_entry_deviation_sl_fraction`` of the SL distance from
      the entry in EITHER direction: toward the stop the setup may be invalid,
      away from it the order chases and a fixed stop risks more than sized.

    Before any price rule the quote must be current: a missing or invalid
    broker time, a time beyond ``ENTRY_QUOTE_FUTURE_SKEW_SECONDS`` in the
    future, or a quote older than ``max_entry_quote_age_seconds`` rejects (an
    after-hours "latest" quote can be hours old).

    The quote is a gate only: sizing has already run on the signal levels and
    is not touched.

    Fails closed: no quote support, a fetch error, or an unusable quote all
    reject the entry. Returns the quote/deviation figures to persist on the
    signal.
    """
    gate_settings = entry_gate_settings(deployment.settings)
    max_fraction = gate_settings.max_deviation_sl_fraction
    max_age = gate_settings.max_quote_age_seconds
    log_data: dict[str, object] = {
        "deployment_id": str(deployment.id),
        "account_id": deployment.account_id,
        "symbol": signal.symbol,
        "action": signal.action,
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "max_entry_deviation_sl_fraction": max_fraction,
        "max_entry_quote_age_seconds": max_age,
    }
    try:
        # Bounded here as well as in the adapters: a stalled broker call must
        # not stall dispatch. A late quote would fail the freshness rule anyway.
        quote = await asyncio.wait_for(
            adapter.get_quote(signal.symbol), timeout=ENTRY_QUOTE_FETCH_TIMEOUT_SECONDS
        )
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Live quote unavailable; refusing the entry (deviation gate fails closed)",
            extra={
                "data": {
                    **log_data,
                    "alert": "entry_quote_unavailable",
                    "error": str(exc),
                }
            },
        )
        raise ValueError(
            f"Refusing live entry for {signal.symbol}: no live broker quote for the "
            f"entry deviation gate ({type(exc).__name__}: {exc})."
        ) from exc
    try:
        bid, ask = _validated_quote_prices(quote, symbol=signal.symbol)
    except ValueError as exc:
        logger.warning(
            "Live quote unusable; refusing the entry (deviation gate fails closed)",
            extra={
                "data": {
                    **log_data,
                    "alert": "entry_quote_unusable",
                    "error": str(exc),
                }
            },
        )
        raise
    quote_price = ask if signal.action == "buy" else bid
    deviation = entry_deviation_sl_fraction(
        signal.action,
        entry_price=entry_price,
        stop_loss=stop_loss,
        quote_price=quote_price,
    )
    record, time_rule, quote_age = _entry_quote_record(
        adapter,
        signal,
        quote,
        bid=bid,
        ask=ask,
        max_age=max_age,
        extra={
            # Signed: positive = toward the stop, negative = away from it.
            "entry_deviation_sl_fraction": deviation,
            "entry_deviation_direction": (
                "toward_stop_loss"
                if deviation > 0
                else "away_from_stop_loss"
                if deviation < 0
                else "none"
            ),
            "max_entry_deviation_sl_fraction": max_fraction,
        },
    )
    side = "ask" if signal.action == "buy" else "bid"
    rule = time_rule or _entry_gate_rejection_rule(
        signal.action,
        quote_price=quote_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        deviation=deviation,
        max_fraction=max_fraction,
    )
    if rule is not None:
        record["entry_gate_rejection_rule"] = rule
        logger.warning(
            "Live entry deviation gate rejected the signal",
            extra={
                "data": {
                    **log_data,
                    **record,
                    "alert": "entry_deviation_gate_rejected",
                }
            },
        )
        error = ValueError(
            f"Refusing live entry for {signal.symbol}: entry deviation gate rejected "
            f"({rule}): signed deviation {deviation:.4f} of the SL distance "
            f"(positive = toward the stop), limit +/-{max_fraction}; quote time "
            f"{record['entry_quote_time']!r}, age {quote_age!r}s, limit {max_age}s "
            f"(entry={entry_price}, stop={stop_loss}, take_profit={take_profit}, "
            f"{side}={quote_price})."
        )
        # #134: the refusal is persisted with this record, so the quote the
        # signal was judged against survives the rejection instead of living
        # only in this log line.
        setattr(error, _ENTRY_GATE_RECORD_ATTR, record)
        raise error
    return record


async def _check_pending_entry_quote(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    *,
    pending_level: float,
) -> dict[str, object]:
    """Quote check for a resting stop/limit entry (#527).

    The market-entry deviation gate is meaningless for a pending order —
    the level IS the trigger and is meant to sit away from the market —
    so this keeps only what still matters: the broker quote must be
    reachable, well-formed and fresh (the same freshness rule as
    :func:`_check_entry_deviation`), proving the feed the resting order
    will fill against is live. Returns the quote figures to persist.
    """
    gate_settings = entry_gate_settings(deployment.settings)
    max_age = gate_settings.max_quote_age_seconds
    log_data: dict[str, object] = {
        "deployment_id": str(deployment.id),
        "account_id": deployment.account_id,
        "symbol": signal.symbol,
        "action": signal.action,
        "pending_level": pending_level,
        "max_entry_quote_age_seconds": max_age,
    }
    try:
        quote = await asyncio.wait_for(
            adapter.get_quote(signal.symbol), timeout=ENTRY_QUOTE_FETCH_TIMEOUT_SECONDS
        )
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Live quote unavailable; refusing the pending entry (fails closed)",
            extra={
                "data": {
                    **log_data,
                    "alert": "pending_entry_quote_unavailable",
                    "error": str(exc),
                }
            },
        )
        raise ValueError(
            f"Refusing pending live entry for {signal.symbol}: no live broker "
            f"quote for the freshness check ({type(exc).__name__}: {exc})."
        ) from exc
    try:
        bid, ask = _validated_quote_prices(quote, symbol=signal.symbol)
    except ValueError as exc:
        logger.warning(
            "Live quote unusable; refusing the pending entry (fails closed)",
            extra={
                "data": {
                    **log_data,
                    "alert": "pending_entry_quote_unusable",
                    "error": str(exc),
                }
            },
        )
        raise
    record, time_rule, quote_age = _entry_quote_record(
        adapter,
        signal,
        quote,
        bid=bid,
        ask=ask,
        max_age=max_age,
        extra={"pending_entry_level": pending_level},
    )
    if time_rule is not None:
        record["entry_gate_rejection_rule"] = time_rule
        logger.warning(
            "Pending entry quote freshness gate rejected the signal",
            extra={
                "data": {
                    **log_data,
                    **record,
                    "alert": "pending_entry_quote_stale",
                }
            },
        )
        error = ValueError(
            f"Refusing pending live entry for {signal.symbol}: quote freshness "
            f"gate rejected ({time_rule}): quote time {record['entry_quote_time']!r}, "
            f"age {quote_age!r}s, limit {max_age}s."
        )
        setattr(error, _ENTRY_GATE_RECORD_ATTR, record)
        raise error
    return record


# Upper bound for resolving one pip value (#146): the account and asset lookups
# plus up to MAX_CONVERSION_HOPS conversion quotes, each bounded by the adapter.
PIP_VALUE_FETCH_TIMEOUT_SECONDS = 60.0

#: Metadata keys the pip-value resolution writes. Always all of them, so a
#: payload value under one of these names can never survive to persistence
#: or reach the adapter (cTrader reads ``pip_value_units_per_qty``).
_PIP_VALUE_METADATA_KEYS = (
    "pip_value",
    "pip_value_source",
    "pip_value_units_per_qty",
    "pip_value_conversion_rate",
    "pip_value_quote_asset",
    "pip_value_account_asset",
    "pip_value_conversion_symbols",
    "pip_value_conversion_quote_times",
    "pip_value_conversion_quote_ages_seconds",
)


def _pip_value_record(pip_value: float, *, source: str) -> dict[str, object]:
    record: dict[str, object] = dict.fromkeys(_PIP_VALUE_METADATA_KEYS)
    record["pip_value"] = float(pip_value)
    record["pip_value_source"] = source
    return record


async def _resolve_live_pip_value(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
) -> tuple[float, dict[str, object]]:
    """The broker's pip value for a live entry, failing closed (#146).

    The value is the account-currency P&L of one adapter qty unit per 1.0
    price move (:class:`~live_runner.base_adapter.LivePipValue`). It never
    comes from signal metadata. With an implicit 1.0, cTrader FX entries were
    sized ~1000x too large (a 0.036 USD budget became a 36.18 USD loss at the
    stop on the demo).

    Refuses the entry, with a logged reason, when the adapter cannot provide
    one, the call fails or times out, the value is not finite and positive, or
    a conversion quote it was derived from is missing a time, in the future or
    older than the deployment's ``max_entry_quote_age_seconds`` (the same
    freshness rule as the entry gate). Returns the value and the record to
    persist on the signal.
    """
    log_data: dict[str, object] = {
        "deployment_id": str(deployment.id),
        "account_id": deployment.account_id,
        "symbol": signal.symbol,
    }

    def _refuse(reason: str) -> ValueError:
        logger.warning(
            "Pip value unavailable; refusing the entry (sizing fails closed)",
            extra={
                "data": {
                    **log_data,
                    "alert": "entry_pip_value_unavailable",
                    "reason": reason,
                }
            },
        )
        return ValueError(
            f"Refusing live entry for {signal.symbol}: no trusted pip value in account "
            f"currency ({reason})."
        )

    try:
        resolved = await asyncio.wait_for(
            adapter.get_pip_value(signal.symbol), timeout=PIP_VALUE_FETCH_TIMEOUT_SECONDS
        )
    except Exception as exc:  # except-kind: money-decision
        raise _refuse(f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(resolved, LivePipValue):
        raise _refuse(f"adapter returned {type(resolved).__name__}, not LivePipValue")
    try:
        value = coerce_setting_float(resolved.value, field_name="pip value")
        units_per_qty = coerce_setting_float(resolved.units_per_qty, field_name="units per qty")
        rate = coerce_setting_float(resolved.conversion_rate, field_name="conversion rate")
    except ValueError as exc:
        raise _refuse(str(exc)) from exc
    if value <= 0 or units_per_qty <= 0 or rate <= 0:
        raise _refuse(
            f"pip value {value!r}, units per qty {units_per_qty!r} and conversion rate "
            f"{rate!r} must all be > 0"
        )
    if not math.isclose(value, units_per_qty * rate, rel_tol=1e-9, abs_tol=0.0):
        raise _refuse(
            f"pip value {value!r} != units per qty {units_per_qty!r} * conversion rate {rate!r}"
        )
    converts = resolved.quote_asset != resolved.account_asset or not math.isclose(
        rate, 1.0, rel_tol=1e-12
    )
    if converts and not resolved.conversion_quotes:
        raise _refuse(f"conversion rate {rate!r} came without the quotes it was derived from")
    max_age = entry_gate_settings(deployment.settings).max_quote_age_seconds
    now = _utc_now()
    quote_times: list[str] = []
    quote_ages: list[float | None] = []
    for index, quote in enumerate(resolved.conversion_quotes):
        hop = (
            resolved.conversion_symbols[index]
            if index < len(resolved.conversion_symbols)
            else f"hop {index}"
        )
        quote_time = quote.timestamp if isinstance(quote, LiveQuote) else None
        rule, age = _quote_time_rule(quote_time, now=now, max_age_seconds=max_age)
        if rule is not None:
            raise _refuse(
                f"conversion quote {hop} rejected ({rule}): time {quote_time!r}, "
                f"age {age!r}s, limit {max_age}s"
            )
        quote_times.append(quote_time.isoformat() if isinstance(quote_time, datetime) else "")
        quote_ages.append(age)
    record = _pip_value_record(value, source=str(resolved.source or type(adapter).__name__))
    record.update(
        {
            "pip_value_units_per_qty": units_per_qty,
            "pip_value_conversion_rate": rate,
            "pip_value_quote_asset": str(resolved.quote_asset),
            "pip_value_account_asset": str(resolved.account_asset),
            "pip_value_conversion_symbols": list(resolved.conversion_symbols),
            "pip_value_conversion_quote_times": quote_times,
            "pip_value_conversion_quote_ages_seconds": quote_ages,
        }
    )
    logger.info(
        "Resolved live pip value",
        extra={"data": {**log_data, **record}},
    )
    return value, record


def _position_qty_tolerance(adapter: BaseLiveAdapter, symbol: str) -> float:
    """The instrument's quantity precision, or the strict default.

    An adapter that cannot say (no method, an error, a nonsensical value) gets
    the strict default: an unknown precision must never widen the match.
    """
    read = read_adapter_qty_tolerance(adapter, symbol)
    if read.status == "unsupported":
        return DEFAULT_QTY_TOLERANCE
    if read.status == "error":
        logger.warning(
            "Could not read the instrument quantity precision; using the strict default",
            extra={"data": {"symbol": symbol, "error": str(read.error)}},
        )
        return DEFAULT_QTY_TOLERANCE
    raw = read.raw
    tolerance = usable_qty_tolerance(raw)
    if tolerance == DEFAULT_QTY_TOLERANCE and raw != DEFAULT_QTY_TOLERANCE:
        logger.warning(
            "Adapter reported an unusable quantity precision; using the strict default",
            extra={"data": {"symbol": symbol, "reported": repr(raw)}},
        )
    return tolerance


def _round_exit_qty_to_adapter_step(
    adapter: BaseLiveAdapter, symbol: str, qty: float

) -> float:
    """``qty`` floored to the adapter's exit quantity step for ``symbol``.

    An adapter that names no step is left to its own conversion (both real
    adapters name one and floor exits again themselves). An adapter that
    claims the step but cannot report it — a contract violation, not
    "unsupported" — propagates its ``NotImplementedError`` so the exit is
    refused rather than submitted unrounded. Raises
    :class:`ExitBelowStepError` when less than one step remains.
    """
    if not adapter_implements(adapter, BaseLiveAdapter.exit_qty_step):
        return float(qty)
    step_raw = adapter.exit_qty_step(symbol)
    # (#601) ``float(True)`` is ``1.0`` — a boolean step would floor every exit
    # to whole units. Deliberately stricter than the entry-side reader
    # (``pre_submit_caps._adapter_qty_step`` returns ``None`` there): an exit
    # cannot degrade to "adapter names no step" because this floor IS the
    # step application — refuse, never guess.
    if is_bool_value(step_raw):
        raise ValueError(
            f"exit quantity step for {symbol} must be a number, got {step_raw!r}"
        )
    return floor_exit_qty_to_step(symbol, qty=qty, step=float(step_raw))


def _log_exit_below_step(
    account_id: str, deployment: LiveDeploymentConfig, symbol: str, exc: ExitBelowStepError
) -> None:
    logger.warning(
        "Exit signal ignored: the exit is below the instrument's quantity step",
        extra={
            "data": {
                "account_id": account_id,
                "deployment_id": str(deployment.id),
                "symbol": symbol,
                "requested_qty": exc.requested_qty,
                "qty_step": exc.qty_step,
                "reason": str(exc),
            }
        },
    )


def _describe_exit_rows(
    rows: Iterable[Mapping[str, Any]], deployment: LiveDeploymentConfig
) -> str:
    return ", ".join(
        f"signal {row.get('signal_id')} / order {row.get('broker_order_id') or '?'}"
        + (
            ""
            if str(row.get("deployment_id") or deployment.id) == str(deployment.id)
            else f" of deployment {row.get('deployment_id')}"
        )
        for row in rows
    )


def _exit_targets_same_lot(row: Mapping[str, Any], target_signal_id: str | None) -> bool:
    """Whether a pending exit row can still be closing the incoming exit's lot.

    #382: per-lot exits of one deployment and symbol may work concurrently -
    each names the entry signal it closes (``exit_target_signal_id``). Two
    exits block each other only when they target the same lot, or when either
    side is untargeted (an untargeted close may take any lot, so it must be
    treated as potentially overlapping).
    """
    if not target_signal_id:
        return True
    row_target = str(
        (row.get("metadata") or {}).get("exit_target_signal_id") or ""
    ).strip()
    if not row_target:
        return True
    return row_target == target_signal_id


async def _ensure_no_exit_in_flight(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    symbol: str,
    *,
    target_signal_id: str | None = None,
) -> list[dict[str, Any]]:
    """Refuse while an earlier exit of THIS deployment may still be working.

    Returns the still-working exits of OTHER deployments on the account (empty
    when none), which the caller subtracts from the broker position it sizes
    against.

    Deployments on one account share a netted broker position. This
    deployment's own earlier exit blocks a new one: sizing off a ledger without
    its fills would close the same units twice. Another deployment's working
    exit must not drop this exit (a message fans out to every deployment, and
    with the market closed the first exit is always still working when the
    second is processed); its unfilled quantity is reserved instead.

    Earlier exits whose persisted fills cover what they asked for are done. Any
    other one is checked against the broker's working orders, by broker order id
    or by client order id (the signal id; the broker id can be missing when the
    response was lost). An adapter that cannot list its working orders cannot
    prove an earlier exit is over, so that refuses too. Raises
    :class:`ExitInFlightError`.
    """
    own = await asyncio.to_thread(
        list_live_deployment_unfilled_exit_orders, str(deployment.id), symbol
    )
    others = await asyncio.to_thread(
        _list_other_deployments_unfilled_exits, deployment, symbol
    )
    pending = [*own, *others]
    if not pending:
        return []
    try:
        working = {
            str(order_id) for order_id in await adapter.working_order_ids()
        }
    except NotImplementedError:
        raise ExitInFlightError(
            f"Refusing exit for {symbol}: a previous exit on this account is not "
            "known to be finished and this broker adapter cannot list its working "
            "orders to prove it."
        ) from None
    except Exception as exc:  # except-kind: money-decision
        raise ExitInFlightError(
            f"Refusing exit for {symbol}: a previous exit on this account is not "
            f"known to be finished and the broker's working orders could not be read "
            f"({exc})."
        ) from exc
    blocking = [
        row
        for row in pending
        if (row.get("broker_order_id") and str(row["broker_order_id"]) in working)
        or str(row.get("signal_id") or "") in working
    ]
    own_blocking = [
        row
        for row in blocking
        if str(row.get("deployment_id") or deployment.id) == str(deployment.id)
        and _exit_targets_same_lot(row, target_signal_id)
    ]
    if own_blocking:
        raise ExitInFlightError(
            f"Refusing exit for {symbol}: a previous exit of this deployment is "
            f"still working at the broker ({_describe_exit_rows(own_blocking, deployment)}); "
            "the ledger and the broker position do not include its fills yet."
        )
    # Only OTHER deployments' exits are returned for reservation: this
    # deployment's own working exits of different lots (#382) neither block
    # nor reserve against this close - each is sized off its own lot.
    return [
        row
        for row in blocking
        if str(row.get("deployment_id") or deployment.id) != str(deployment.id)
    ]


async def _adapter_account_type(adapter: BaseLiveAdapter) -> str | None:
    """The adapter's reported account type, or ``None`` when unreadable.

    ``None`` covers every non-answer: the adapter has no ``account_type``,
    the read raised, or it returned nothing usable. Any caching of an
    unreadable read is the adapter's own responsibility
    (``CTraderLiveAdapter`` negatively caches for ``_ACCOUNT_TYPE_RETRY_SECONDS``);
    this probe calls ``account_type()`` on every pass and does not cache
    itself.
    """
    if not adapter_implements(adapter, BaseLiveAdapter.account_type):
        return None
    try:
        account_type = await adapter.account_type()
    except NotImplementedError:
        return None
    except Exception as exc:  # except-kind: money-decision
        # WARNING, not ERROR: this probe runs on every caller (exit sizing
        # included), so during a broker outage the ERROR channel would fill
        # with retries of one transient read. The scoped-STOPPED path still
        # emits its own once-per-episode ERROR via the refusal alert.
        logger.warning(
            "account_type() raised during the hedged-account check; treating "
            "the account as unproven",
            extra={"data": {"adapter": type(adapter).__name__, "error": repr(exc)}},
        )
        return None
    normalized = str(account_type or "").strip()
    return normalized or None


async def _adapter_proven_hedged(adapter: BaseLiveAdapter) -> bool:
    """Whether ``account_type()`` proves the account hedges positions (#422).

    "Proven" means the broker explicitly reported ``"hedged"``; only that
    answer counts. Every other adapter, an unreadable read, a raised read and
    a non-hedging account all answer ``False`` - the netted sizing behaviour
    then applies unchanged.
    """
    return await _adapter_account_type(adapter) == "hedged"


def _pending_exit_position_id(row: Mapping[str, Any]) -> int | None:
    """The broker position id a pending exit row is pinned to, or ``None``."""
    metadata = row.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    return _position_row_id(metadata)


def _lot_unresolved_grace_key(
    deployment: LiveDeploymentConfig, symbol: str, target_signal_id: str
) -> tuple[str, str, str, str]:
    """The in-memory grace key for one lot's unresolved exit episode (#422)."""
    return (
        str(deployment.account_id),
        symbol.strip().upper(),
        str(deployment.id),
        target_signal_id,
    )


def _lot_unresolved_gap_bound_seconds(
    deployment: LiveDeploymentConfig,
) -> float:
    """Observation-gap bound for one deployment's unresolved-flag grace.

    The daemon observes a refused exit once per bar of the deployment's
    signal timeframe, so the bound is one bar plus a market-closure
    margin: per-bar spacing (including weekends and holidays) never
    resets the episode, but a refusal stale by far more than a bar does.
    An unrecognised timeframe label widens rather than narrows: the
    deployment's real cadence is unknown and could exceed the margin
    alone (e.g. a monthly bar), so the gap check is disabled for it -
    the pre-#551 behaviour for that deployment only - and the fallback
    is logged. ``None`` from ``timeframe_seconds`` means "no bar"
    (``tick``/empty): observations are event-driven and frequent, so the
    margin alone is already a generous bound.
    """
    timeframe = _deployment_signal_timeframe(deployment)
    try:
        bar_seconds = timeframe_seconds(timeframe)
    except ValueError:
        logger.warning(
            "Signal timeframe outside the execution vocabulary for the "
            "unresolved-flag gap bound; disabling the gap reset for this "
            "deployment",
            extra={
                "data": {
                    "deployment_id": str(deployment.id),
                    "timeframe": timeframe,
                }
            },
        )
        # ``inf``, not ``None``: ``None`` falls back to the instance bound,
        # which is finite and would still starve a deployment whose bars
        # are spaced wider than the market-closure margin.
        return float("inf")
    return LOT_UNRESOLVED_GAP_MARKET_MARGIN_SECONDS + (bar_seconds or 0)


def _reserved_by_other_exits(
    rows: Iterable[Mapping[str, Any]], *, close_action: str, symbol: str, deployment_id: str
) -> float:
    """Unfilled quantity of other deployments' working exits that close the same side.

    An exit row without a readable requested quantity cannot be sized: it raises,
    so the caller refuses rather than guessing how much is already spoken for.
    """
    reserved = 0.0
    for row in rows:
        action = str(row.get("action") or "").strip().lower()
        if action and action != close_action:
            continue
        requested = row.get("requested_qty")
        if requested is None or not math.isfinite(float(requested)):
            raise ExitInFlightError(
                f"Refusing exit for {symbol}: the working exit of deployment "
                f"{row.get('deployment_id')} (signal {row.get('signal_id')}) has no "
                "readable quantity, so what remains of the position for deployment "
                f"{deployment_id} cannot be told."
            )
        reserved += max(float(requested) - float(row.get("filled_qty") or 0.0), 0.0)
    return reserved


def _list_other_deployments_unfilled_exits(
    deployment: LiveDeploymentConfig, symbol: str
) -> list[dict[str, Any]]:
    return list_account_unfilled_exit_orders(
        deployment.account_id, symbol, exclude_deployment_id=str(deployment.id)
    )


def _exit_lock(account_id: str, symbol: str) -> asyncio.Lock:
    """The lock serialising exits of every deployment on one account and symbol.

    Held from sizing through submission (which persists the signal), so a second
    exit cannot size or pass :func:`_ensure_no_exit_in_flight` in the window where
    the first has read the broker position but not yet persisted its order. The
    in-flight guard covers what is already persisted; this covers dispatchers of
    this process racing before that. The locks live on the ``DaemonRuntime``
    (``runtime.exit_locks``), one map per running event loop (G28).
    """
    return current_runtime().exit_lock(account_id, symbol)


#: The per-account order-placement lock lives in ``live_runner.account_order_lock``
#: so broker adapters can take the same critical section as the daemon's submit
#: chokepoints (#362). These aliases keep the daemon's call sites and tests on
#: the names they already use.
_account_order_lock = account_order_lock
_account_order_placement = account_order_placement


async def _alert_ledger_mismatch(
    deployment: LiveDeploymentConfig,
    symbol: str,
    exc: LedgerMismatchError,
    *,
    own_qty: float,
    exit_qty: float,
) -> None:
    """Operator alert (ERROR, which Sentry turns into an event) for a ledger gap.

    The exit is still submitted, capped at the broker position (#121 decision 2).
    The residual risk is stated in the alert: on a netted account, a broker-side
    close made for another deployment lowers the broker position, and the cap
    then closes part of that deployment's share.

    A mismatch means a close the ledgers never saw happened - a flatten or a
    manual close no adapter could attribute (#144 decision). The ERROR alert is
    the surface; the durable ``ledger_reconciliation_required`` audit flag is
    what an operator and the periodic broker reconciliation (#330) act on.
    """
    await asyncio.to_thread(
        flag_live_ledger_reconciliation,
        account_id=deployment.account_id,
        symbol=symbol,
        cause="exit_ledger_mismatch",
        detail={
            "deployment_id": str(deployment.id),
            "own_ledger_qty": float(own_qty),
            "exit_qty_before_step": float(exit_qty),
            "reason": str(exc),
            **exc.log_data(),
        },
    )
    logger.error(
        "ALERT: deployment ledgers do not match the broker position; submitting "
        "the exit capped at the broker position. If another deployment's "
        "position was closed broker-side, this exit may close part of that "
        "deployment's share; reconcile the ledgers",
        extra={
            "data": {
                "alert": "exit_ledger_mismatch",
                "account_id": deployment.account_id,
                "deployment_id": str(deployment.id),
                "symbol": symbol,
                "own_ledger_qty": float(own_qty),
                "exit_qty_before_step": float(exit_qty),
                "reason": str(exc),
                **exc.log_data(),
            }
        },
    )


async def prepare_exit_intent_order(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    *,
    instruction: ExitInstruction | None = None,
) -> tuple[LiveSignal, float]:
    """Size an exit against this deployment's own position (#121).

    Every exit goes through here: a parsed exit/close message (its instruction is
    read from the metadata) and a plain or momentum-reversal SELL on a deployment
    that cannot short (``instruction`` is a full exit). The quantity is the
    deployment's net persisted fills for the symbol (the ledger), capped at the
    broker position, times the instruction's fraction, so another deployment's
    share of a netted position stays open. The close side comes from that
    position, never from the message. No earlier exit of this deployment and
    symbol may still be working. When the ledgers of the deployments on the
    account do not add up to the broker position (or the own quantity exceeds
    it), the capped exit still goes out and an ERROR alert is logged.

    Raises :class:`NothingToExitError` when there is nothing of this
    deployment's to close (the caller logs and ignores it),
    :class:`ExitInFlightError` while an earlier exit may be working, and
    ``ValueError`` when a close would be ambiguous or would extend exposure.
    Nothing here places an order.

    Deliberately independent of the entry path (no risk sizing, no SL/TP guard).
    This function checks no deployment status itself: the caller's status gate decides
    ("ACTIVE or PAUSED for a close", #126), so an exit on a PAUSED deployment does get
    here and is sized like any other - a pause stops new positions, not closes.
    """
    metadata = dict(signal.metadata or {})
    if instruction is None:
        instruction = exit_instruction_from_metadata(metadata)
    # #382: a per-lot exit names the entry signal whose residual quantity it
    # closes. The lot's own residual - not the deployment's whole net ledger -
    # is what this order may take, and on a hedging broker the order is pinned
    # to the position that entry opened.
    target_signal_id = str(metadata.get("exit_target_signal_id") or "").strip()
    if not adapter_implements(adapter, BaseLiveAdapter.get_positions):
        raise ValueError("Exit signal requires a broker adapter with get_positions support")
    hedged_book = await _adapter_proven_hedged(adapter)
    # One exit at a time per deployment, symbol and lot: a second exit sized
    # while the first is still working would size off a ledger without its
    # fills. Exits of *different* lots do not block each other.
    other_working = await _ensure_no_exit_in_flight(
        adapter,
        deployment,
        signal.symbol,
        target_signal_id=target_signal_id or None,
    )
    positions = list(await adapter.get_positions())
    ledgers = await asyncio.to_thread(
        get_account_net_filled_qty_by_deployment, deployment.account_id, signal.symbol
    )
    ledger_qty = float(ledgers.get(str(deployment.id), 0.0))
    sizing_positions = positions
    exit_position_id: int | None = None
    ledger_match_qty: float | None = None
    lots: list[dict[str, Any]] | None = None
    if (
        not target_signal_id
        and hedged_book
        and abs(ledger_qty) > 1e-9
    ):
        # #422: an untargeted exit on a hedging book cannot prove which
        # position is its own - but when the deployment has exactly one open
        # lot the daemon targets it itself, the same pin the runner would
        # have stamped. Zero or several lots (or an unreadable lot ledger)
        # stays untargeted and is refused below.
        try:
            probe = await asyncio.to_thread(
                list_live_deployment_open_position_lots,
                str(deployment.id),
                signal.symbol,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Open-lot ledger read failed while self-targeting an "
                "untargeted exit on a hedging book; the exit stays "
                "untargeted and is refused below",
                extra={
                    "data": {
                        "deployment_id": str(deployment.id),
                        "symbol": signal.symbol,
                        "error": str(exc),
                    }
                },
            )
            probe = None
        if probe is not None and len(probe) == 1:
            candidate = str(probe[0].get("signal_id") or "").strip()
            if candidate:
                target_signal_id = candidate
                lots = probe
    if target_signal_id:
        if lots is None:
            lots = await asyncio.to_thread(
                list_live_deployment_open_position_lots,
                str(deployment.id),
                signal.symbol,
            )
        lot = next(
            (
                row
                for row in lots
                if str(row.get("signal_id") or "") == target_signal_id
            ),
            None,
        )
        if lot is None:
            raise NothingToExitError(
                f"Exit signal for {signal.symbol} ignored: its target entry "
                f"{target_signal_id} has no open residual - the lot is already "
                "closed.",
                broker_qty=0.0,
            )
        # (#601) ``float(True)`` is ``1.0`` — a boolean lot qty must refuse like
        # any other unreadable ledger quantity, not become a 1.0 position.
        lot_qty_raw = lot.get("qty")
        if is_bool_value(lot_qty_raw):
            raise ValueError(
                f"Exit signal for {signal.symbol}: target entry "
                f"{target_signal_id} has a boolean qty {lot_qty_raw!r}; "
                "refusing to size the close on it."
            )
        lot_qty = float(lot_qty_raw or 0.0)
        lot_action = str(lot.get("action") or "").strip().lower()
        if lot_action == "buy":
            ledger_qty = lot_qty
        elif lot_action == "sell":
            ledger_qty = -lot_qty
        else:
            raise ValueError(
                f"Exit signal for {signal.symbol}: target entry "
                f"{target_signal_id} has unreadable side {lot_action!r}; "
                "refusing to guess the close direction."
            )
        # On a hedging broker each lot is its own position: resolve which one
        # this entry opened so the close cannot take a sibling's quantity.
        # Netting adapters return None and the single broker row sizes it.
        resolved = await adapter.resolve_exit_position_target(
            signal.symbol, target_signal_id
        )
        if resolved is not None:
            exit_position_id = int(resolved)
        if exit_position_id is not None:
            sizing_positions = [
                position
                for position in positions
                if _position_row_id(position) == exit_position_id
            ]
            if len(sizing_positions) != 1:
                raise ValueError(
                    f"Refusing exit for {signal.symbol}: the position "
                    f"{exit_position_id} resolved for entry {target_signal_id} "
                    "is not an open broker position; the close would be "
                    "ambiguous."
                )
        # The ledger-match check still compares every deployment's ledger
        # against the symbol's whole broker exposure, so on a hedging book it
        # sums all of the symbol's position rows rather than the one target.
        ledger_match_qty = _broker_symbol_qty_total(positions, signal.symbol)
    if hedged_book and exit_position_id is None:
        # #422 (NEW-1): on a proven-hedging book every position is its own
        # row, so an exit that cannot name the position its entry opened -
        # targeted but unresolved, or untargeted altogether - must never
        # size off "whatever row the symbol has": that row can be a sibling
        # deployment's and the close would take it. While the ledger still
        # claims something to close (a targeted lot, or a non-zero own
        # quantity) the refusal is an operator-visible ERROR alert; a
        # genuinely flat deployment's stray exit signal is the ordinary
        # nothing-to-close ignore.
        # An unreadable (NaN) ledger quantity is not "flat": fail closed the
        # same way a claimed lot does rather than ignore a maybe-open exit.
        claims_lot = (
            bool(target_signal_id)
            or not math.isfinite(ledger_qty)
            or abs(ledger_qty) > 1e-9
        )
        if claims_lot:
            logger.error(
                "ALERT: exit on a hedging account could not be pinned to the "
                "deployment's own broker position; the exit is refused and "
                "the position stays open. Reconcile the lot/position mapping "
                "before the exposure grows",
                extra={
                    "data": {
                        "alert": "lot_position_unresolved",
                        "account_id": str(deployment.account_id),
                        "deployment_id": str(deployment.id),
                        "symbol": signal.symbol,
                        "target_signal_id": target_signal_id or None,
                        "ledger_qty": float(ledger_qty),
                        "broker_qty": _broker_symbol_qty_total(
                            positions, signal.symbol
                        ),
                        "broker_positions": [
                            position
                            for position in positions
                            if str(position.get("symbol") or "").strip().upper()
                            == signal.symbol.strip().upper()
                        ],
                    }
                },
            )
            if target_signal_id:
                # The durable flag is written only for the targeted case -
                # an untargeted refusal is "unproven", not "proven
                # mismatched" - and only after the lot has stayed unresolved
                # through UnresolvedFlagGrace's passes-and-seconds window,
                # so a broker close still in flight to the ledger cannot
                # halt the account's entries on a race-window blip (#422).
                if ensure_runtime().unresolved_flag_grace.observe(
                    _lot_unresolved_grace_key(
                        deployment, signal.symbol, target_signal_id
                    ),
                    max_gap_seconds=_lot_unresolved_gap_bound_seconds(
                        deployment
                    ),
                ):
                    await asyncio.to_thread(
                        flag_reconciliation,
                        account_id=str(deployment.account_id),
                        symbol=signal.symbol,
                        cause=LedgerReconciliationCause.LOT_POSITION_UNRESOLVED,
                        detail={
                            "deployment_id": str(deployment.id),
                            "target_signal_id": target_signal_id,
                            "ledger_qty": float(ledger_qty),
                        },
                        flag_live_ledger_reconciliation=flag_live_ledger_reconciliation,
                    )
        if claims_lot:
            raise LotPositionUnresolvedError(
                f"Exit signal for {signal.symbol} refused: on a hedging "
                "account the exit's own broker position could not be "
                "resolved"
                + (f" for entry {target_signal_id}" if target_signal_id else "")
                + "; refusing to close a position that may belong to "
                "another deployment.",
                broker_qty=_broker_symbol_qty_total(positions, signal.symbol),
            )
        raise NothingToExitError(
            f"Exit signal for {signal.symbol} ignored: on a hedging account "
            "the exit's own broker position could not be resolved"
            + (f" for entry {target_signal_id}" if target_signal_id else "")
            + "; refusing to close a position that may belong to another "
            "deployment.",
            broker_qty=_broker_symbol_qty_total(positions, signal.symbol),
        )
    if target_signal_id:
        # The lot resolved (or the book is not hedging): whatever unresolved
        # episode the grace tracked for this target is over.
        ensure_runtime().unresolved_flag_grace.discard(
            _lot_unresolved_grace_key(deployment, signal.symbol, target_signal_id)
        )
    broker_qty = broker_position_qty(sizing_positions, signal.symbol)
    if ledger_match_qty is None:
        ledger_match_qty = broker_qty
    # On a hedging book a resolved per-lot position IS the lot: for a full
    # exit the broker's own quantity is the truth to size against, with the
    # ledger residual kept only as the sanity check alerted on below. A
    # residual that disagrees with the position means a close the ledger
    # attributed wrongly (or missed) - sizing off it would leave real
    # exposure open or refuse a close the broker can prove.
    sizing_ledger_qty = ledger_qty
    broker_sized_full_exit = (
        exit_position_id is not None and instruction.fraction >= 1.0
    )
    if broker_sized_full_exit:
        sizing_ledger_qty = broker_qty
    # Other deployments' exits still working at the broker are not in the broker
    # position yet but will leave it: their unfilled quantity is spoken for and
    # this exit may only close what remains (floored at 0).
    reserved = 0.0
    sized_positions = sizing_positions
    effective_cap = abs(broker_qty)
    # On a proven-hedging book a resolved pin means this exit touches exactly
    # one position: only working exits pinned to that SAME position id can
    # already have its quantity spoken for. A sibling's working exit on its
    # own position is irrelevant to this close (#422).
    reservation_rows = other_working
    if hedged_book and exit_position_id is not None:
        reservation_rows = [
            row
            for row in other_working
            if _pending_exit_position_id(row) == exit_position_id
        ]
    if reservation_rows and broker_qty:
        reserved = _reserved_by_other_exits(
            reservation_rows,
            close_action="sell" if broker_qty > 0 else "buy",
            symbol=signal.symbol,
            deployment_id=str(deployment.id),
        )
        effective_cap = max(abs(broker_qty) - reserved, 0.0)
        if reserved > 0.0 and effective_cap > 0.0:
            sized_positions = [
                {**position, "qty": math.copysign(effective_cap, broker_qty)}
                if str(position.get("symbol") or "").strip().upper() == signal.symbol.upper()
                and float(position.get("qty") or 0.0) != 0.0
                else position
                for position in sizing_positions
            ]
    # Resolved against the real position first, so "nothing of this deployment's
    # to close" and ambiguous closes are reported as such.
    close_action, target_qty = resolve_exit_order(
        symbol=signal.symbol,
        ledger_qty=sizing_ledger_qty,
        broker_positions=sizing_positions,
        instruction=instruction,
    )
    if reserved > 0.0 and effective_cap <= 0.0:
        raise ExitInFlightError(
            f"Refusing exit for {signal.symbol}: the whole broker position "
            f"({broker_qty:g}) is already spoken for by exits of other deployments "
            f"on account {deployment.account_id} that are still working "
            f"({_describe_exit_rows(reservation_rows, deployment)}); nothing is left "
            "for this deployment to close, so its position stays open."
        )
    if sized_positions is not sizing_positions:
        close_action, target_qty = resolve_exit_order(
            symbol=signal.symbol,
            ledger_qty=sizing_ledger_qty,
            broker_positions=sized_positions,
            instruction=instruction,
        )
    # An exit closes only the own ledger quantity, capped at the broker position
    # (#121 decision 2), here reduced by what other working exits will take.
    # When the ledgers do not explain the broker position, or the own quantity
    # exceeds the cap, the capped exit is still submitted, but an operator must
    # hear about it: a close the ledgers never saw (a stop or target leg, a
    # flatten, a manual close) happened.
    tolerance = _position_qty_tolerance(adapter, signal.symbol)
    if broker_sized_full_exit and abs(sizing_ledger_qty) > 0.0:
        # The broker-sized full exit above traded the lot residual for the
        # resolved position's own quantity; the residual stays the sanity
        # check. A disagreement means the ledger attributed a close to the
        # wrong lot (or missed one): the exit still closes the whole proven
        # position, but an operator must reconcile the lots.
        lot_residual = abs(ledger_qty)
        position_qty = abs(sizing_ledger_qty)
        if abs(lot_residual - position_qty) > tolerance:
            await _alert_ledger_mismatch(
                deployment,
                signal.symbol,
                LedgerMismatchError(
                    "targeted lot residual does not match the resolved "
                    "broker position; the full exit is sized at the broker "
                    "position and the lots need reconciling",
                    ledgers=ledgers,
                    broker_qty=ledger_match_qty,
                    tolerance=tolerance,
                ),
                own_qty=ledger_qty,
                exit_qty=target_qty,
            )
    try:
        ensure_ledgers_match_broker(
            symbol=signal.symbol,
            ledgers=ledgers,
            broker_qty=ledger_match_qty,
            tolerance=tolerance,
        )
    except LedgerMismatchError as exc:
        await _alert_ledger_mismatch(
            deployment, signal.symbol, exc, own_qty=ledger_qty, exit_qty=target_qty
        )
    else:
        if abs(ledger_qty) > effective_cap + tolerance:
            # Offsetting ledgers of other deployments hide the overhang from
            # the total, or other working exits leave less than this
            # deployment's share; either way the own quantity exceeds the cap.
            await _alert_ledger_mismatch(
                deployment,
                signal.symbol,
                LedgerMismatchError(
                    "own ledger quantity exceeds the broker position"
                    + (
                        f" less {reserved:g} reserved by other deployments' working exits"
                        if reserved
                        else ""
                    ),
                    ledgers=ledgers,
                    broker_qty=ledger_match_qty,
                    tolerance=tolerance,
                ),
                own_qty=ledger_qty,
                exit_qty=target_qty,
            )
    # Never round an exit up: a partial closes at most its fraction, a full exit
    # at most the own quantity (#121 review). Done here, before persistence, so
    # the stored qty is the one sent.
    target_qty = _round_exit_qty_to_adapter_step(adapter, signal.symbol, target_qty)
    matching_positions = [
        position
        for position in sizing_positions
        if str(position.get("symbol") or "").strip().upper() == signal.symbol.upper()
    ]
    for key in (
        "qty",
        "explicit_qty",
        "ctrader_volume",
        "volume",
        "position_id",
        "position_ids",
        "position_count",
        # An exit closes; it never carries the entry bracket.
        "stop_loss",
        "take_profit",
        "sl_price",
        "tp_price",
        "stop_price",
        "resolved_stop_loss",
        # Adapter-owned crash-recovery state (#145): only the adapter may
        # stamp it, after it has released the broker-side protection itself.
        EXIT_REPROTECTION_METADATA_KEY,
    ):
        metadata.pop(key, None)
    # Stamp the instruction actually executed, so the persisted signal records
    # every exit the same way whichever producer it came from. A side the
    # executed instruction does not name must not survive from the payload.
    metadata.pop(EXIT_POSITION_SIDE_KEY, None)
    # A close is sized from the broker book, so neither the entry gate's nor
    # the pip value's record can describe it. Both are dropped here for the
    # same reason the entry path drops them: a payload value under one of these
    # names may never survive to persistence or reach the adapter. Leaving them
    # would let an untrusted payload wedge the close - cTrader's submit-time
    # scale guard reads pip_value_units_per_qty and refuses the order when it
    # does not match the symbol's current scale (#146, #125).
    for key in (*_ENTRY_QUOTE_METADATA_KEYS, *_PIP_VALUE_METADATA_KEYS):
        metadata.pop(key, None)
    metadata.update(exit_intent_metadata(instruction))
    metadata["qty"] = float(target_qty)
    metadata["explicit_qty"] = float(target_qty)
    metadata["exit_only"] = True
    metadata["risk_sizing_mode"] = EXIT_ONLY_RISK_SIZING_MODE
    metadata["exit_ledger_qty"] = float(ledger_qty)
    if target_signal_id:
        # #422: the lot this close targets - for a runner-emitted targeted
        # exit it restates the payload; for a self-targeted lone lot it is
        # the only place later exits can see the pin.
        metadata["exit_target_signal_id"] = target_signal_id
    metadata["position_count"] = len(matching_positions)
    position_ids: list[int] = []
    for position in matching_positions:
        raw_position_id = position.get("position_id", position.get("positionId"))
        if raw_position_id is None:
            continue
        try:
            position_id = int(raw_position_id)
        except (TypeError, ValueError):
            continue
        if position_id > 0:
            position_ids.append(position_id)
    if (
        not hedged_book
        and len(matching_positions) == 1
        and len(position_ids) == 1
    ):
        metadata["position_id"] = position_ids[0]
    if exit_position_id is not None:
        # #382: the per-lot exit is pinned to the position its entry opened;
        # this survives the untrusted-metadata scrub above because it was
        # resolved here from broker state, not taken from the payload.
        metadata["position_id"] = exit_position_id
    metadata["action"] = close_action
    metadata["signal_action"] = signal.action
    prepared = signal.model_copy(update={"metadata": metadata, "action": close_action})
    return prepared, float(target_qty)


def _position_row_id(position: Mapping[str, object]) -> int | None:
    """The broker position id a position row states, or ``None``."""
    raw = position.get("position_id", position.get("positionId"))
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _broker_symbol_qty_total(
    positions: Iterable[Mapping[str, object]], symbol: str
) -> float:
    """Signed total of every broker position row for ``symbol`` (#382).

    A hedging book holds several rows per symbol; the ledger-match check
    compares ledgers against the symbol's whole exposure, so it sums the rows
    instead of reading one. Every row goes through the same readable-quantity
    gate as the entry count: an unreadable row raises rather than counting as
    flat.
    """
    wanted = symbol.strip().upper()
    total = 0.0
    for index, position in enumerate(positions):
        if str(position.get("symbol") or "").strip().upper() != wanted:
            continue
        total += _broker_position_qty(position, index)
    return total


class UnreadableBrokerPositionQtyError(ValueError):
    """A broker position row whose quantity cannot be read (#263).

    The open-position count gates entries: it drives ``max_positions`` and the
    risk-at-stake exposure estimate. A row that does not state a finite
    quantity says nothing about whether the account is flat, so the count has to
    refuse instead of defaulting it to zero - reading it as "no position"
    would open a new one on top of a cap that may already be full.
    """

    def __init__(
        self,
        message: str,
        *,
        symbol: str = "",
        qty: object = None,
        row_index: int = -1,
    ) -> None:
        super().__init__(message)
        self.symbol = symbol
        self.qty = qty
        self.row_index = row_index

    def log_data(self) -> dict[str, object]:
        """Structured fields for the operator alert (the raw value stringified)."""
        return {
            "position_symbol": self.symbol,
            "position_qty_raw": str(self.qty),
            "position_row_index": self.row_index,
        }


class DeploymentAttributionError(RuntimeError):
    """The per-deployment open-position count could not be read (#422).

    Raised when a proven-hedged account shared by several deployments needs
    position attribution for ``max_deployment_positions`` and the adapter
    cannot provide it: no ``resolve_owned_positions`` capability, or the
    read itself failed. The entry is refused rather than sized on a guess -
    the same fail-closed rule as :class:`UnreadableBrokerPositionQtyError`.
    """


def _broker_position_qty(position: Mapping[str, object], row_index: int) -> float:
    """The quantity one broker position row states; a bad value raises (#263).

    ``0.0``/``"0"`` is a *readable* flat row and is fine. Anything else that is
    not a finite number - a value that cannot be parsed at all, ``nan``/``inf``,
    a boolean, or a missing/``None`` quantity - raises
    :class:`UnreadableBrokerPositionQtyError`: the row does not say what it is
    worth, and "no position" is a guess this path may not make. The exit path
    already reads a broker quantity the same way
    (:func:`live_runner.exit_signals.broker_position_qty`).

    Alpaca's adapter marks a row whose REST quantity string it could not parse
    with ``qty_unparseable`` (its displayed ``qty`` stays the coerced ``0.0``),
    which is the only thing that tells an unreadable row from a flat one -
    ``live_runner.trailing_stops`` and the adapter's own flatten path already
    read that marker, and so does this one.
    """
    symbol = str(position.get("symbol") or "").strip().upper()

    def _unreadable(detail: str, raw: object) -> UnreadableBrokerPositionQtyError:
        return UnreadableBrokerPositionQtyError(
            f"Broker position for {symbol!r} {detail}; refusing to read the account "
            "as flat",
            symbol=symbol,
            qty=raw,
            row_index=row_index,
        )

    if position.get("qty_unparseable"):
        raw = position.get("qty_raw")
        raise _unreadable(f"has an unparseable qty ({raw!r})", raw)
    raw = position.get("qty")
    if raw is None:
        raise _unreadable("states no qty", raw)
    if is_bool_value(raw):
        raise _unreadable(f"has a boolean qty ({raw!r})", raw)
    try:
        # `raw` is broker JSON of unknown type: a TypeError/ValueError here is the
        # "unreadable" signal handled below, not a typing bug.
        qty = float(raw)  # type: ignore[arg-type]
    # ArithmeticError covers OverflowError and the decimal library's
    # DecimalException: `float()` raises those rather than a TypeError or
    # ValueError for an int too large for a float and a Decimal it cannot parse.
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise _unreadable(f"has an unparseable qty ({raw!r})", raw) from exc
    if not math.isfinite(qty):
        raise _unreadable(f"has a non-finite qty ({raw!r})", raw)
    return qty


def _count_open_broker_positions(positions: Iterable[Mapping[str, object]]) -> int:
    """Count the broker positions that carry an open quantity (#263).

    The count feeds the entry gates, so a row this cannot read must stop the
    count rather than drop out of it: :class:`UnreadableBrokerPositionQtyError`
    propagates and the caller refuses the entry (see
    :func:`prepare_order_with_risk`).
    """
    open_positions_count = 0
    for row_index, position in enumerate(positions):
        if abs(_broker_position_qty(position, row_index)) > 0:
            open_positions_count += 1
    return open_positions_count


class UnreadableWorkingOrdersError(RuntimeError):
    """The working pending-entry count could not be proven (#562).

    A resting pending entry is committed exposure no broker position row
    shows, so the entry caps count the account's unfilled entry orders that
    the broker still works. When the ledger or the broker's working-order
    read fails, a persisted unfilled entry cannot be told from a dead one -
    the entry is refused rather than sized on a guess, the same fail-closed
    rule as :class:`UnreadableBrokerPositionQtyError`.
    """


async def _ledger_unfilled_entry_orders(
    deployment_ids: Iterable[str],
) -> dict[str, list[LiveUnfilledEntryOrder]]:
    """The ledger's unfilled entry candidates, grouped by deployment id.

    Read-only half of :func:`_working_unfilled_entry_orders`: one
    ``list_live_deployment_unfilled_entry_orders`` call per deployment id.
    A failed read raises :class:`UnreadableWorkingOrdersError` - the count
    cannot be proven, so the caller refuses the entry.
    """
    orders_by_deployment: dict[str, list[LiveUnfilledEntryOrder]] = {}
    for deployment_id in deployment_ids:
        normalized_id = str(deployment_id)
        try:
            orders_by_deployment[normalized_id] = list(
                await asyncio.to_thread(
                    list_live_deployment_unfilled_entry_orders, normalized_id
                )
            )
        except Exception as exc:  # except-kind: money-decision
            raise UnreadableWorkingOrdersError(
                f"Unfilled entry orders for deployment '{normalized_id}' "
                f"could not be read from the ledger ({exc!r}); resting "
                "pending entries cannot be told from dead ones."
            ) from exc
    return orders_by_deployment


async def _keep_working_orders(
    adapter: BaseLiveAdapter,
    orders_by_deployment: Mapping[str, list[LiveUnfilledEntryOrder]],
) -> dict[str, list[LiveUnfilledEntryOrder]]:
    """The subset of ledger candidates the broker still works, per deployment.

    ``adapter.working_order_ids()`` is what proves an unfilled entry is still
    live at the broker rather than dead; it is read ONCE for every
    deployment's candidates. A failed read raises
    :class:`UnreadableWorkingOrdersError`. When no deployment has candidates
    the broker read is skipped entirely, exactly like before.
    """
    if not any(orders_by_deployment.values()):
        return {deployment_id: [] for deployment_id in orders_by_deployment}
    try:
        working = {
            str(order_id) for order_id in await adapter.working_order_ids()
        }
    except Exception as exc:  # except-kind: money-decision
        raise UnreadableWorkingOrdersError(
            f"The broker's working orders could not be read ({exc!r}); "
            "resting pending entries cannot be told from dead ones."
        ) from exc
    return {
        deployment_id: [
            order for order in orders if working.intersection(order.refs)
        ]
        for deployment_id, orders in orders_by_deployment.items()
    }


async def _working_unfilled_entry_orders(
    adapter: BaseLiveAdapter,
    deployment_ids: Iterable[str],
) -> list[LiveUnfilledEntryOrder]:
    """Unfilled entry orders the ledger shows AND the broker still works (#562).

    ``list_live_deployment_unfilled_entry_orders`` is the candidate set per
    deployment (entry signals whose persisted fills leave quantity
    outstanding - a pending LIMIT's unfilled remainder still rests);
    ``adapter.working_order_ids()`` is what proves such an order is still
    live at the broker rather than dead. Either read failing raises
    :class:`UnreadableWorkingOrdersError`: the count cannot be proven, so the
    caller refuses the entry.

    Grouped per ORDER, not per ref: the ledger names one entry twice - its
    signal id (the broker's canonical client order id) and the broker order
    id persisted at placement - and both adapters list a working order under
    both, so a flat ref intersection would charge two cap slots and two
    risks to a single resting entry.
    """
    by_deployment = await _ledger_unfilled_entry_orders(deployment_ids)
    working = await _keep_working_orders(adapter, by_deployment)
    return [order for orders in working.values() for order in orders]


async def _account_working_pending_entries(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
) -> dict[str, list[LiveUnfilledEntryOrder]]:
    """Working unfilled entry orders per deployment on this account (#562).

    #562: a resting pending entry is committed-but-unfilled exposure no
    position row shows, so ``max_positions`` and ``max_total_exposure`` count
    it exactly like an open position - per deployment the runner's own caps
    cannot see a sibling's pendings, which is how every deployment on a
    shared account could stack past both caps. Deployments come from the
    ledger (``list_live_deployments_for_account``, deliberately unfiltered
    by status: a STOPPED deployment's uncancelled pending can still fill);
    the current deployment is unioned in so a row the listing somehow
    misses is still counted. The result is grouped by deployment id so the
    account count and this deployment's own share come from ONE ledger +
    working-order read - and, critically, that read runs BEFORE any
    position read (see :func:`_broker_exposure_estimate`): a broker-side
    fill landing between the reads then counts once as a pending or once
    as a position, never zero.
    """
    try:
        siblings = await asyncio.to_thread(
            list_live_deployments_for_account, deployment.account_id
        )
    except Exception as exc:  # except-kind: money-decision
        raise UnreadableWorkingOrdersError(
            f"The deployments sharing account '{deployment.account_id}' "
            f"could not be listed ({exc!r}); resting pending entries cannot "
            "be counted against the account caps."
        ) from exc
    deployment_ids = {str(row.id) for row in siblings}
    deployment_ids.add(str(deployment.id))
    by_deployment = await _ledger_unfilled_entry_orders(deployment_ids)
    return await _keep_working_orders(adapter, by_deployment)


async def _broker_exposure_estimate(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    *,
    pending_entries: Mapping[str, Sequence[LiveUnfilledEntryOrder]] | None = None,
) -> tuple[int | None, float]:
    """Estimate the open risk already at stake on the broker.

    Unit contract: the estimate is a fraction of account balance (risk-at-stake),
    the same unit as ``RiskConfig.max_total_exposure`` — NOT a quantity or a
    notional. Each open position was sized at most ``max_risk_per_trade`` of
    balance (enforced by ``submit_order_with_risk`` -> risk engine), so the
    worst-case open risk is ``count * max_risk_per_trade``. The estimate is
    clamped to ``max_total_exposure``: position rows fetched between snapshots
    must not fabricate budget overflow beyond the configured cap.

    Raises :class:`UnreadableBrokerPositionQtyError` when a position row
    states no readable quantity (#263): an unknown row must not be read as
    flat, so the caller cannot size an entry against it.

    #562: the count also includes the account's WORKING unfilled entry
    orders - resting pending entries are committed exposure no position row
    shows, so they occupy a ``max_positions`` slot and are charged
    ``max_risk_per_trade`` each in the exposure estimate, exactly like an
    open position. Counted per ORDER (see
    :func:`_working_unfilled_entry_orders`): one resting entry is one slot,
    though the ledger names it under two refs. An unprovable count raises
    :class:`UnreadableWorkingOrdersError` and the entry is refused.

    Read order matters: the pending-entry read runs BEFORE
    ``get_positions``. A broker-side fill landing between the two reads
    must count once, never zero - the unsafe direction for the caps. Read
    pending-first, a fill before the working-order read still shows the
    order as working (counted as a pending), and a fill after it shows in
    the position snapshot (counted as a position); the only double-count is
    a fill landing between the working read and the position read, which
    over-counts - fail closed. ``pending_entries`` lets the caller pass the
    result of :func:`_account_working_pending_entries` it already read for
    the deployment count, so the attributed path pays one
    ``working_order_ids()`` round-trip, not two.
    """
    if not adapter_implements(adapter, BaseLiveAdapter.get_positions):
        return None, 0.0
    if pending_entries is None:
        pending_entries = await _account_working_pending_entries(
            adapter, deployment
        )
    positions = await adapter.get_positions()
    open_positions_count = _count_open_broker_positions(positions)
    open_positions_count += sum(
        len(orders) for orders in pending_entries.values()
    )
    # Conservative estimate: each open position was sized at max_risk_per_trade.
    risk_config = _risk_config_for_deployment(deployment)
    broker_exposure = min(
        open_positions_count * risk_config.max_risk_per_trade,
        risk_config.max_total_exposure,
    )
    return open_positions_count, broker_exposure


async def _deployment_open_positions_count(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    *,
    account_positions_count: int | None,
    own_pending_entries: Sequence[LiveUnfilledEntryOrder] | None = None,
) -> tuple[int | None, str]:
    """This deployment's open-position count and how it was measured (#422).

    The count is ``None`` when the account count itself is unknown (the adapter
    cannot report positions). The entry gate has then already refused the entry
    if a position cap is configured (#610). The basis is
    :data:`ACCOUNT_COUNT_BASIS` whenever the account count stood in for this
    deployment's, and :data:`ATTRIBUTED_BASIS` once
    ``resolve_owned_positions`` ran. Otherwise:

    * ``max_deployment_positions`` unset or >= ``max_positions``: the
      deployment cap resolves to the account cap, so it can never bind before
      it and the account count is a safe answer - no attribution machinery
      runs, which is the old behaviour bit-for-bit for every deployment that
      never sets the new key.
    * Netted or unproven account type: positions cannot be split per
      deployment, so the account count IS the deployment's count.
    * Proven-hedged account with a single deployment: same - the account
      count is the deployment count, no attribution call is made.
    * Proven-hedged account shared by several deployments: only positions
      whose opening orders resolve exclusively to this deployment's entry
      signals count (``resolve_owned_positions``, the same exclusive-opener
      rule the scoped STOPPED sweep uses), and so does every position the
      resolution leaves ``unresolved``: one that cannot be proven foreign may
      be this deployment's own, so charging it to the account cap only would
      let a configured cap be exceeded on a degraded broker read. Only
      positions provably foreign count against the account cap alone.
      Attribution that cannot be read - no capability or a failed read -
      raises :class:`DeploymentAttributionError`: the entry is refused rather
      than sized on a guess.

    ``resolve_owned_positions`` reads and rewrites the adapter's position maps,
    so the adapter contract requires the caller to hold the account's
    order-placement lock for the whole call - exactly like the scoped STOPPED
    sweep, which takes the lock around its resolve+close. This function
    deliberately does NOT take it: ``account_order_lock`` is a plain
    non-reentrant ``asyncio.Lock`` per account, and both production callers
    (``_prepare_claim_and_submit_signal_locked`` and ``submit_order_with_risk``,
    via ``prepare_order_with_risk``) already hold it, so acquiring here would
    deadlock until the bounded wait expires. A new call site must hold the
    lock instead.

    Both counts are read inside that one account section, like the account
    count beside them: the post-claim last-moment re-check re-reads the quote,
    pip value and equity but not the book, so a broker-side fill inside the
    section can still move either count before the order goes out. That
    residual race is the same one the account cap has always carried, and
    reconciliation is its backstop.
    """
    limits = deployment_position_limits(deployment.settings)
    if account_positions_count is None:
        if limits.deployment < limits.account:
            # The account count is unknown and the deployment cap is configured
            # to bind, so the cap that matters most here is the one that cannot
            # be measured. Name it: a configured risk limit that silently has
            # nothing to check is exactly the shape every other unreadable
            # broker state on this path refuses for.
            logger.warning(
                "The account's open-position count is unreadable, so neither "
                "position cap can be measured and both are skipped for this "
                "entry (deployment %s, account %s); a deployment whose adapter "
                "cannot report positions has no position caps at all",
                str(deployment.id),
                deployment.account_id,
                extra={
                    "data": {
                        "deployment_id": str(deployment.id),
                        "account_id": deployment.account_id,
                        "account_cap": limits.account,
                        "deployment_cap": limits.deployment,
                    }
                },
            )
        return None, UNKNOWN_BASIS
    if limits.deployment >= limits.account:
        return account_positions_count, ACCOUNT_COUNT_BASIS
    if not await _adapter_proven_hedged(adapter):
        return account_positions_count, ACCOUNT_COUNT_BASIS
    try:
        siblings = await asyncio.to_thread(
            list_live_deployments_for_account, deployment.account_id
        )
    except Exception as exc:  # except-kind: money-decision
        raise DeploymentAttributionError(
            f"Could not list the deployments sharing account "
            f"'{deployment.account_id}'; the per-deployment position cap "
            "cannot be measured."
        ) from exc
    others = [
        row for row in siblings if str(row.id) != str(deployment.id)
    ]
    if not others:
        return account_positions_count, ACCOUNT_COUNT_BASIS
    if not adapter_implements(adapter, BaseLiveAdapter.resolve_owned_positions):
        # The sibling rows are named: "the book is shared" is only actionable if
        # an operator can see which row makes it shared, and a retired or
        # quarantined row is exactly the one nobody thinks to look at.
        sibling_ids = ", ".join(
            f"{row.strategy_name or row.id} ({row.id}, {row.status})"
            for row in others
        )
        raise DeploymentAttributionError(
            f"Account '{deployment.account_id}' is a proven hedging book shared "
            f"by {len(others) + 1} deployments ({sibling_ids}) and adapter "
            f"'{type(adapter).__name__}' cannot attribute positions to entry "
            "signals; the per-deployment position cap cannot be measured."
        )
    # The precondition the prose above states, made executable: this call rewrites
    # the adapter's position maps, so it belongs inside the account's
    # order-placement section. It cannot take the lock itself (both production
    # callers already hold it, and the lock is non-reentrant), so it checks owner
    # identity - not merely ``asyncio.Lock.locked()``, which a sibling's section
    # satisfies - and an unlocked caller is refused loudly here instead of
    # silently racing that sibling's exit resolver against a half-rewritten map.
    if not account_lock_held_by_current_task(deployment.account_id):
        raise DeploymentAttributionError(
            f"Position attribution for deployment '{deployment.id}' on account "
            f"'{deployment.account_id}' ran without the account "
            "order-placement lock held; refusing rather than reading and "
            "rewriting the adapter's position maps outside the serialized "
            "section."
        )
    # #562 x #588: this deployment's own WORKING unfilled entry orders are
    # committed exposure the position attribution cannot see - a resting
    # pending entry is not a position yet. They are attributable exactly via
    # the ledger (this deployment's own unfilled entry orders filtered to the
    # broker's working orders) and are charged to the deployment cap the
    # same fail-closed way ``unresolved`` positions are: an unprovable read
    # raises :class:`UnreadableWorkingOrdersError` and refuses the entry.
    # The read runs BEFORE ``resolve_owned_positions`` reads the position
    # book - the same fill-between-reads rule as ``_broker_exposure_estimate``:
    # a fill landing between the two reads counts once (still a working
    # order) or twice (pending AND position), never zero. The gate passes
    # the account-wide read's own-deployment slice down so the entry pays
    # one ``working_order_ids()`` round-trip, not two; ``None`` means "not
    # provided" and reads it here, still ahead of the position read.
    if own_pending_entries is None:
        own_pending_entries = await _working_unfilled_entry_orders(
            adapter, [str(deployment.id)]
        )
    try:
        owned_signal_ids = await asyncio.to_thread(
            list_live_deployment_entry_signal_ids, str(deployment.id)
        )
        resolution = await adapter.resolve_owned_positions(owned_signal_ids)
    except Exception as exc:  # except-kind: money-decision
        raise DeploymentAttributionError(
            f"Position attribution failed for deployment "
            f"'{deployment.id}' on hedged account '{deployment.account_id}': "
            f"{exc!r}; the per-deployment position cap cannot be measured."
        ) from exc
    # ``resolve_owned_positions`` classifies every OPEN row while the account
    # count skips a row that states no usable quantity, so the attributed
    # count can come out higher - and a broker fill landing between the two
    # reads can do the same. The deployment side deliberately does NOT clamp
    # to the account count: an over-count only ever over-refuses, which is the
    # fail-closed direction, while clamping could let a fill that landed
    # between the reads slip an entry past a configured cap.
    owned_count = len(resolution.owned_position_ids)
    # Fail closed: ``unresolved`` is not "provably manual". It also collects
    # per-position broker read failures, openers outside the order window and
    # openers this deployment shares with anything else - any of which may be
    # this deployment's own position. Charging it to the account cap only
    # would let a configured ``max_deployment_positions`` be exceeded on a
    # degraded broker read, so it counts against the deployment cap too. The
    # cost is spurious refusals while a genuinely manual position sits on a
    # shared hedged book - the safe direction, and named by the WARNING
    # below. Only ``foreign_position_ids`` - positions whose openers ALL
    # resolve outside this deployment's entry signals - stay out of the
    # deployment count.
    deployment_count = (
        owned_count + len(resolution.unresolved) + len(own_pending_entries)
    )
    if owned_count > account_positions_count:
        # Say so, so the cap is never measured on a number no single read
        # supports without anyone knowing.
        logger.warning(
            "Per-deployment position attribution reports more owned positions "
            "than the account count: %d attributed against %d open "
            "(deployment %s, account %s); the deployment count is NOT clamped "
            "and may over-count, which only over-refuses",
            owned_count,
            account_positions_count,
            str(deployment.id),
            deployment.account_id,
            extra={
                "data": {
                    "deployment_id": str(deployment.id),
                    "account_id": deployment.account_id,
                    "attributed_positions": owned_count,
                    "account_positions": account_positions_count,
                }
            },
        )
    # The split is logged whenever attribution actually runs and escalated to
    # WARNING when any position could not be classified: on this path the
    # split IS the cap's measurement basis, and an operator who configured
    # ``max_deployment_positions`` has to be able to see it without raising
    # the log level.
    attribution_log = (
        logger.warning
        if resolution.unresolved or limits.deployment < limits.account
        else logger.info
    )
    attribution_log(
        "Per-deployment position attribution for deployment %s: %d owned, "
        "%d unresolved, %d foreign, %d working pending entries, %d charged "
        "to this deployment, against the account cap %d and this "
        "deployment's cap %d",
        str(deployment.id),
        owned_count,
        len(resolution.unresolved),
        len(resolution.foreign_position_ids),
        len(own_pending_entries),
        deployment_count,
        limits.account,
        limits.deployment,
        extra={
            "data": {
                "deployment_id": str(deployment.id),
                "account_id": deployment.account_id,
                "owned_positions": owned_count,
                "unresolved_positions": len(resolution.unresolved),
                "foreign_positions": len(resolution.foreign_position_ids),
                "working_pending_entries": len(own_pending_entries),
                "deployment_positions": deployment_count,
                "account_positions": account_positions_count,
                "account_cap": limits.account,
                "deployment_cap": limits.deployment,
            }
        },
    )
    return deployment_count, ATTRIBUTED_BASIS


async def _resolve_account_balance(
    adapter: BaseLiveAdapter,
    account_balance: float | None,
) -> float:
    # (#601) broker equity is sizing input — ``float(True)`` used to become a
    # $1 balance and ``nan``/``inf`` used to reach the engine unvalidated on
    # the override path (which returned the raw value untouched).
    if account_balance is None:
        _, equity = await adapter.get_balance()
        return coerce_setting_float(
            equity, field_name="account_balance", minimum=0.0
        )
    return coerce_setting_float(
        account_balance, field_name="account_balance", minimum=0.0
    )


#: Metadata keys an ENTRY order must never carry to the adapter: the raw
#: broker-unit overrides (the risk-sized ``qty`` is binding, #79) and the
#: exit-only markers (payload-controlled, and the adapters key on them to
#: build a reduce-only order without SL/TP legs).
_ENTRY_STRIPPED_METADATA_KEYS = frozenset(
    {"volume", "ctrader_volume", "exit_only", "risk_sizing_mode"}
)


async def prepare_order_with_risk(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    *,
    current_exposure: float = 0.0,
    account_balance: float | None = None,
    pip_value: float | None = None,
) -> tuple[LiveSignal, float]:
    """Size and validate an order, returning exactly what to submit.

    Split out from :func:`submit_order_with_risk` so a caller can separate the
    two phases that matter for a submission lease: everything here happens
    before the broker can see an order, so a failure is safe to retry; the
    adapter call the caller makes next is not. The submission path claims its
    lease *after* this returns, so a plain validation or sizing refusal cannot
    lock the deployment out for the lease TTL.

    Nothing in here places an order. It does read broker state (positions,
    balance) because sizing has to see broker truth, and, for entries, the
    live quote for the entry-deviation gate (#125), which may reject.

    ``pip_value`` is a trusted per-symbol pip value from the caller (#146:
    account-currency P&L of one qty unit per 1.0 price move). When it is
    ``None`` (production) the adapter's :meth:`get_pip_value` supplies it from
    broker data, and an entry whose pip value cannot be determined is refused.
    A ``pip_value`` in signal metadata is never read.

    Raises :class:`UnreadableBrokerPositionQtyError` (after an operator alert)
    when a broker position row states no readable quantity (#263): the entry
    is refused rather than sized as if the account were flat.

    Locking: on a shared proven-hedged book this reads and rewrites the
    adapter's position maps (``resolve_owned_positions``), so the caller must
    hold the account's order-placement lock (``account_order_placement``)
    around the whole read-through-submit section - exactly as the scoped
    STOPPED sweep does. Both production callers
    (``_prepare_claim_and_submit_signal_locked`` and ``submit_order_with_risk``)
    already hold it; a new caller must too, and
    ``_deployment_open_positions_count`` deliberately does not take it, because
    the lock is a plain non-reentrant ``asyncio.Lock`` the callers already hold.
    """
    # Runtime init (``initialize_runtime``: Sentry + ``ensure_log_dir``)
    # deliberately stays OFF this path - a logging failure here could refuse
    # an exit that should flatten a position. Pinned by AST test; see
    # ``initialize_runtime``'s docstring.
    metadata = dict(signal.metadata or {})
    # Exits must return here and never reach the entry gate below: a halt
    # or promotion refusal must never trap an open position.
    if is_exit_order(signal.action, metadata):
        # Every exit closes only this deployment's own ledger quantity (#121),
        # never the whole netted broker position: a parsed exit/close message
        # (its instruction is in the metadata, whatever the action placeholder
        # says) and a plain or momentum-reversal SELL on a deployment that cannot
        # short (a full exit). Exits bypass risk sizing and the entry SL/TP guard
        # because they reduce exposure. The close side comes from the position (a
        # short is bought back), and the resolved qty is binding (C1/B2) so the
        # adapter never re-sizes.
        return await prepare_exit_intent_order(
            adapter,
            deployment,
            signal,
            instruction=None if is_exit_intent(metadata) else FULL_EXIT,
        )
    # Entry orders go through the ordered gate (G27, live_runner/entry_gate.py):
    # every check that used to live inline here is now a named step run in the
    # same order, with the same awaits. A Reject carries the exact exception
    # the inline code raised; re-raising it keeps logs, alerts and outcome
    # classification identical. Exits returned early above and never reach it.
    # Function-local import: entry_gate imports this module.
    from live_runner import entry_gate

    gate = entry_gate.EntryGate(
        adapter,
        deployment,
        signal,
        current_exposure=current_exposure,
        account_balance=account_balance,
        pip_value=pip_value,
    )
    decision = await gate.check()
    if isinstance(decision, entry_gate.Reject):
        raise decision.exc
    assert decision.prepared_signal is not None
    return decision.prepared_signal, decision.qty


async def submit_order_with_risk(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    signal: LiveSignal,
    *,
    current_exposure: float = 0.0,
    account_balance: float | None = None,
    pip_value: float | None = None,
) -> str:
    """Prepare an order and submit it, for callers with no lease to protect.

    The submission registers itself on the shutdown ledger (``_broker_mutation``)
    instead of trusting its caller to: broker work that is not counted in flight
    is work the shutdown drain does not wait for, and cancelling it mid-request
    leaves the broker outcome unknown. A future in-daemon caller therefore cannot
    bypass the ledger by calling this directly - the only way to send an order is
    through a counted submission.

    Refused with ``SubmissionRefusedError`` once a shutdown was requested: the
    alternative is sending an order through connections that are being torn down,
    outside the drain that would have waited for it.
    """
    # #562 review: a pending (resting stop/limit) entry is only safe on the
    # leased path, whose ``pre_submit`` hook runs the supersede cancel after
    # every upstream check. This direct chokepoint has no hook, so a pending
    # signal routed here would submit while the pending it supersedes keeps
    # resting — refuse loudly instead of silently sending it.
    if is_pending_entry_signal(signal.metadata):
        raise ValueError(
            "pending-entry signals require the leased submission path "
            "(pre-submit supersede); submit_order_with_risk refuses them"
        )
    # #562 decision (k)(a): a ``pending_entry_supersedes`` stamp frees cap
    # slots only because the leased path's pre-submit hook proves the
    # supersede cancel. Without that hook the stamp is dropped, so the
    # superseded pendings keep their slots (Opus bundle 131 N1).
    if PENDING_ENTRY_SUPERSEDES_KEY in (signal.metadata or {}):
        signal = signal.model_copy(
            update={
                "metadata": {
                    key: value
                    for key, value in (signal.metadata or {}).items()
                    if key != PENDING_ENTRY_SUPERSEDES_KEY
                }
            }
        )
    # Runtime init stays OFF this path (see ``prepare_order_with_risk``).
    async with _broker_mutation() as admitted:
        if not admitted:
            raise SubmissionRefusedError(
                "order submission refused: the daemon is shutting down; nothing "
                "was sent to the broker and its outcome is not unknown"
            )
        # #362: the position reads sizing and the caps make, and the submit
        # they feed, are one serialized section per account - another of this
        # daemon's submissions, or a STOPPED/kill-switch flatten, can never
        # interleave between them. A bounded wait that expires refuses with
        # AccountOrderLockTimeoutError: never submit on a read that may be
        # stale. Broker-side fills can still move the book inside the section;
        # reconciliation is the backstop for that residual race.
        async with _account_order_placement(deployment.account_id):
            prepared_signal, prepared_qty = await prepare_order_with_risk(
                adapter,
                deployment,
                signal,
                current_exposure=current_exposure,
                account_balance=account_balance,
                pip_value=pip_value,
            )
            # The same last-moment halt gate the leased submission path runs: this
            # caller has no claim to protect, but a halt written while the order was
            # being sized must still stop it. Entries only - an exit is never blocked.
            # Both post-prepare checks are the gate's post_broker phase, invoked at
            # the same points they ran before the move (G27).
            is_exit = is_exit_order(signal.action, signal.metadata or {})
            if not is_exit:
                # Function-local import: entry_gate imports this module. Exits
                # skip it here; the caps call below imports it for every order.
                from live_runner import entry_gate

                gate = entry_gate.EntryGate(adapter, deployment, signal)
                halt_decision = await gate.check_halt_recheck(
                    deployment.account_id
                )
                if halt_decision is not None:
                    raise halt_decision.exc
            # #302: the last check before the broker sees the order, independent of
            # the sizing code that produced it. Inside order_not_submitted so a
            # refusal is provably pre-request.
            with order_not_submitted():
                # Function-local import: entry_gate imports this module.
                from live_runner import entry_gate

                caps_decision = await entry_gate.EntryGate(
                    adapter, deployment, signal
                ).check_pre_submit_caps(
                    prepared_signal,
                    prepared_qty,
                    risk_config=_risk_config_for_deployment(deployment),
                )
                if isinstance(caps_decision, entry_gate.Reject):
                    raise caps_decision.exc
                prepared_qty = caps_decision.qty
                # The caps awaited up to PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS
                # of broker reads; a halt written inside that window must
                # still stop the order. Entries only - an exit is never
                # blocked. This is the last halt read before submit_order on
                # this path (the leased path has its own, inside the lease).
                if not is_exit:
                    halt_decision = await entry_gate.EntryGate(
                        adapter, deployment, signal
                    ).check_halt_recheck(deployment.account_id)
                    if halt_decision is not None:
                        # check_halt_recheck only refuses with LiveHaltError;
                        # like the post-prepare re-check above, the raw
                        # exception propagates - this path has no lease or
                        # refusal recording to route it through.
                        raise halt_decision.exc
            return await adapter.submit_order(prepared_signal, qty=prepared_qty)


def _mint_signal_idempotency_key(
    signal: TradeSignal, deployment: LiveDeploymentConfig, metadata: dict[str, object]
) -> None:
    """Mint a producer-stable idempotency key for a signal (C1).

    A redelivery returns the canonical row instead of a second broker
    order. Content-stable (same logical signal → same key); distinct
    signals differ by price/levels/time. Signals carrying a producer
    message id keep using it. CodeRabbit round: only mint from real
    producer identity — an empty timestamp slot would make distinct
    timestamp-less signals share one key and wrongly dedupe, so leave it
    unset instead (the execution layer derives a fill-content key
    downstream).
    """
    if metadata.get("discord_message_id") or metadata.get("idempotency_key"):
        return
    producer_stamp = metadata.get("signal_timestamp") or metadata.get("timestamp")
    if not producer_stamp:
        return
    # The same producer event can be redelivered with its timestamp spelled differently (``Z``
    # vs ``+00:00``, aware vs naive, another UTC offset). Key on the instant, not the spelling,
    # without rounding it: distinct instants - even a microsecond apart - keep distinct keys.
    # Text that is not a time keeps its verbatim form.
    raw_stamp = str(producer_stamp)
    canonical_stamp = canonical_utc_timestamp(producer_stamp) or raw_stamp

    def _key(stamp: str) -> str:
        key_material = "|".join(
            [
                str(deployment.id),
                str(signal.symbol).upper(),
                str(signal.action).lower(),
                repr(float(signal.entry_price)),
                repr(signal.stop_loss),
                repr(signal.take_profit),
                str(signal.timeframe),
                stamp,
            ]
        )
        return hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:32]

    metadata["idempotency_key"] = _key(canonical_stamp)
    if canonical_stamp != raw_stamp:
        # Signals persisted before #127 were keyed on the verbatim spelling. A replay of one of
        # them right after the upgrade (a restart is exactly when producers replay) must still
        # find that row instead of placing a second broker order, so the pre-#127 key travels
        # along as a lookup-only fallback. It is never stored as the row's own key.
        # Bound: this only dedupes a replay that carries the SAME spelling as the stored
        # pre-#127 row. A replay re-spelled differently (``Z`` stored, ``+00:00`` replayed)
        # misses it; closing that needs a data migration of stored keys and is not done here.
        metadata["legacy_idempotency_key"] = _key(raw_stamp)


def trade_signal_to_live_signal(
    signal: TradeSignal,
    deployment: LiveDeploymentConfig,
) -> LiveSignal:
    metadata: dict[str, object] = dict(signal.metadata or {})
    if signal.stop_loss is not None:
        metadata["stop_loss"] = float(signal.stop_loss)
    if signal.take_profit is not None:
        metadata["take_profit"] = float(signal.take_profit)
    metadata["timeframe"] = signal.timeframe
    metadata["source"] = str(metadata.get("source") or "internal")
    # #134: the submit/ack stamps are written by the broker path after the
    # order returns - a payload value under these names must never survive to
    # persistence. ``received_at_local`` is the local receipt stamp: a signal
    # source stamps it at parse time and the daemon carries it on the
    # signal through the candle-close wait; any other producer could smuggle
    # an arbitrary metadata value, so payload is never trusted here.
    metadata.pop("order_submitted_at", None)
    metadata.pop("broker_ack_at", None)
    metadata["received_at_local"] = (
        getattr(signal, "received_at_local", None)
        or datetime.now(timezone.utc).isoformat()
    )
    _mint_signal_idempotency_key(signal, deployment, metadata)
    if is_exit_intent(metadata):
        # A parsed exit is reduce-only whatever the deployment allows: on a
        # long+short deployment a plain sell is a real short, an exit is not
        # (#121). Validated here so a malformed instruction fails before sizing.
        exit_instruction_from_metadata(metadata)
        metadata["exit_only"] = True
        metadata["risk_sizing_mode"] = EXIT_ONLY_RISK_SIZING_MODE
        for key in ("stop_loss", "take_profit"):
            metadata.pop(key, None)
    elif signal.action in {"sell", "short"} and not _deployment_allows_short(deployment):
        metadata["exit_only"] = True
        metadata["risk_sizing_mode"] = EXIT_ONLY_RISK_SIZING_MODE
    # Whitelist at the conversion site itself (B-2): never default an unmapped
    # action to SELL. The TradeSignal Literal gates construction today, but a
    # future loosening (e.g. adding "close") must not silently become a live
    # short — reject it here with a structured reason.
    live_action: Literal["buy", "sell"]
    if signal.action in {"buy", "long"}:
        live_action = "buy"
    elif signal.action in {"sell", "short"}:
        live_action = "sell"
    else:
        raise ValueError(
            f"Unsupported signal action at conversion: {signal.action!r} "
            f"(symbol={signal.symbol}); refusing to "
            "default it to a live order side."
        )
    return LiveSignal(
        id=uuid.uuid4(),
        deployment_id=str(deployment.id),
        symbol=signal.symbol,
        action=live_action,
        theoretical_price=float(signal.entry_price),
        timestamp=datetime.now(timezone.utc),
        metadata=metadata,
    )


#: Statuses a deployment may open a new position from. Only ACTIVE: a pause or a stop
#: blocks entries in every wording of the rule.
#:
#: Derived from the shared tuple in ``deployments_store`` so this gate, the atomic
#: submission claim's SQL and the conflict halt's exempt set always widen together.
ENTRY_DISPATCH_STATUSES = frozenset(LIVE_DISPATCH_ENTRY_STATUSES)

#: Statuses a deployment may close a position from. PAUSED is included on purpose (#126
#: decision): "stop opening new positions" (the PAUSED row of the "Operator safety
#: controls" comment in `base_adapter.py`) must not also stop a
#: deployment closing what it already holds, or a pause forced by a broker-order-id
#: conflict would leave the known position open until its stop - exactly the exposure
#: the conflict could not explain. STOPPED keeps its own cancel-and-flatten enforcement
#: and is absent: a stopped deployment is closed by the sweeps, not by signal.
EXIT_DISPATCH_STATUSES = frozenset(LIVE_DISPATCH_EXIT_STATUSES)


def _signal_is_exit(
    action: str,
    metadata: Mapping[str, object] | None,
    deployment: LiveDeploymentConfig,
) -> bool:
    """Whether this deployment will dispatch the signal as a close (#126).

    :func:`live_runner.exit_signals.is_exit_order` alone is not the whole answer: a
    plain SELL on a deployment that cannot short is a full exit too, and that is
    decided per deployment, in :func:`trade_signal_to_live_signal` (which stamps
    ``exit_only``) - *after* the dispatch gates have already run. Answering it the
    same way here is what keeps "dispatched as an exit" and "gated as an exit" from
    drifting apart, and therefore what lets a pause reject entries while still
    closing a position a plain sell was about to close.
    """
    if is_exit_order(action, metadata):
        return True
    closes_only = str(action or "").strip().lower() in {"sell", "short"}
    return closes_only and not _deployment_allows_short(deployment)

async def _renew_submission_claim_until_cancelled(token: str) -> None:
    """Keep a submission lease alive while the broker call is in flight.

    A fixed 30 s lease used to expire under a slow submit, and a second
    dispatcher could then take it and submit a duplicate. Renewal runs at a
    third of the TTL, so a single missed beat is harmless. Losing the lease is
    logged loudly but does not cancel the in-flight call: the order may already
    be at the broker, and killing the coroutine would not recall it.
    """
    interval = max(LIVE_SUBMISSION_CLAIM_TTL_SECONDS / 3.0, 0.05)
    while True:
        await asyncio.sleep(interval)
        try:
            renewed = await asyncio.to_thread(
                renew_live_deployment_submission, token
            )
        except Exception as exc:  # except-kind: loop-survival
            # Keep trying: a transient DB error must not be what lets the lease
            # expire under an in-flight order.
            logger.error(
                "Could not renew the live submission lease; retrying next interval",
                extra={"data": {"token": token, "error": repr(exc)}},
            )
            continue
        if not renewed:
            logger.error(
                "Live submission lease was lost while the order was in flight; "
                "the outcome must be reconciled before the next submission",
                extra={"data": {"token": token}},
            )
            return


# The coordinator the submission gate consults is ``runtime.active_shutdown``:
# the process-wide ``runtime.shutdown`` in production, and whatever a test or
# embedder injects into ``run_daemon(shutdown=...)`` for that run. The gate and
# the drain must sit on the same object: a drain that counts a different
# coordinator's in-flight work sees an always-zero count, waits for nothing,
# and then cancels an order submission that was halfway to the broker - the
# exact failure graceful shutdown exists to prevent.
def _begin_submission() -> bool:
    """Register in-flight broker work (order submission or mutation)."""
    return current_runtime().begin_submission()


def _end_submission() -> None:
    """Unregister it once the broker has answered."""
    current_runtime().end_submission()


@contextlib.asynccontextmanager
async def _broker_mutation() -> AsyncIterator[bool]:
    """Count one broker mutation on the shutdown ledger for the drain to see.

    A broker mutation - a trailing-stop amendment, a stopped deployment's
    enforcement sweep, a kill-switch sweep - has the same two requirements as
    an order submission,
    and the two share one in-flight ledger (an order submission *is* a broker
    mutation):

    * it must not START once shutdown was requested (yields ``False``). Sending
      one would mutate a broker order through connections the daemon is tearing
      down; the caller skips the mutation instead, which leaves the money-safety
      action for the next pass or the next start to retry.
    * one that is already running must be awaited by the shutdown drain. The
      daemon's loops run in tasks the shutdown cancels, so an unregistered
      mutation would be cancelled out from under the broker request and the
      daemon could never say whether the broker applied it.
    """
    if not _begin_submission():
        yield False
        return
    try:
        yield True
    finally:
        _end_submission()


async def _submit_internal_strategy_signal(
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    trade_signal: TradeSignal,
    pre_submit: Callable[[], Awaitable[bool]] | None = None,
) -> str:
    """Route one internally generated strategy signal through the shared chokepoint.

    The signal was produced by ``internal_strategy_runner`` on a closed bar;
    conversion, sizing, the submission claim and adapter persistence are the
    same shared submission path. The only internal-specific gate is the
    short-side check: ``trade_signal_to_live_signal`` would otherwise turn a
    SHORT entry on a long-only deployment into a full exit, which is the
    opposite of what the strategy asked for — skip it instead.

    Returns the chokepoint's ``SUBMIT_OUTCOME_*`` so the runner can count
    refusals toward its escalation; its own pre-chokepoint skips report
    ``refused``.
    """
    account_id = str(deployment.account_id)
    direction = str(
        (trade_signal.metadata or {}).get("internal_direction") or ""
    ).upper()
    if direction == "SHORT" and not is_exit_order(
        trade_signal.action, trade_signal.metadata
    ):
        try:
            allows_short = _deployment_allows_short(deployment)
        except ValueError:
            logger.exception(
                "Invalid deployment boolean config; skipping internal signal",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": trade_signal.symbol,
                    }
                },
            )
            return SUBMIT_OUTCOME_REFUSED
        if not allows_short:
            logger.warning(
                "Internal strategy SHORT entry skipped: deployment does not allow shorts",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": trade_signal.symbol,
                    }
                },
            )
            return SUBMIT_OUTCOME_REFUSED
    try:
        live_signal = trade_signal_to_live_signal(trade_signal, deployment)
    except ValueError:
        logger.exception(
            "Internal strategy signal failed conversion; skipping",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": trade_signal.symbol,
                }
            },
        )
        return SUBMIT_OUTCOME_REFUSED

    is_exit = is_exit_order(live_signal.action, live_signal.metadata)
    if is_exit:
        async with _exit_lock(account_id, live_signal.symbol):
            return await _prepare_claim_and_submit_signal(
                account_id, adapter, deployment, trade_signal, live_signal,
                is_exit=True, pre_submit=pre_submit,
            )
    return await _prepare_claim_and_submit_signal(
        account_id, adapter, deployment, trade_signal, live_signal,
        is_exit=False, pre_submit=pre_submit,
    )


def _halt_state_unreadable_alert(exc: LiveHaltError) -> dict[str, str]:
    """The ops-alert marker for a kill-switch refusal whose halt state was unreadable.

    A refusal under a readable halt is the operator's own switch working, and
    paging on every blocked signal would be noise. An UNREADABLE halt state is
    different: the entry fails closed because the state cannot be read, which
    is a fault the operator has to look at (#304).
    """
    if exc.state_unreadable:
        return {"alert": "entry_refused_halt_state_unreadable"}
    return {}


def _record_halt_refusal(decision: SignalDecisionRecorder | None, exc: LiveHaltError) -> None:
    """Write the ``halt_refused`` decision record for a kill-switch refusal (#386).

    Every ``LiveHaltError`` catch on the submission path owes the decision
    audit trail the same record: the outcome, the halt's mode and whether the
    halt state itself was unreadable (fail-closed). One helper keeps the three
    sites identical instead of three copies drifting apart.
    """
    if decision is None:
        return
    decision.refused(
        "halt_refused",
        detail=str(exc),
        halt_mode=exc.mode.value if exc.mode is not None else None,
        halt_state_unreadable=exc.state_unreadable,
    )


def _record_loss_breaker_refusal(
    decision: SignalDecisionRecorder | None, exc: LossBreakerBreachError
) -> None:
    """Write the ``loss_breaker_refused`` decision record for a breaker refusal.

    Same audit gap as ``halt_refused`` (#386): the catch persisted the
    rejection but left no decision record, so a tripped loss breaker was
    invisible in the decision archive.
    """
    if decision is None:
        return
    decision.refused(
        "loss_breaker_refused",
        detail=str(exc),
        breaker_scope=exc.scope,
        breaker_kind=exc.kind,
        breaker_state_unreadable=exc.state_unreadable,
    )


async def _persist_submission_rejection(
    deployment: LiveDeploymentConfig,
    live_signal: LiveSignal,
    *,
    stage: str,
    exc: BaseException,
) -> None:
    """Best-effort record of a signal refused before broker submission (#134).

    Rejections are part of the cost picture: the quote snapshot and timing a
    refused signal carried must not die with the log line. A gate rejection
    contributes its quote record via ``_entry_gate_record``.

    Never raises and never changes the refusal: a bookkeeping failure is
    logged and the refusal stands. When the adapter already persisted a
    ``live_signals`` row for this signal (a refusal after ``save_live_signal``),
    that row IS the record - its NULL submit/ack stamps flag the non-submission
    - so no second row is written.
    """
    try:
        # Bounded: this runs on the refusal path, possibly inside the
        # per-symbol exit lock, so a contended database must not delay the
        # operator-visible log or the fan-out to sibling deployments. The two
        # lookups share one deadline (wait_for bounds the await, not the
        # worker thread - a stuck DB call still finishes in the background).
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        existing = await asyncio.wait_for(
            asyncio.to_thread(get_live_signal_metadata, str(live_signal.id)),
            timeout=max(0.0, deadline - loop.time()),
        )
        if existing is not None:
            return
        await asyncio.wait_for(
            asyncio.to_thread(
                save_live_signal_rejection,
                live_signal,
                stage=stage,
                reason=str(exc),
                extra_metadata=_entry_gate_record(exc),
            ),
            timeout=max(0.0, deadline - loop.time()),
        )
    except Exception:  # except-kind: loop-survival
        logger.warning(
            "Could not persist live signal rejection",
            extra={
                "data": {
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "stage": stage,
                }
            },
            exc_info=True,
        )


async def _prepare_claim_and_submit_signal(
    account_id: str,
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    normalized_signal: TradeSignal,
    live_signal: LiveSignal,
    *,
    is_exit: bool,
    decision: SignalDecisionRecorder | None = None,
    pre_submit: Callable[[], Awaitable[bool]] | None = None,
) -> str:
    """Prepare, claim and submit one signal; report the outcome.

    Returns one of the ``SUBMIT_OUTCOME_*`` constants: ``submitted`` reached
    the broker, ``ignored`` was a deliberate no-op, ``refused`` was rejected
    before the broker saw anything, ``unknown`` means the broker may have the
    order. Callers that only fan out ignore the value; the internal
    strategy runner counts non-clean outcomes toward its escalation.

    The whole prepare -> claim -> caps -> submit section runs under the
    account's order-placement lock (#362): the broker position reads sizing
    and the caps make, and the submit they feed, are atomic with respect to
    every other signal submission of the same account and to STOPPED/
    kill-switch flattens. Broker-side fills can still move the book inside
    the section; reconciliation is the backstop. A bounded wait that expires
    refuses with ``account_order_lock_timeout`` - the order is never sized or
    submitted on a read that may be stale.
    """
    # Runtime init stays OFF this path (see ``prepare_order_with_risk``).
    # Refusal logs name the actual metadata source rather than a hardcoded
    # label: "internal" is the internal strategy runner's stamp.
    _metadata = getattr(live_signal, "metadata", None) or {}
    source_label = (
        "Internal strategy"
        if str(_metadata.get("source") or "").strip().lower() == "internal"
        else "Trade"
    )
    try:
        async with _account_order_placement(account_id):
            # The lock wait is bounded but can still be long: re-run the age
            # gate now that the section has started, so a signal that was fresh
            # at dispatch cannot be sized and submitted after it expired (#362).
            # The call is unconditional: ``received_at`` absent makes the age
            # comparison a no-op, but the entry timeframe-vocabulary refusal
            # must still run - an unstamped entry with an unrecognised label
            # cannot slip through the skip (#522).
            try:
                _validate_signal_age_before_wait(
                    normalized_signal,
                    deployment,
                    timeframe=(
                        getattr(normalized_signal, "timeframe", None)
                        or str(
                            (live_signal.metadata or {}).get("timeframe")
                            or deployment.timeframe
                        )
                    ),
                    require_producer_timestamp=False,
                    is_exit=is_exit,
                )
            except ValueError as exc:
                return await _refuse_signal_aged_out_after_lock(
                    account_id,
                    deployment,
                    live_signal,
                    is_exit=is_exit,
                    decision=decision,
                    exc=exc,
                    source_label=source_label,
                )
            return await _prepare_claim_and_submit_signal_locked(
                account_id,
                adapter,
                deployment,
                normalized_signal,
                live_signal,
                is_exit=is_exit,
                decision=decision,
                source_label=source_label,
                pre_submit=pre_submit,
            )
    except AccountOrderLockTimeoutError as exc:
        return await _refuse_account_order_lock_timeout(
            account_id,
            deployment,
            live_signal,
            is_exit=is_exit,
            decision=decision,
            exc=exc,
            source_label=source_label,
        )


async def _refuse_account_order_lock_timeout(
    account_id: str,
    deployment: LiveDeploymentConfig,
    live_signal: LiveSignal,
    *,
    is_exit: bool,
    decision: SignalDecisionRecorder | None,
    exc: AccountOrderLockTimeoutError,
    source_label: str,
) -> str:
    """Record the fail-closed refusal of an order that could not take the lock.

    Nothing was sent to the broker and no broker state was read for sizing, so
    this is a plain pre-submission refusal - but for an exit it leaves the
    position open, which is an operator-visible error like every other refused
    exit (#121).
    """
    if is_exit:
        logger.error(
            "Exit signal refused: the account's order-placement lock could not "
            "be acquired in time; nothing was sent to the broker and the "
            "position stays open",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "action": live_signal.action,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare_exit", exc=exc
        )
    else:
        logger.warning(
            f"{source_label} signal refused: the account's order-placement "
            "lock could not be acquired in time; nothing was sent to the broker",
            extra={
                "data": {
                    "alert": "entry_refused_order_lock_timeout",
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
    if decision is not None:
        decision.refused("account_order_lock_timeout", detail=str(exc))
    return SUBMIT_OUTCOME_REFUSED


async def _refuse_signal_aged_out_after_lock(
    account_id: str,
    deployment: LiveDeploymentConfig,
    live_signal: LiveSignal,
    *,
    is_exit: bool,
    decision: SignalDecisionRecorder | None,
    exc: ValueError,
    source_label: str,
) -> str:
    """Record a signal that expired while it waited for the account lock.

    The age gate ran before dispatch and again inside the order-placement
    section; this is the second refusal, so it gets its own reason rather than
    looking like a sizing failure. Nothing reached the broker.
    """
    reason = "signal_aged_out_during_lock_wait"
    if is_exit:
        logger.error(
            "Exit signal refused after the order-placement lock wait: the "
            "signal aged out before the section started; nothing was sent to "
            "the broker and the position stays open",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "action": live_signal.action,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare_exit", exc=exc
        )
    else:
        logger.warning(
            f"{source_label} signal refused after the order-placement lock "
            "wait: the signal aged out before the section started; nothing "
            "was sent to the broker",
            extra={
                "data": {
                    "alert": "entry_refused_signal_aged_out",
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
    if decision is not None:
        decision.refused(reason, detail=str(exc))
    return SUBMIT_OUTCOME_REFUSED


async def _prepare_claim_and_submit_signal_locked(
    account_id: str,
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    normalized_signal: TradeSignal,
    live_signal: LiveSignal,
    *,
    is_exit: bool,
    decision: SignalDecisionRecorder | None,
    source_label: str,
    pre_submit: Callable[[], Awaitable[bool]] | None = None,
) -> str:
    """The claim-and-submit body, run under the account order-placement lock.

    Split from :func:`_prepare_claim_and_submit_signal` so the bounded lock
    wait wraps exactly the section that reads broker position state and
    submits; ``source_label`` is computed once by the wrapper.
    """
    # Prepare before claiming. Sizing and the fail-closed SL/TP validation run
    # here, and every failure in them happens before an order can reach the
    # broker. Claiming first (as this used to) held the lease for the whole TTL
    # on a plain validation refusal, locking the deployment out for no reason.
    try:
        prepared_signal, prepared_qty = await prepare_order_with_risk(
            adapter, deployment, live_signal
        )
    except NothingToExitError as exc:
        if isinstance(exc, LotPositionUnresolvedError):
            # #422: a hedging-book exit whose own position cannot be proven
            # is a refused exit, not a nothing-to-close ignore - prepare
            # already emitted the ERROR alert (and possibly the durable
            # flag), so this records the refusal the same way every other
            # pre-submission exit refusal is recorded.
            await _persist_submission_rejection(
                deployment, live_signal, stage="prepare_exit", exc=exc
            )
            if decision is not None:
                decision.refused("lot_position_unresolved", detail=str(exc))
            return SUBMIT_OUTCOME_REFUSED
        # #121 decision 1: no position -> ignore and log. Not an error. A broker
        # position that is all somebody else's is worth a warning: either this
        # deployment never held it, or its ledger missed a fill.
        log = logger.warning if exc.broker_qty else logger.info
        log(
            "Exit signal ignored: nothing of this deployment's to close",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "broker_qty": exc.broker_qty,
                    "reason": str(exc),
                }
            },
        )
        if decision is not None:
            decision.ignored("nothing_to_exit", detail=str(exc))
        return SUBMIT_OUTCOME_IGNORED
    except ExitBelowStepError as exc:
        _log_exit_below_step(account_id, deployment, live_signal.symbol, exc)
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare_exit", exc=exc
        )
        if decision is not None:
            decision.ignored("exit_below_step", detail=str(exc))
        return SUBMIT_OUTCOME_IGNORED
    except ExitInFlightError as exc:
        # An error, not a skipped signal: nothing was sent and this deployment's
        # position stays open (a later exit signal is sized once the earlier
        # exit is over, but this one is not queued). An operator has to look.
        logger.error(
            "Exit signal refused: a previous exit of this deployment is still "
            "working, the other deployments' working exits leave nothing to "
            "close, or no earlier exit can be shown to be finished; nothing was "
            "sent to the broker and the position stays open",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare_exit", exc=exc
        )
        if decision is not None:
            decision.refused("exit_in_flight", detail=str(exc))
        return SUBMIT_OUTCOME_REFUSED
    except LiveHaltError as exc:
        # The kill switch (#300) refused this entry. Nothing was sent, which is
        # the halt working; reported as its own reason rather than as a generic
        # refusal, so an operator sees the halt they just set instead of hunting
        # for a validation error.
        logger.warning(
            "Entry refused by the kill switch; nothing was sent to the broker",
            extra={
                "data": {
                    **_halt_state_unreadable_alert(exc),
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "halt_mode": exc.mode.value if exc.mode is not None else None,
                    "halt_state_unreadable": exc.state_unreadable,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
        _record_halt_refusal(decision, exc)
        return SUBMIT_OUTCOME_REFUSED
    except LossBreakerBreachError as exc:
        # The loss circuit breaker (#301) refused this entry. Nothing was sent,
        # which is the breaker working; reported distinctly so an operator sees
        # the tripped scope instead of hunting for a validation error. The
        # breaker already logged the latch alert; this is the per-signal record.
        logger.warning(
            "Entry refused by the loss circuit breaker; nothing was sent to the broker",
            extra={
                "data": {
                    **(
                        {"alert": "entry_refused_loss_breaker_state_unreadable"}
                        if exc.state_unreadable
                        else {}
                    ),
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "breaker_scope": exc.scope,
                    "breaker_kind": exc.kind,
                    "breaker_state_unreadable": exc.state_unreadable,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
        _record_loss_breaker_refusal(decision, exc)
        return SUBMIT_OUTCOME_REFUSED
    except UnknownSignalLevelKeysError as exc:
        # N08: the entry gate refused a signal whose metadata carries
        # SL/TP-shaped keys outside the alias allowlist. The gate already
        # logged the ERROR alert (account, signal id, keys); here the refusal
        # is recorded like every other pre-submission one - persisted
        # rejection at stage "prepare" and the refused outcome. Nothing was
        # sent to the broker.
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
        if decision is not None:
            decision.refused("unknown_level_keys", detail=str(exc))
        return SUBMIT_OUTCOME_REFUSED
    except PositionLimitError as exc:
        # #422: an open-position cap refused this entry. Which cap bound -
        # the account-wide ``max_positions`` or this deployment's own
        # ``max_deployment_positions`` - is in the reason and the detail.
        logger.warning(
            "Entry refused by the %s position cap; nothing was sent to the broker",
            exc.scope,
            extra={
                "data": {
                    "alert": "entry_refused_position_cap",
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "position_cap_scope": exc.scope,
                    "position_cap_count": exc.count,
                    "position_cap_limit": exc.limit,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
        if decision is not None:
            decision.refused(f"{exc.scope}_position_cap", detail=str(exc))
        return SUBMIT_OUTCOME_REFUSED
    except DeploymentAttributionError as exc:
        # #422: the per-deployment position count could not be read on a
        # shared hedged account; the entry fails closed rather than sizing
        # on a guess. ERROR, matching the alert the gate already emitted for
        # this same read, so the per-refusal record and the alert agree.
        logger.error(
            "Entry refused: per-deployment position attribution is unreadable; "
            "nothing was sent to the broker",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "reason": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
        if decision is not None:
            decision.refused("deployment_attribution_unreadable", detail=str(exc))
        return SUBMIT_OUTCOME_REFUSED
    except Exception as exc:  # except-kind: money-decision
        if is_exit:
            # A refused exit leaves this deployment's position open: an operator
            # has to look at it, so it is an error, not a skipped signal (#121).
            logger.error(
                "Exit signal refused before submission; nothing was sent to the "
                "broker and the position stays open",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": live_signal.symbol,
                        "action": live_signal.action,
                        "error": str(exc),
                    }
                },
            )
            await _persist_submission_rejection(
                deployment, live_signal, stage="prepare_exit", exc=exc
            )
            if decision is not None:
                decision.refused("exit_pre_submission_error", detail=str(exc))
            return SUBMIT_OUTCOME_REFUSED
        logger.warning(
            f"{source_label} signal refused before submission; nothing was sent to the broker",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": live_signal.symbol,
                    "error": str(exc),
                }
            },
        )
        await _persist_submission_rejection(
            deployment, live_signal, stage="prepare", exc=exc
        )
        if decision is not None:
            decision.refused("pre_submission_error", detail=str(exc))
        return SUBMIT_OUTCOME_REFUSED

    # Kill switch (#300), read again at the last moment before the broker sees
    # anything. The gate in `prepare_order_with_risk` ran before the broker
    # reads, so an operator who halted the account while this entry was being
    # sized must not have the order land anyway - that window is exactly when the
    # halt is being used. Nothing has been claimed at this point, so a refusal
    # costs no submission lease. Exits skip it for the same reason they skip the
    # gate in `prepare_order_with_risk`: a halt must never trap an open position.
    if not is_exit:
        # Function-local import: entry_gate imports this module.
        from live_runner import entry_gate

        halt_decision = await entry_gate.EntryGate(
            adapter, deployment, live_signal
        ).check_halt_recheck(account_id)
        if halt_decision is not None:
            halt_exc = halt_decision.exc
            assert isinstance(halt_exc, LiveHaltError)
            logger.warning(
                "Entry refused by the kill switch at the submission gate; nothing was "
                "sent to the broker and the submission lease was never claimed",
                extra={
                    "data": {
                        **_halt_state_unreadable_alert(halt_exc),
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": live_signal.symbol,
                        "halt_mode": halt_exc.mode.value if halt_exc.mode is not None else None,
                        "halt_state_unreadable": halt_exc.state_unreadable,
                        "reason": str(halt_exc),
                    }
                },
            )
            await _persist_submission_rejection(
                deployment, live_signal, stage="prepare", exc=halt_exc
            )
            _record_halt_refusal(decision, halt_exc)
            return SUBMIT_OUTCOME_REFUSED

    # Shutdown gate + in-flight registration happen in one synchronous step, so
    # a signal either is refused here or is counted as in flight before any
    # await: the shutdown drain can never miss an order that is about to be sent.
    if not _begin_submission():
        if is_exit:
            # A dropped exit leaves this deployment's position open, exactly like
            # every other refused exit (#121): an operator has to look at it, so
            # it is an error, not a skipped signal.
            logger.error(
                "Exit signal refused before submission: the daemon is shutting "
                "down; nothing was sent to the broker and the position stays open",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": live_signal.symbol,
                        "action": live_signal.action,
                        "is_exit": True,
                    }
                },
            )
        else:
            logger.warning(
                f"Skipping {source_label.lower()} signal: daemon is shutting "
                "down; nothing was sent to the broker",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": live_signal.symbol,
                        "is_exit": False,
                    }
                },
            )
        if decision is not None:
            decision.refused("shutdown_requested")
        return SUBMIT_OUTCOME_REFUSED
    try:
        return await _claim_and_submit_prepared_signal(
            account_id,
            adapter,
            deployment,
            normalized_signal,
            live_signal,
            prepared_signal,
            prepared_qty,
            is_exit=is_exit,
            decision=decision,
            source_label=source_label,
            pre_submit=pre_submit,
        )
    finally:
        _end_submission()


async def _refuse_entry_halted_with_lease(
    account_id: str,
    deployment: LiveDeploymentConfig,
    live_signal: LiveSignal,
    *,
    claim_token: str,
    halt_exc: LiveHaltError,
    decision: SignalDecisionRecorder | None,
    checkpoint: str,
) -> str:
    """Release the submission lease and record a halt refusal after the claim.

    The order provably never reached the broker, so the lease is released and
    the refusal is recorded exactly like the other halt refusals on this
    path. ``checkpoint`` names where the halt was seen for the log line.
    """
    try:
        await asyncio.to_thread(release_live_deployment_submission, claim_token)
    except Exception:  # except-kind: loop-survival
        # The lease expires on its own; never let the cleanup turn a
        # handled refusal into an exception that aborts the fan-out.
        logger.exception("Could not release the submission lease")
    logger.warning(
        f"Entry refused by the kill switch {checkpoint}; "
        "released the lease and nothing was sent to the broker",
        extra={
            "data": {
                **_halt_state_unreadable_alert(halt_exc),
                "account_id": account_id,
                "deployment_id": str(deployment.id),
                "symbol": live_signal.symbol,
                "halt_mode": halt_exc.mode.value if halt_exc.mode is not None else None,
                "halt_state_unreadable": halt_exc.state_unreadable,
                "reason": str(halt_exc),
            }
        },
    )
    await _persist_submission_rejection(
        deployment, live_signal, stage="prepare", exc=halt_exc
    )
    _record_halt_refusal(decision, halt_exc)
    return SUBMIT_OUTCOME_REFUSED


async def _claim_and_submit_prepared_signal(
    account_id: str,
    adapter: BaseLiveAdapter,
    deployment: LiveDeploymentConfig,
    normalized_signal: TradeSignal,
    live_signal: LiveSignal,
    prepared_signal: LiveSignal,
    prepared_qty: float,
    *,
    is_exit: bool,
    decision: SignalDecisionRecorder | None,
    source_label: str,
    pre_submit: Callable[[], Awaitable[bool]] | None = None,
) -> str:
    """Claim the submission lease and submit the prepared order.

    Split out of :func:`_prepare_claim_and_submit_signal` so the shutdown gate
    (``_begin_submission``/``_end_submission``) wraps exactly the section that
    can reach the broker: the claim, the post-claim halt re-check and the
    ``adapter.submit_order`` call. Everything before it is sizing and
    validation, which the drain does not need to wait for.
    """
    # Atomic submission claim. The status re-checks above ran against a
    # snapshot; between them and the broker call an operator can pause the
    # deployment, and the reconciler can halt entries. The claim turns "still
    # dispatchable and not entries-halted" into a single atomic database fact
    # taken immediately before submission, so either gate either wins the race
    # (the claim fails and nothing is sent) or is already in effect while this
    # dispatcher finishes the order it had already claimed. For an exit the claim
    # also passes a PAUSED row, because a pause does not forbid closing what is
    # held (#126 decision) - it still refuses any status the daemon does not know.
    claim_token = uuid.uuid4().hex
    claimed = await asyncio.to_thread(
        claim_live_deployment_submission,
        str(deployment.id),
        claim_token,
        allow_paused=is_exit,
        refuse_entries_halt=not is_exit,
    )
    if not claimed:
        logger.info(
            f"Skipping {source_label.lower()} signal: deployment no longer "
            "ACTIVE at submission claim",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": str(deployment.id),
                    "symbol": normalized_signal.symbol,
                    "snapshot_status": deployment.status,
                }
            },
        )
        if decision is not None:
            decision.refused("submission_claim_failed")
        return SUBMIT_OUTCOME_REFUSED

    # The claim itself awaited the database, so a halt written while it ran is
    # still unseen by the gate above. Read the halt one last time now that the
    # lease is held: a refusal releases the lease (the order never reached the
    # broker, so nothing is in flight) and this is the last checkpoint before
    # `adapter.submit_order`. Exits skip it for the same reason as above.
    if not is_exit:
        # Function-local import: entry_gate imports this module.
        from live_runner import entry_gate

        halt_decision = await entry_gate.EntryGate(
            adapter, deployment, live_signal
        ).check_halt_recheck(account_id)
        if halt_decision is not None:
            halt_exc = halt_decision.exc
            if not isinstance(halt_exc, LiveHaltError):
                # check_halt_recheck only refuses with LiveHaltError; anything
                # else is a bug - propagate it rather than record a halt
                # refusal that never happened.
                raise halt_exc
            return await _refuse_entry_halted_with_lease(
                account_id,
                deployment,
                live_signal,
                claim_token=claim_token,
                halt_exc=halt_exc,
                decision=decision,
                checkpoint="after the submission claim",
            )

    renew_task = asyncio.create_task(
        _renew_submission_claim_until_cancelled(claim_token),
        name=f"submission-claim-renewal-{deployment.id}",
    )
    try:
        try:
            # #302: the last check before the broker sees the order,
            # independent of the sizing code that produced it. Inside
            # order_not_submitted so a refusal is provably pre-request and
            # the submission lease is released below.
            with order_not_submitted():
                # Function-local import: entry_gate imports this module.
                from live_runner import entry_gate

                caps_decision = await entry_gate.EntryGate(
                    adapter, deployment, live_signal
                ).check_pre_submit_caps(
                    prepared_signal,
                    prepared_qty,
                    risk_config=_risk_config_for_deployment(deployment),
                )
                if isinstance(caps_decision, entry_gate.Reject):
                    raise caps_decision.exc
                prepared_qty = caps_decision.qty
                # The caps awaited up to PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS
                # of broker reads; a halt written inside that window must
                # still stop the order. Entries only - an exit is never
                # blocked. This is the last halt read before submit_order on
                # this path (the direct path has its own, without a lease).
                if not is_exit:
                    halt_decision = await entry_gate.EntryGate(
                        adapter, deployment, live_signal
                    ).check_halt_recheck(account_id)
                    if halt_decision is not None:
                        halt_exc = halt_decision.exc
                        if isinstance(halt_exc, LiveHaltError):
                            return await _refuse_entry_halted_with_lease(
                                account_id,
                                deployment,
                                live_signal,
                                claim_token=claim_token,
                                halt_exc=halt_exc,
                                decision=decision,
                                checkpoint="after the pre-submit caps",
                            )
                        # check_halt_recheck only refuses with LiveHaltError;
                        # anything else is a bug - the generic submit-failure
                        # path below records it like any other refusal.
                        raise halt_exc
                # #527 review (decision c): the caller's last-chance hook —
                # the internal runner's pending-entry supersede — runs here,
                # inside the order-placement lock and inside
                # ``order_not_submitted``, after every validation and halt
                # re-check and immediately before the broker sees the order.
                # ``False`` refuses: the lease is released below and nothing
                # was sent, so a refused signal leaves the resting pending
                # it would have superseded untouched.
                if pre_submit is not None and not await pre_submit():
                    raise ValueError(
                        "Pre-submit hook refused the order; nothing was sent "
                        "to the broker."
                    )
                # #605: the balance poll trips the loss breaker without the
                # order lock, so a trip can land during any await above. Read
                # last, after the hook's broker calls: a pending the hook just
                # retired is one the breaker's own sweep would cancel anyway.
                if not is_exit:
                    await asyncio.to_thread(
                        refuse_entry_if_loss_breaker_latched, deployment
                    )
            broker_order_id = await adapter.submit_order(
                prepared_signal, qty=prepared_qty
            )
        except Exception as exc:  # except-kind: money-decision
            # Two provably-definitive outcomes release the lease: a failure
            # marked pre-request (nothing was sent) and a broker's correlated
            # refusal of the request itself (nothing was opened/closed).
            broker_rejected = isinstance(exc, BrokerOrderRejectedError)
            if is_order_not_submitted(exc) or broker_rejected:
                # The order never reached the broker, or the broker answered
                # with a definitive refusal: either way nothing is in flight,
                # so the lease can be released and the next signal is not
                # locked out for the TTL.
                try:
                    await asyncio.to_thread(
                        release_live_deployment_submission, claim_token
                    )
                except Exception:  # except-kind: loop-survival
                    # The lease expires on its own. Never let the cleanup turn a
                    # handled refusal into an exception that aborts the fan-out
                    # to the remaining deployments.
                    logger.exception("Could not release the submission lease")
                if isinstance(exc, ExitBelowStepError):
                    # The adapter's own floor found less than one step to close:
                    # an ignored exit, like the daemon's own check, not a failure.
                    _log_exit_below_step(
                        account_id, deployment, prepared_signal.symbol, exc
                    )
                    await _persist_submission_rejection(
                        deployment, prepared_signal, stage="submit_exit", exc=exc
                    )
                    if decision is not None:
                        decision.ignored("exit_below_step", detail=str(exc))
                    return SUBMIT_OUTCOME_IGNORED
                # A refused exit leaves the position open (#121): error, so an
                # operator sees it. A refused entry opened nothing: warning.
                log = logger.error if is_exit else logger.warning
                if broker_rejected:
                    refusal_message = (
                        "Exit signal was rejected by the broker; "
                        "released the submission lease and the position stays open"
                        if is_exit
                        else f"{source_label} signal was rejected by the broker; "
                        "released the submission lease"
                    )
                    refusal_reason = (
                        "exit_broker_rejected" if is_exit else "broker_rejected"
                    )
                else:
                    refusal_message = (
                        "Exit signal was refused before the broker request; "
                        "released the submission lease and the position stays open"
                        if is_exit
                        else f"{source_label} signal was refused before the "
                        "broker request; released the submission lease"
                    )
                    refusal_reason = (
                        "broker_refused_pre_request"
                        if not is_exit
                        else "exit_refused_pre_request"
                    )
                log(
                    refusal_message,
                    extra={
                        "data": {
                            # Every other refusal here already logged at its
                            # origin; a malformed breaker setting did not (#605).
                            **(
                                {"alert": "entry_refused_loss_breaker_state_unreadable"}
                                if isinstance(exc, LossBreakerBreachError)
                                and exc.kind == "config_invalid"
                                else {}
                            ),
                            "account_id": account_id,
                            "deployment_id": str(deployment.id),
                            "symbol": prepared_signal.symbol,
                            "action": prepared_signal.action,
                            "exit": is_exit,
                            "error": str(exc),
                        }
                    },
                )
                await _persist_submission_rejection(
                    deployment,
                    prepared_signal,
                    stage="submit_exit" if is_exit else "submit",
                    exc=exc,
                )
                if isinstance(exc, LossBreakerBreachError):
                    _record_loss_breaker_refusal(decision, exc)
                elif decision is not None:
                    decision.refused(refusal_reason, detail=str(exc))
                return SUBMIT_OUTCOME_REFUSED
            # **Do not release the lease.** The broker may have accepted the
            # order and only the response was lost; releasing would let the next
            # signal submit a duplicate before anyone reconciled. The lease is
            # left to expire, which the drain reports as INDETERMINATE rather
            # than DRAINED.
            logger.error(
                f"{source_label} signal submission failed with an unknown "
                "outcome; holding the submission lease until it expires and "
                "requiring reconciliation before the next submit",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": str(deployment.id),
                        "symbol": prepared_signal.symbol,
                        "action": prepared_signal.action,
                        "exit": is_exit,
                        "error": str(exc),
                    }
                },
            )
            if decision is not None:
                decision.unknown(
                    "broker_submit_outcome_unknown", detail=str(exc)
                )
            return SUBMIT_OUTCOME_UNKNOWN
    finally:
        renew_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renew_task

    try:
        await asyncio.to_thread(release_live_deployment_submission, claim_token)
    except Exception:  # except-kind: loop-survival
        # The order is already at the broker, so the lease expiring on its own
        # is harmless. A cleanup failure must not abort the fan-out or skip the
        # "submitted" log line below.
        logger.exception(
            "Could not release the submission lease; it expires on its own",
            extra={"data": {"deployment_id": str(deployment.id)}},
        )
    logger.info(
        f"{source_label} signal submitted",
        extra={
            "data": {
                "account_id": account_id,
                "deployment_id": str(deployment.id),
                "signal_id": str(live_signal.id),
                "broker_order_id": broker_order_id,
                "symbol": prepared_signal.symbol,
                "action": prepared_signal.action,
                "exit": is_exit,
            }
        },
    )
    if decision is not None:
        decision.traded(
            detail=str(broker_order_id) if broker_order_id is not None else None,
            broker_order_id=(
                str(broker_order_id) if broker_order_id is not None else None
            ),
        )
    return SUBMIT_OUTCOME_SUBMITTED



def _create_adapter_for_account(
    account: LiveAccountConfig,
    *,
    accounts_env_values: Mapping[str, str] | None = None,
    accounts_env_path: Path | str | None = None,
) -> BaseLiveAdapter | None:
    # C1: an explicitly passed (even empty) mapping wins over os.environ —
    # a falsy-but-present mapping must not fall through to process env.
    env_values = accounts_env_values if accounts_env_values is not None else os.environ
    adapter_factory = find_broker_spec(account.broker)
    if adapter_factory is None:
        logger.warning(
            "Broker not implemented in daemon",
            extra={"data": {"account_id": account.id, "broker": account.broker}},
        )
        return None
    adapter = adapter_factory(
        account,
        env_values=env_values,
        accounts_env_path=accounts_env_path,
    )
    if adapter is not None:
        adapter.reports_late_pending_fills = True
    return adapter


async def _run_adapter(account_id: str, adapter: BaseLiveAdapter) -> None:
    logger.info(
        "Starting adapter execution listener",
        extra={
            "data": {
                "account_id": account_id,
                "adapter": type(adapter).__name__,
            }
        },
    )
    await adapter.listen_executions()


async def _disconnect_inactive_adapters(
    active_adapters: dict[str, BaseLiveAdapter],
    active_account_ids: set[str],
) -> None:
    inactive_account_ids = sorted(set(active_adapters) - set(active_account_ids))
    for account_id in inactive_account_ids:
        adapter = active_adapters.pop(account_id, None)
        if adapter is None:
            continue
        await disconnect_adapter(
            adapter,
            account_id=account_id,
            reason="inactive_deployment",
        )
        _clear_ctrader_blocked_state(account_id)
        logger.info(
            "Stopped adapter for inactive account",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                }
            },
        )


def _log_terminal_balance_auth_failure(
    account_id: str,
    adapter: BaseLiveAdapter,
    exc: BaseException,
) -> None:
    logger.warning(
        _ACCOUNT_NOT_AUTHORIZED_LOG,
        account_id,
        extra={
            "data": {
                "account_id": account_id,
                "adapter": type(adapter).__name__,
                "error": str(exc),
            }
        },
    )


async def _handle_terminal_balance_error(
    adapters: dict[str, BaseLiveAdapter],
    account_id: str,
    adapter: BaseLiveAdapter,
    exc: BaseException,
) -> None:
    _block_ctrader_account(account_id, exc)
    adapters.pop(account_id, None)
    forget_pnl_unmeasurable_page_gaps(account_id)
    _log_terminal_balance_auth_failure(account_id, adapter, exc)
    await disconnect_adapter(
        adapter,
        account_id=account_id,
        reason="terminal_auth_failure",
    )


async def _poll_adapter_balance(
    adapters: dict[str, BaseLiveAdapter],
    account_id: str,
    adapter: BaseLiveAdapter,
    snapshot_time: datetime,
    current_deployments: Callable[[], list[LiveDeploymentConfig]] | None = None,
) -> None:
    try:
        balance, equity = await adapter.get_balance()
        if current_runtime().note_ctrader_session_ok(account_id):
            logger.info(
                _ACCOUNT_AUTH_OUTAGE_OVER_LOG,
                extra={"data": {"account_id": account_id}},
            )
        record = LiveBalanceRecord(
            account_id=account_id,
            timestamp=snapshot_time,
            balance=float(balance),
            equity=float(equity),
        )
        await asyncio.to_thread(save_live_balance, record)
        # Loss circuit breaker (#301): advance the account and deployment
        # scopes with the equity just read, so a breach latches and alerts on
        # the poll even when no entry signal arrives. Deployment scopes need
        # each deployment's own trading P&L (account equity minus the OTHER
        # deployments' P&L); ``None`` skips them this round while the account
        # scope still observes, and the entry gate fails closed on what it
        # cannot measure. Off the event loop - it is several SQLite
        # round-trips per scope plus broker quote/pip calls. A failure is
        # logged and never reaches the poll's balance handling.
        deployments = current_deployments() if current_deployments is not None else ()
        # The breaker observes equity-with-unrealized-P&L through the adapter's
        # separate equity path (``get_equity``), NOT the balance snapshot's
        # equity slot: on cTrader that slot is realized balance by design
        # (#267 - sizing stays on balance). The base ``get_equity`` falls back
        # to the tuple's equity slot, so an adapter that cannot split the two
        # still reports the same figure the snapshot did. A failed equity read
        # is logged distinctly here and skips only the breaker observation -
        # the entry gate re-checks and fails closed.
        try:
            breaker_equity = float(await adapter.get_equity())
        except Exception as exc:  # except-kind: loop-survival
            logger.warning(
                "Loss breaker equity read failed; skipping breaker observation "
                "this poll (the entry gate still fails closed)",
                extra={
                    "data": {
                        "account_id": account_id,
                        "adapter": type(adapter).__name__,
                        "error": str(exc),
                    }
                },
            )
            breaker_equity = None
        if breaker_equity is not None:
            # The ACCOUNT scope is observed FIRST, before the deployment-P&L
            # computation: on cTrader that marking can take seconds per open
            # symbol inside the poll timeout, and observing it only afterwards
            # would let a slow P&L starve the between-entries alert entirely.
            # The second call below re-observes the same account equity
            # (idempotent) and adds the deployment scopes.
            await asyncio.to_thread(
                observe_account_loss_breaker_equity,
                account_id,
                breaker_equity,
                now=snapshot_time,
            )
            # #663: the poll refuses no entry, so a transient quote gap
            # pages only once it survives the next poll.
            deployment_pnls = await account_deployment_trading_pnls(
                adapter, account_id, page_grace=True
            )
            await asyncio.to_thread(
                observe_account_loss_breaker_equity,
                account_id,
                breaker_equity,
                now=snapshot_time,
                deployments=deployments,
                deployment_pnls=deployment_pnls,
            )
            await _cancel_pending_entries_for_tripped_loss_breakers(
                account_id, adapter, deployments
            )
        logger.debug(
            "Saved live balance snapshot",
            extra={
                "data": {
                    "account_id": account_id,
                    "balance": float(balance),
                    "equity": float(equity),
                    "snapshot_time": snapshot_time.isoformat(),
                }
            },
        )
    except asyncio.CancelledError:
        raise
    except CTraderAuthTerminalError as exc:
        await _handle_terminal_balance_error(adapters, account_id, adapter, exc)
    except Exception as exc:  # except-kind: loop-survival
        if _is_ctrader_pending_deferred_error(exc):
            logger.debug(
                "Skipping cTrader balance snapshot while request is pending",
                extra={
                    "data": {
                        "account_id": account_id,
                        "adapter": type(adapter).__name__,
                        "error": str(exc),
                    }
                },
            )
            return
        if _is_terminal_ctrader_runtime_error(exc):
            await _handle_terminal_balance_error(adapters, account_id, adapter, exc)
            return
        logger.warning(
            "Live balance polling failed",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                    "error": str(exc),
                }
            },
        )


async def _breached_loss_breaker_scopes(account_id: str) -> set[str] | None:
    """Scopes of ``account_id`` with a latched daily or drawdown breach.

    ``None`` when the state cannot be read — callers must not guess.
    """
    try:
        states = await asyncio.to_thread(list_live_loss_breaker_states, account_id)
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Loss breaker states are unreadable; pending entries of a "
            "possibly tripped scope cannot be retired this poll",
            extra={"data": {"account_id": account_id, "error": str(exc)}},
        )
        return None
    return {
        str(record.scope)
        for record in states
        if record.daily_breached or record.drawdown_breached
    }


def _loss_breaker_tripped_deployments(
    deployments: Iterable[LiveDeploymentConfig],
    account_id: str,
    breached: set[str],
) -> list[LiveDeploymentConfig]:
    """Deployments on ``account_id`` whose account or deployment scope breached."""
    account_scope = account_loss_breaker_scope(account_id)
    return [
        deployment
        for deployment in deployments
        if str(getattr(deployment, "account_id", "") or "") == account_id
        and (
            account_scope in breached
            or deployment_loss_breaker_scope(str(deployment.id)) in breached
        )
    ]


async def _cancel_pending_entries_for_one_deployment(
    account_id: str,
    adapter: BaseLiveAdapter,
    deployment_id: str,
    working: set[str] | None,
) -> tuple[bool, bool]:
    """Cancel one tripped deployment's resting pendings.

    Returns ``(attempted, clean)`` like ``sweep_pending_entry_cancels``: the
    caller's summary must not claim a retirement a failed group left due.
    """
    try:
        orders = await asyncio.to_thread(
            list_live_deployment_pending_entry_orders, deployment_id
        )
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Pending entries of a loss-breaker-tripped deployment cannot "
            "be listed; they may still rest at the broker",
            extra={
                "data": {
                    "account_id": account_id,
                    "deployment_id": deployment_id,
                    "error": str(exc),
                }
            },
        )
        return False, False
    by_symbol = pending_cancel_targets_by_symbol(orders, working)
    return await sweep_pending_entry_cancels(
        account_id, adapter, by_symbol, deployment_id=deployment_id
    )


async def _cancel_pending_entries_for_tripped_loss_breakers(
    account_id: str,
    adapter: BaseLiveAdapter,
    deployments: Iterable[LiveDeploymentConfig],
) -> None:
    """Cancel resting pending entries of deployments whose breaker tripped (#527).

    Review decision (b): entries are already refused while a loss-breaker
    scope is breached, but a pending entry resting from *before* the breach
    would keep live exposure the breaker exists to stop. An entry already past
    its gate when the breaker trips is refused by the latch read directly
    before ``adapter.submit_order``
    (``loss_breaker.refuse_entry_if_loss_breaker_latched``, #605); one whose
    broker request was already under way is retired by the next poll, since
    this sweep runs on every poll while the breach lasts. The account scope
    covers every deployment on the account; a deployment scope covers only
    its own. Best-effort like the runner's expiry sweep: an unreadable
    ledger or a failed cancel is logged and retried on the next poll.

    Each deployment's cancel is a broker mutation, so it runs under
    ``_broker_mutation`` per deployment - the same ledger registration the
    kill-switch sweep takes: the drain waits for a cancel already at the
    broker, and once shutdown was requested the gate refuses a new one. A
    refused cancel reports nothing retired; the refs keep resting at the
    broker until the next start.
    """
    breached = await _breached_loss_breaker_scopes(account_id)
    if not breached:
        return
    affected = _loss_breaker_tripped_deployments(deployments, account_id, breached)
    if not affected:
        return
    try:
        working = {
            str(order_id) for order_id in await adapter.working_order_ids()
        }
    except Exception:  # except-kind: money-decision
        working = None
    cancelled_any = False
    all_clean = True
    for deployment in affected:
        async with _broker_mutation() as may_cancel:
            if not may_cancel:
                logger.warning(
                    "Loss breaker tripped: pending-entry cancel skipped; "
                    "shutdown was requested; the refs keep resting until "
                    "the next start",
                    extra={
                        "data": {
                            "account_id": account_id,
                            "deployment_id": str(deployment.id),
                            "breached_scopes": sorted(breached),
                        }
                    },
                )
                all_clean = False
                continue
            attempted, clean = await _cancel_pending_entries_for_one_deployment(
                account_id, adapter, str(deployment.id), working
            )
        cancelled_any |= attempted
        all_clean &= clean
    if cancelled_any and all_clean:
        logger.warning(
            "Loss breaker tripped: resting pending entries cancelled",
            extra={
                "data": {
                    "account_id": account_id,
                    "breached_scopes": sorted(breached),
                    "deployments": [str(d.id) for d in affected],
                }
            },
        )
    elif cancelled_any:
        logger.warning(
            "Loss breaker tripped: pending-entry cancellation incomplete; "
            "the sweep retries on the next poll",
            extra={
                "data": {
                    "account_id": account_id,
                    "breached_scopes": sorted(breached),
                    "deployments": [str(d.id) for d in affected],
                }
            },
        )


#: Per-account balance timeout (B2): one hung broker must not stall the tick.
BALANCE_POLL_TIMEOUT_SECONDS = 30.0


async def _poll_balances(
    adapters: dict[str, BaseLiveAdapter],
    *,
    interval_seconds: int = BALANCE_POLL_INTERVAL_SECONDS,
    current_deployments: Callable[[], list[LiveDeploymentConfig]] | None = None,
) -> None:
    while True:
        snapshot_time = datetime.now(timezone.utc)
        logger.debug(
            "Polling balances for adapters",
            extra={"data": {"adapter_count": len(adapters)}},
        )
        # B2: fan out with gather (per-account timestamp preserved) instead
        # of sequential awaits — one slow broker no longer blocks all
        # accounts. return_exceptions keeps one failure from killing the tick.
        ready = [
            (account_id, adapter)
            for account_id, adapter in list(adapters.items())
            if _adapter_is_ready(adapter)
        ]

        async def _poll_one(account_id: str, adapter: BaseLiveAdapter) -> None:
            try:
                await asyncio.wait_for(
                    _poll_adapter_balance(
                        adapters,
                        account_id,
                        adapter,
                        snapshot_time,  # noqa: B023 - _poll_one is gathered and awaited within this loop iteration
                        current_deployments=current_deployments,
                    ),
                    timeout=BALANCE_POLL_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Live balance polling timed out",
                    extra={
                        "data": {
                            "account_id": account_id,
                            "adapter": type(adapter).__name__,
                            "timeout_seconds": BALANCE_POLL_TIMEOUT_SECONDS,
                        }
                    },
                )

        await asyncio.gather(
            *(_poll_one(account_id, adapter) for account_id, adapter in ready),
            return_exceptions=True,
        )
        await asyncio.sleep(interval_seconds)


#: How often unknown commissions are backfilled (#124). Alpaca posts crypto fees once a day, so an
#: hourly pass prices a posted day within the hour and costs a handful of REST calls.
COMMISSION_BACKFILL_INTERVAL_SECONDS = 3600
#: One hung broker must not stall the pass for the others.
COMMISSION_BACKFILL_TIMEOUT_SECONDS = 120.0


async def _backfill_commissions_once(adapters: dict[str, BaseLiveAdapter]) -> None:
    """Run every ready adapter's commission backfill once; a failure is logged, never raised."""
    ready = [
        (account_id, adapter)
        for account_id, adapter in list(adapters.items())
        if _adapter_is_ready(adapter)
    ]

    async def _backfill_one(account_id: str, adapter: BaseLiveAdapter) -> None:
        try:
            updated = await asyncio.wait_for(
                adapter.backfill_commissions(), timeout=COMMISSION_BACKFILL_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Commission backfill failed; commissions stay unknown until the next pass",
                extra={
                    "data": {
                        "account_id": account_id,
                        "adapter": type(adapter).__name__,
                        "error": str(exc) or type(exc).__name__,
                    }
                },
            )
            return
        if updated:
            logger.info(
                "Backfilled commissions",
                extra={"data": {"account_id": account_id, "executions": updated}},
            )

    await asyncio.gather(*(_backfill_one(account_id, adapter) for account_id, adapter in ready))


async def _backfill_commissions_loop(
    adapters: dict[str, BaseLiveAdapter],
    *,
    interval_seconds: int = COMMISSION_BACKFILL_INTERVAL_SECONDS,
) -> None:
    while True:
        await _backfill_commissions_once(adapters)
        await asyncio.sleep(interval_seconds)


def _deployment_task_name(account_id: str, kind: str) -> str:
    return f"deployment-{kind}-{account_id}"


def _cleanup_finished_listener_tasks(active_tasks: dict[str, asyncio.Task[None]]) -> None:
    for account_id, task in list(active_tasks.items()):
        if not task.done():
            continue
        active_tasks.pop(account_id, None)
        if task.cancelled():
            continue
        exception = task.exception()
        if exception is not None:
            logger.warning(
                "Deployment listener task finished with error",
                extra={"data": {"account_id": account_id, "error": str(exception)}},
            )


def _cancel_inactive_tasks(
    active_tasks: dict[str, asyncio.Task[None]], active_account_ids: set[str]
) -> None:
    for account_id in list(active_tasks.keys()):
        if account_id in active_account_ids:
            continue
        task = active_tasks.pop(account_id, None)
        if task is None or task.done():
            continue
        task.cancel()
        logger.info(
            "Stopped adapter execution listener",
            extra={"data": {"account_id": account_id, "status": "inactive"}},
        )


def _start_missing_tasks(
    adapters: dict[str, BaseLiveAdapter],
    active_tasks: dict[str, asyncio.Task[None]],
    active_account_ids: set[str],
) -> None:
    for account_id in sorted(active_account_ids):
        if account_id in current_runtime().ctrader_auth_blocked_accounts:
            continue
        running_task = active_tasks.get(account_id)
        if running_task is not None and not running_task.done():
            continue
        adapter = adapters.get(account_id)
        if adapter is None:
            logger.info(
                "Active deployment has no adapter yet; waiting for next adapter-connect retry",
                extra={"data": {"account_id": account_id}},
            )
            continue
        if not _adapter_is_ready(adapter):
            logger.info(
                "Adapter not connected yet; waiting for next adapter-connect retry",
                extra={
                    "data": {
                        "account_id": account_id,
                        "adapter": type(adapter).__name__,
                    }
                },
            )
            continue
        task = asyncio.create_task(
            _run_adapter(account_id, adapter),
            name=_deployment_task_name(account_id, "listener"),
        )
        active_tasks[account_id] = task
        logger.info(
            "Started adapter execution listener",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                }
            },
        )


# #242: the status/source vocabulary is shared with both preflights (they must
# never disagree about what "ACTIVE" and "tradeable" mean). Kept under the name
# every call site in this module already uses.
_normalize_deployment_status = normalize_deployment_status


def _log_deployment_status_observations(
    deployments: list[LiveDeploymentConfig], previous_statuses: dict[str, str]
) -> None:
    current_statuses: dict[str, str] = {}
    paused_deployments: list[str] = []
    stopped_deployments: list[str] = []
    for deployment in deployments:
        deployment_id = str(deployment.id)
        status = _normalize_deployment_status(deployment.status)
        current_statuses[deployment_id] = status
        previous_status = previous_statuses.get(deployment_id)
        if previous_status != status:
            logger.info(
                "Observed deployment status transition",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "account_id": deployment.account_id,
                        "strategy_name": deployment.strategy_name,
                        "previous_status": previous_status,
                        "status": status,
                    }
                },
            )
        if status == "PAUSED":
            paused_deployments.append(deployment_id)
        elif status == "STOPPED":
            stopped_deployments.append(deployment_id)
        elif status == "UNKNOWN":
            logger.warning(
                "Observed deployment with unknown status",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "account_id": deployment.account_id,
                        "strategy_name": deployment.strategy_name,
                        "status": deployment.status,
                    }
                },
            )

    removed_deployment_ids = sorted(set(previous_statuses) - set(current_statuses))
    for deployment_id in removed_deployment_ids:
        logger.info(
            "Live deployment removed from DB state",
            extra={"data": {"deployment_id": deployment_id}},
        )
    previous_statuses.clear()
    previous_statuses.update(current_statuses)

    if paused_deployments or stopped_deployments:
        logger.debug(
            "Observed non-active deployments",
            extra={
                "data": {
                    "paused_deployment_ids": sorted(paused_deployments),
                    "stopped_deployment_ids": sorted(stopped_deployments),
                }
            },
        )


#: Halt modes that can only be enforced through an adapter (see
#: :func:`_accounts_needing_halt_enforcement`).
_HALT_MODES_NEEDING_AN_ADAPTER = frozenset(
    {KillSwitchMode.ORDERS, KillSwitchMode.FLATTEN}
)


def _accounts_needing_halt_enforcement(
    halt_state: KillSwitchState,
    deployments: list[LiveDeploymentConfig],
    registered_account_ids: Iterable[str] = (),
) -> set[str]:
    """Accounts whose halt needs a connected adapter to be enforced.

    The mirror image of :func:`_account_ids_needing_stopped_enforcement`. A mode
    that has to touch the broker (``orders``, ``flatten``) can only run through an
    adapter, and an account whose deployments are all PAUSED or STOPPED is
    otherwise never connected - so its halt would be reported as unenforceable on
    every tick while its positions stayed open, which is the STOPPED machinery's
    own lesson.

    Registered accounts are candidates as well as deployed ones, so a halt on (or
    a global halt over) an account with no deployment row is still enforced
    rather than silently skipped: the account is registered, the operator halted
    it, and their broker-side position is the thing being halted.

    Retention is never permission: the accounts returned here are added to the
    retained set so an adapter exists for the sweep, and only the runnable set
    gets listener tasks, so this cannot make an account tradeable. An unreadable
    halt state answers ``entries`` - which needs no adapter - so a broken read
    connects nothing extra and still refuses every entry.
    """
    candidates = {deployment.account_id for deployment in deployments} | {
        str(account_id) for account_id in registered_account_ids
    }
    return {
        account_id
        for account_id in candidates
        if halt_state.mode_for_account(account_id) in _HALT_MODES_NEEDING_AN_ADAPTER
    }


def _account_ids_needing_stopped_enforcement(
    deployments: list[LiveDeploymentConfig],
    already_enforced: set[str],
) -> set[str]:
    """Accounts holding a STOPPED deployment whose cancel/flatten is still due.

    These accounts need a connected adapter because the adapter is what performs
    the sweep. Connecting only runnable accounts meant an account whose
    deployments were all STOPPED never got one, so the stop was retried forever
    and never actually enforced.

    Returns account ids only; whether they may *trade* is decided separately
    from the runnable set, so connecting for enforcement never grants trading
    permission.
    """
    return {
        deployment.account_id
        for deployment in deployments
        if _normalize_deployment_status(deployment.status) == "STOPPED"
        # The persisted stamp is authoritative: a deployment resumed and re-stopped
        # between ticks has no stamp (the resume cleared it) while this process's
        # ledger can still list it, and trusting the ledger alone would leave its
        # account without an adapter, so the stop would never be enforced.
        and (
            deployment.stopped_enforced_at is None
            or str(deployment.id) not in already_enforced
        )
    }


def _stopped_enforcement_refusal(
    account_lookup: Mapping[str, LiveAccountConfig] | None,
    account_id: str,
) -> str | None:
    """Why this account can never get an adapter, or None when it can."""
    if account_lookup is None:
        return None
    account = account_lookup.get(account_id)
    if account is None:
        return "account is not in the database"
    return None


async def _enforce_stopped_deployments(
    deployments: list[LiveDeploymentConfig],
    active_adapters: dict[str, BaseLiveAdapter],
    *,
    already_enforced: set[str],
    account_lookup: Mapping[str, LiveAccountConfig] | None = None,
) -> None:
    """Make STOPPED mean what an operator expects: nothing open, nothing resting.

    For each STOPPED deployment: cancel working orders (leaving attached SL/TP
    alone), flatten positions, then sweep protections orphaned by the flatten.
    Enforced once per transition, not every tick, so a persistently stopped
    deployment does not spam the broker.

    A deployment is recorded as enforced **only when every sweep reports
    ``ControlOutcome.complete``**. `completed > 0` is not success: it is equally
    true of a sweep that closed one of three positions, and recording that as
    stopped is how open exposure survives behind a dashboard that says
    "stopped". A partial sweep is logged with its outstanding items and retried
    on the next tick. The orphaned-protection sweep counts too: a stop that
    outlived its position can still trigger and open a new one.

    The cancel is the one sweep that does not gate the next step: a surviving
    order - or a cancel call that failed outright - still lets the flatten run,
    because leaving positions open is worse than leaving an order resting. It
    does gate the stamp.

    The whole enforcement runs under one ``_broker_mutation`` registration, so
    a signal that lands between its broker calls does not drop the ones that
    follow: the drain waits for the rest (a cancel without the flatten leaves
    the positions open with nothing resting, and a flatten without the orphaned-
    protection sweep leaves detached stops resting, where a triggered stop with
    nothing to sell opens a short). A signal that lands before the enforcement
    starts refuses all of it, and the next tick or daemon start retries.

    The stamp is also withheld while the cancel sweep reports ids still in the
    broker's ``pending_cancel`` state (``ControlOutcome.pending_cancel``): such an
    order can still fill in a cancel/fill race, so the pass logs a WARNING naming
    them and retries, escalating to ERROR after
    ``PENDING_CANCEL_ESCALATION_PASSES`` consecutive passes. A fill is flattened
    by the next pass before the stamp. cTrader never reports any, so it is unchanged.
    """
    stopped = [
        deployment
        for deployment in deployments
        if _normalize_deployment_status(deployment.status) == "STOPPED"
    ]
    stopped_ids = {str(deployment.id) for deployment in stopped}
    # Forget deployments that are no longer stopped, so a later STOPPED
    # transition enforces again instead of being skipped as "already done".
    left_stopped = {
        deployment_id
        for deployment_id in already_enforced
        if deployment_id not in stopped_ids
    }
    already_enforced.difference_update(left_stopped)
    # The pending_cancel escalation count belongs to one STOPPED episode. Drop it for
    # any deployment that is no longer STOPPED or was deleted - including one that
    # never got stamped, which the ledger above does not track - so the count cannot
    # grow without bound or carry over into a later STOPPED episode.
    current_runtime().drop_pending_cancel_passes_except(stopped_ids)
    current_runtime().drop_shared_account_stop_refusals_except(stopped_ids)
    current_runtime().drop_scoped_stop_blocked_except(stopped_ids)
    # The persisted stamp is authoritative, not this process's ledger: a deployment
    # that was resumed and stopped again between two ticks was never observed
    # leaving STOPPED, so the ledger still lists it while its stamp (cleared by the
    # resume, transactionally) is gone and its positions are open again.
    already_enforced.difference_update(
        {
            str(deployment.id)
            for deployment in stopped
            if deployment.stopped_enforced_at is None
        }
    )
    for deployment_id in sorted(left_stopped):
        try:
            await asyncio.to_thread(
                clear_live_deployment_stopped_enforced, deployment_id
            )
        except Exception as exc:  # pragma: no cover - defensive  # except-kind: money-decision
            logger.warning(
                "Could not clear a stale STOPPED enforcement stamp",
                extra={"data": {"deployment_id": deployment_id, "error": repr(exc)}},
            )

    for deployment in stopped:
        deployment_id = str(deployment.id)
        if deployment.stopped_enforced_at is not None:
            already_enforced.add(deployment_id)
            continue

        adapter = active_adapters.get(deployment.account_id)
        if adapter is None:
            block_reason = _stopped_enforcement_refusal(
                account_lookup, deployment.account_id
            )
            if block_reason is not None:
                logger.error(
                    "Stopped deployment's account can never get an adapter, so the "
                    "cancel/flatten can never run; flatten it at the broker by hand. "
                    "Reason: %s",
                    block_reason,
                    extra={
                        "data": {
                            "deployment_id": deployment_id,
                            "account_id": deployment.account_id,
                        }
                    },
                )
            else:
                logger.info(
                    "Stopped deployment has no active adapter yet; will retry cancel/flatten",
                    extra={
                        "data": {
                            "deployment_id": deployment_id,
                            "account_id": deployment.account_id,
                        }
                    },
                )
            continue

        async with _broker_mutation() as may_enforce:
            if not may_enforce:
                logger.warning(
                    "Skipping the STOPPED enforcement sweep: the daemon is "
                    "shutting down; the deployment stays unenforced and the "
                    "cancel/flatten is retried",
                    extra={
                        "data": {
                            "deployment_id": deployment_id,
                            "account_id": deployment.account_id,
                        }
                    },
                )
                continue
            try:
                async with _account_order_placement(deployment.account_id):
                    enforced = await _enforce_stopped_deployment_by_path(
                        deployment, adapter
                    )
            except AccountOrderLockTimeoutError as exc:
                logger.error(
                    "STOPPED enforcement refused: the account's order-placement "
                    "lock could not be acquired in time; the deployment stays "
                    "unenforced and the cancel/flatten is retried",
                    extra={
                        "data": {
                            "deployment_id": deployment_id,
                            "account_id": deployment.account_id,
                            "reason": str(exc),
                        }
                    },
                )
                continue
            if not enforced:
                continue
            already_enforced.add(deployment_id)


async def _enforce_stopped_deployment_by_path(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
) -> bool:
    """Run the STOPPED sweep this deployment's account situation allows.

    Three sweeps, and the caller holding the account order-placement lock and
    one broker mutation around this whole call is what makes the choice here:
    the account's deployment rows are re-read from the database rather than
    taken from this tick's list, because that list is stale by the whole tick
    and a sibling resumed through the control plane's status write is still
    ``STOPPED`` in it. Reading the sweep's scope from a stale snapshot is what
    would let the account-wide cancel/flatten run on an account a sibling is
    actively trading, or let a live sibling's symbol read as "exclusive".

    - ``scoped`` - a proven-hedged account whose adapter can name this
      deployment's own orders and positions, so the sweep is scoped by
      signal ownership (#573);
    - ``netted`` - a proven-netted account, or an adapter that exposes no
      account type (Alpaca), where per-position ownership is unknowable and
      the sweep is scoped by symbol instead (#590); any other type,
      unreadable or ``spread_betting`` included, refuses;
    - neither - a deployment that shares its account with nothing that could
      still hold a position, where the account-wide cancel/flatten touches no
      other book.

    An ``if`` chain rather than a nested conditional: the three sweeps
    differ in which of a sibling's orders they are allowed to name, and a
    reviewer of this money-path decision should read it as a list instead
    of unpacking a conditional expression.
    """
    stop = await _stopped_shared_account_stop(deployment, adapter)
    if stop.refusal_reason is not None:
        _log_shared_account_stop_refusal(deployment, stop.refusal_reason)
        return False
    if stop.scoped:
        return await _enforce_one_stopped_deployment_scoped(deployment, adapter)
    if stop.netted:
        return await _enforce_one_stopped_deployment_netted(
            deployment, adapter, stop.siblings
        )
    return await _enforce_one_stopped_deployment(deployment, adapter)


@dataclasses.dataclass(frozen=True)
class _SharedAccountStop:
    """Which STOPPED sweep an account's situation allows, and why not.

    ``scoped`` - the account is proven hedged and its adapter can name this
    deployment's own orders and positions. ``netted`` - it cannot, so the
    sweep is scoped by symbol and needs the sibling rows ``siblings`` carries.
    Both false and ``refusal_reason`` set - the account is shared and nothing
    can name what belongs to this deployment, so nothing runs at all.
    """

    scoped: bool = False
    netted: bool = False
    siblings: Sequence[LiveDeploymentConfig] = ()
    refusal_reason: str | None = None


async def _stopped_shared_account_stop(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
) -> _SharedAccountStop:
    """What a stopped deployment's account situation allows it to run.

    cancel/flatten on the whole broker account must not close a sibling
    deployment's positions, so the account's own deployment rows are read
    here - fresh, because a snapshot this tick read can be older than a
    status write the control plane made meanwhile. "Could still hold a
    position" is every status but STOPPED: ACTIVE and PAUSED hold or can open
    positions, and an UNKNOWN status - a stored row this daemon cannot read -
    cannot be proven terminal, so it counts too (fail closed). Only a
    deployment that is itself being stopped contributes no symbols. A read
    that raises - sqlite busy, a stored row that cannot be validated - is
    the same fail-closed answer for this deployment, returned as a refusal
    rather than raised: an exception here would leave
    ``_enforce_stopped_deployments`` and skip the kill switch and the
    remaining STOPPED deployments for the tick.

    A hedging-capable adapter takes the netted sweep only on a *proven*
    ``"netted"`` read: the account type is the only proof of
    per-position ownership, and the netted sweep cannot honour it on a
    ``spread_betting`` or unreadable account - ``flatten_symbols`` closes
    EVERY position on an exclusive symbol, a sibling's or a manual one
    included. An adapter whose broker exposes no account type at all is not
    this case: Alpaca holds one net position per symbol, so there is no
    second position to close by mistake.
    """
    try:
        account_rows = await asyncio.to_thread(
            list_live_deployments_for_account, str(deployment.account_id)
        )
    except Exception as exc:  # except-kind: money-decision
        # Fail closed for this deployment only: without the account's rows
        # nothing can be proven exclusive, so the sweep refuses - but the
        # error must not escape into the tick's loop-survival catch, where
        # it would skip the kill switch and every later STOPPED deployment.
        return _SharedAccountStop(
            refusal_reason=f"account deployment rows unreadable: {exc!r}"
        )
    siblings = [
        row
        for row in account_rows
        if str(row.id) != str(deployment.id)
        and _normalize_deployment_status(row.status) != "STOPPED"
    ]
    if not siblings:
        # Nothing else on this account could still hold a position.
        return _SharedAccountStop()
    account_type = await _adapter_account_type(adapter)
    if account_type == "hedged":
        supported, reason = _stopped_scoped_capability_supported(adapter)
        if supported:
            return _SharedAccountStop(scoped=True)
        return _SharedAccountStop(refusal_reason=reason)
    if adapter_implements(adapter, BaseLiveAdapter.account_type):
        # "Not proven hedged" is not "proven netted": only an explicit
        # ``"netted"`` read takes the symbol-scoped sweep. A
        # ``spread_betting`` account - or one whose type could not be read,
        # which the adapter negatively caches for 60 s after a broker
        # outage - gets the same refusal, because the netted sweep closes
        # every position on an exclusive symbol and cannot honour the
        # ownership the account type would have proven.
        if account_type != "netted":
            return _SharedAccountStop(
                refusal_reason=(
                    f"account type {account_type!r} is not proven netted, "
                    "so per-position ownership cannot be honoured"
                )
            )
    if adapter_implements(adapter, BaseLiveAdapter.flatten_symbols):
        return _SharedAccountStop(netted=True, siblings=siblings)
    return _SharedAccountStop(refusal_reason="adapter cannot flatten_symbols")


def _log_shared_account_stop_refusal(
    deployment: LiveDeploymentConfig,
    refusal_reason: str,
) -> None:
    """Refuse a shared account that cannot name this deployment's orders: ERROR
    once, WARNING per pass.

    The ``shared_account_stop_refusals`` ledger gates the ERROR to one per
    STOPPED episode and every later pass logs a WARNING with the same
    payload, because a refused stop leaves this deployment's own orders and
    positions live - loud every tick, ERROR once per episode, the same
    cadence the scoped blockers use.
    """
    runtime = current_runtime()
    deployment_id = str(deployment.id)
    refusal_key = (deployment_id, str(deployment.account_id))
    data = {
        "alert": "stopped_shared_account_refused",
        "deployment_id": deployment_id,
        "account_id": deployment.account_id,
        "reason": refusal_reason,
    }
    if refusal_key not in runtime.shared_account_stop_refusals:
        runtime.shared_account_stop_refusals.add(refusal_key)
        logger.error(
            "STOPPED deployment %s shares account %s with a deployment that is "
            "still trading (ACTIVE, PAUSED or an unreadable status), and the "
            "account cannot prove per-position ownership (%s); refusing the "
            "account-wide cancel/flatten so the sibling's orders and positions "
            "stay untouched. The deployment stays unenforced and is retried "
            "each tick",
            deployment_id,
            deployment.account_id,
            refusal_reason,
            extra={"data": data},
        )
        return
    logger.warning(
        "STOPPED deployment %s still unenforced: shared account %s cannot "
        "prove per-position ownership (%s); refusing the account-wide "
        "cancel/flatten",
        deployment_id,
        deployment.account_id,
        refusal_reason,
        extra={"data": data},
    )


async def _enforce_one_stopped_deployment(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
) -> bool:
    """Cancel, flatten and sweep one STOPPED deployment, then record it.

    The caller holds one ``_broker_mutation`` registration across the whole
    enforcement, so it runs as a unit: a signal that lands between the broker
    calls may not drop the rest. A cancel without the flatten leaves the
    positions open with nothing resting, and a flatten without the orphaned-
    protection sweep leaves the protections it detached resting, where a
    triggered stop with nothing to sell opens a short.

    Returns ``True`` only when the deployment was stamped as enforced; every
    other outcome leaves it unenforced for the next pass to retry.
    """
    deployment_id = str(deployment.id)
    cancel_error: Exception | None = None
    try:
        cancelled = (
            await adapter.cancel_open_orders()
            if adapter.supports_cancel_orders
            else None
        )
    except NotImplementedError:
        cancelled = None
    except Exception as exc:  # except-kind: money-decision
        # Still flatten. The cancel failing says nothing about whether the
        # positions can be closed - the Alpaca flatten cancels its own
        # per-symbol orders - and leaving exposure open to protect a
        # cosmetic ordering rule is the wrong trade.
        cancelled = None
        cancel_error = exc
        logger.error(
            "Failed to cancel open orders for stopped deployment; flattening "
            "anyway",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                    "error": repr(exc),
                }
            },
        )

    # A partial cancel must not stop the flatten: closing the positions is
    # the money-safety action, and the remaining order is retried on the
    # next tick. It does, however, prevent the enforced stamp - the account
    # may still have something resting.
    cancel_ok = cancelled is not None and cancelled.complete
    if cancel_error is not None:
        pass  # already logged above
    elif cancelled is None:
        logger.error(
            "Adapter cannot cancel orders; flattening anyway and keeping the "
            "deployment unenforced",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "adapter": type(adapter).__name__,
                }
            },
        )
    elif not cancel_ok:
        logger.error(
            "Order cancel was incomplete for stopped deployment; flattening "
            "anyway and retrying the cancel: %s",
            cancelled.describe(),
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                }
            },
        )

    try:
        flattened = (
            await adapter.close_all_positions() if adapter.supports_flatten else None
        )
    except NotImplementedError:
        flattened = None
    except Exception as exc:  # except-kind: money-decision
        logger.error(
            "Failed to flatten positions for stopped deployment",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                    "error": repr(exc),
                }
            },
        )
        return False

    if flattened is None:
        logger.error(
            "Adapter cannot flatten positions; stopped deployment is NOT flat",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "adapter": type(adapter).__name__,
                }
            },
        )
        return False
    if not flattened.complete:
        logger.error(
            "Flatten was incomplete for stopped deployment; keeping it "
            "unenforced and retrying: %s",
            flattened.describe(),
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                }
            },
        )
        return False

    return await _sweep_orphans_and_stamp(
        deployment,
        adapter,
        cancelled=cancelled,
        flattened=flattened,
        cancel_error=cancel_error,
    )


def _merge_control_outcomes(outcomes: Iterable[ControlOutcome]) -> ControlOutcome:
    """Fold per-symbol sweep outcomes into the one outcome the stamp reads.

    Every non-``completed`` field is folded by name so a future
    ``ControlOutcome`` bucket cannot be silently dropped from the merged
    outcome the stamp gate reads.
    """
    outcomes = list(outcomes)
    for outcome in outcomes:
        if type(outcome) is not ControlOutcome:
            # A subclass bucket would be silently dropped by the fold below;
            # the stamp gate must never read a partial merge.
            raise TypeError(
                f"_merge_control_outcomes expects ControlOutcome, got {type(outcome).__name__}"
            )
    buckets: dict[str, list[str]] = {}
    for outcome in outcomes:
        for field in dataclasses.fields(ControlOutcome):
            if field.name == "completed":
                continue
            buckets.setdefault(field.name, []).extend(getattr(outcome, field.name))
    return ControlOutcome(
        completed=sum(outcome.completed for outcome in outcomes),
        **{
            name: tuple(dict.fromkeys(items))
            for name, items in buckets.items()
        },
    )


def _stopped_scoped_capability_supported(
    adapter: BaseLiveAdapter,
) -> tuple[bool, str]:
    """Whether a hedged shared-account STOPPED sweep can name this deployment.

    The caller has already proven ``account_type() == "hedged"``; this checks
    the adapter can name this deployment's own orders and positions:
    ``cancel_orders``, ``resolve_owned_positions`` and ``close_positions``.
    Returns ``(supported, reason)``; the reason names why not, for the
    once-per-episode refusal log.
    """
    missing = [
        member.__name__
        for member in (
            BaseLiveAdapter.cancel_orders,
            BaseLiveAdapter.resolve_owned_positions,
            BaseLiveAdapter.close_positions,
        )
        if not adapter_implements(adapter, member)
    ]
    if missing:
        return False, f"adapter cannot {'/'.join(missing)}"
    return True, ""


@dataclasses.dataclass(frozen=True)
class _NettedStopPlan:
    """The symbol split for a netted shared-account STOPPED sweep.

    ``exclusive_symbols`` - every symbol the stopped deployment signalled
    that no other trading deployment on the account also trades: these are
    flattened. ``shared_symbols`` - own symbols a trading sibling also
    trades: refused, named in the alert, never touched. Siblings counted as
    trading are every other deployment row on the account whose normalized
    status is not ``STOPPED``: ``ACTIVE``/``PAUSED`` hold or can open
    positions, and an ``UNKNOWN`` status cannot be proven terminal, so it
    counts too (fail closed). A ``STOPPED`` sibling does not count - its
    own sweep is flattening the same book. ``has_unattributed_signals``
    marks own signal rows whose blank symbol cannot be mapped, so their
    refs can never be cancelled by symbol: they block the stamp.
    ``sibling_set_changed`` marks the race this plan can still see: the
    account rows it split against were read one query earlier, and a resume
    that landed in between leaves a sibling this sweep counts as stopped -
    so its live exposure is in neither the sibling list nor the symbol set,
    and reads "exclusive". The whole sweep is refused then, and retried on
    the next tick.
    """

    exclusive_symbols: frozenset[str]
    shared_symbols: frozenset[str]
    has_unattributed_signals: bool
    sibling_set_changed: bool = False


async def _stopped_netted_symbol_plan(
    deployment: LiveDeploymentConfig,
    siblings: Sequence[LiveDeploymentConfig],
) -> _NettedStopPlan:
    """Split the stopped deployment's signalled symbols into exclusive/shared.

    Own symbols are "every symbol it ever signalled" - persisted signal
    rows, not the configured ``symbols`` list, so a symbol the deployment
    never traded keeps its manual orders and positions untouched. A trading
    sibling's symbols are the union of its configured ``symbols`` and every
    symbol it ever signalled: a configured-but-not-yet-signalled symbol can
    still attract orders, so it counts (fail closed). One grouped query
    covers the deployment and all its trading siblings.

    Both sides are compared in ``crypto_pair_key`` form, because a stored
    signal spells a crypto pair ``BTC/USD`` while the broker (and a sibling's
    configured symbol) spells it ``BTCUSD``: two spellings of one pair would
    otherwise survive the intersection as "exclusive", and the sweep would
    flatten a live position of the sibling that trades it - the one thing
    this split exists to prevent.

    ``siblings`` are the account's other deployments that are not stopped,
    read fresh by ``_stopped_shared_account_stop``: a sibling resumed through
    the control plane's status write after this tick's list was read is still
    ``STOPPED`` there, so reading the split from that list would leave its
    live exposure "exclusive" and flatten it with the sweep reporting
    complete.
    """
    deployment_id = str(deployment.id)
    queried_ids = [deployment_id] + [str(other.id) for other in siblings]
    symbols_by_deployment, unattributed_ids = await asyncio.to_thread(
        list_live_deployment_signal_symbols, queried_ids
    )
    own_symbols = symbols_by_deployment.get(deployment_id, set())

    sibling_symbols: set[str] = set()
    sibling_unattributed = False
    for sibling in siblings:
        sibling_id = str(sibling.id)
        sibling_symbols.update(
            crypto_pair_key(symbol)
            for symbol in (sibling.symbols or [])
            if str(symbol or "").strip()
        )
        sibling_symbols.update(symbols_by_deployment.get(sibling_id, set()))
        sibling_unattributed = (
            sibling_unattributed or sibling_id in unattributed_ids
        )

    if sibling_unattributed:
        # A sibling signal whose symbol is blank could be on ANY symbol:
        # no own symbol can be proven exclusive, so all are refused.
        shared_symbols = set(own_symbols)
    else:
        shared_symbols = own_symbols & sibling_symbols
    exclusive_symbols = own_symbols - shared_symbols
    sibling_set_changed = await _sibling_set_changed(deployment, siblings)
    return _NettedStopPlan(
        exclusive_symbols=frozenset(exclusive_symbols),
        shared_symbols=frozenset(shared_symbols),
        has_unattributed_signals=deployment_id in unattributed_ids,
        sibling_set_changed=sibling_set_changed,
    )


async def _sibling_set_changed(
    deployment: LiveDeploymentConfig,
    siblings: Sequence[LiveDeploymentConfig],
) -> bool:
    """Whether the account's trading-deployment set moved under the sweep.

    ``siblings`` came from one account-row read and the symbol split that
    follows is a second read of the same table. A control-plane resume - a
    status write that takes no broker lock - landing between them leaves a
    sibling this sweep still counts as stopped, so its live exposure is in
    neither the sibling list nor the symbol set and the sweep flattens it
    as "exclusive". Re-reading the rows costs one query and answers the
    question the split silently assumed.

    This narrows the resume race rather than closing it: a resume landing
    after this read and before ``flatten_symbols`` runs is still unseen. It
    is acceptable because a resume takes no broker lock while the sweep
    holds the account order-placement lock - the resumed sibling cannot
    submit until the sweep releases it - so the only exposure it could add
    is what it held while STOPPED, which a sweep is meant to flatten anyway.

    ``True`` (refuse) also covers a read that raises: without the rows the
    sweep cannot prove the set is the one it split against, and the caller
    already treats this plan's own exceptions as the same fail-closed
    answer.

    The comparison is on id AND configured symbols, not id alone: a sibling
    whose ``symbols`` were edited between the two reads may now trade a
    symbol the split counted exclusive, so a same-id/different-symbols set
    is just as untrustworthy as a resumed one. Symbols compare in
    ``crypto_pair_key`` form, the same normalisation the split itself uses.
    """
    try:
        account_rows = await asyncio.to_thread(
            list_live_deployments_for_account, str(deployment.account_id)
        )
    except Exception:  # except-kind: money-decision
        return True
    fresh = {
        _trading_sibling_signature(row)
        for row in account_rows
        if str(row.id) != str(deployment.id)
        and _normalize_deployment_status(row.status) != "STOPPED"
    }
    return fresh != {_trading_sibling_signature(other) for other in siblings}


def _trading_sibling_signature(
    row: LiveDeploymentConfig,
) -> tuple[str, frozenset[str]]:
    """What ``_sibling_set_changed`` compares: id plus configured symbols.

    The configured ``symbols`` are read in ``crypto_pair_key`` form - the
    same normalisation ``_stopped_netted_symbol_plan`` applies to them -
    so a spelling-only edit (``BTC/USD`` vs ``BTCUSD``) is not a change.
    """
    return (
        str(row.id),
        frozenset(
            crypto_pair_key(symbol)
            for symbol in (row.symbols or [])
            if str(symbol or "").strip()
        ),
    )


async def _cancel_stopped_deployment_orders(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
) -> ControlOutcome:
    """Cancel only this deployment's own unfilled orders, per symbol (#422).

    The scoped counterpart of ``cancel_open_orders``: on a shared account an
    account-wide cancel would also pull the sibling's working orders. The refs
    are this deployment's persisted signals - every entry, filled or not,
    since a partially filled entry's resting remainder must still be named
    and dead refs cannot match a working order - plus every exit signal's
    refs for the same reason, fetched in ONE grouped query for every symbol
    the deployment ever signalled, not only its current config list.

    Adapters implementing ``cancel_orders_by_symbol`` get the whole
    ``{symbol: refs}`` map in a single account snapshot; the per-symbol
    ``cancel_orders`` loop remains the fallback for adapters without it.
    """
    deployment_id = str(deployment.id)
    refs_by_symbol, unattributed_refs = await asyncio.to_thread(
        list_live_deployment_order_refs_by_symbol, deployment_id
    )
    # A persisted row with a blank symbol cannot be grouped, so its refs come
    # back unattributed: they are reported ``unknown`` - never dropped - so a
    # still-working order they name blocks the stamp instead of vanishing.
    unattributed = (
        ControlOutcome(unknown=tuple(sorted(unattributed_refs)))
        if unattributed_refs
        else ControlOutcome()
    )
    refs_by_symbol = {
        symbol: refs for symbol, refs in refs_by_symbol.items() if refs
    }
    if not refs_by_symbol:
        return unattributed

    def _record_unknown(refs: Collection[str], symbol: str, exc: Exception) -> ControlOutcome:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_cancel_error",
            "Order cancel for symbol %s raised during the scoped STOPPED "
            "sweep; recording its refs unknown and continuing",
            symbol,
            extra_data={
                "symbol": symbol,
                "error": repr(exc),
            },
        )
        return ControlOutcome(unknown=tuple(sorted(refs)))

    if adapter_implements(adapter, BaseLiveAdapter.cancel_orders_by_symbol):
        try:
            return _merge_control_outcomes(
                [
                    await adapter.cancel_orders_by_symbol(refs_by_symbol),
                    unattributed,
                ]
            )
        except NotImplementedError:
            pass
        except Exception as exc:  # except-kind: money-decision
            # One pass's failure must not strand the rest of the sweep: every
            # ref is recorded unknown (the request may or may not have
            # landed) and the position close still runs.
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_cancel_error",
                "Grouped order cancel raised during the scoped STOPPED "
                "sweep; recording every ref unknown and continuing",
                extra_data={"error": repr(exc)},
            )
            return ControlOutcome(
                unknown=tuple(
                    sorted(
                        unattributed_refs
                        | {
                            ref
                            for refs in refs_by_symbol.values()
                            for ref in refs
                        }
                    )
                )
            )

    outcomes: list[ControlOutcome] = []
    for symbol in sorted(refs_by_symbol):
        refs = refs_by_symbol[symbol]
        try:
            outcomes.append(await adapter.cancel_orders(refs, symbol=symbol))
        except NotImplementedError:
            raise
        except Exception as exc:  # except-kind: money-decision
            outcomes.append(_record_unknown(refs, symbol, exc))
    if not outcomes:
        return unattributed
    return _merge_control_outcomes([*outcomes, unattributed])


def _log_scoped_stop_blocked(
    deployment: LiveDeploymentConfig,
    kind: str,
    message: str,
    *args: Any,
    extra_data: dict[str, Any] | None = None,
) -> None:
    """Log a scoped-STOPPED blocker: WARNING each pass, one ERROR per episode.

    A single manual position on a shared hedged account blocks every scoped
    stop on that account until an operator closes it - at the deployment
    poll interval that is thousands of identical ERRORs a day. The pass count
    lives on the runtime (G28) and resets when the deployment leaves STOPPED,
    so a blocker that persists still reaches ERROR exactly once per episode
    after ``SCOPED_STOP_BLOCKED_ESCALATION_PASSES`` passes.
    """
    runtime = current_runtime()
    deployment_id = str(deployment.id)
    passes = runtime.record_scoped_stop_blocked_pass(deployment_id, kind)
    data: dict[str, Any] = {
        "deployment_id": deployment_id,
        "account_id": deployment.account_id,
        "alert": kind,
        "passes": passes,
    }
    data.update(extra_data or {})
    log = (
        logger.error
        if runtime.scoped_stop_blocked_escalation_due(
            deployment_id, kind, SCOPED_STOP_BLOCKED_ESCALATION_PASSES
        )
        else logger.warning
    )
    log(message, *args, extra={"data": data})


async def _enforce_one_stopped_deployment_scoped(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
) -> bool:
    """STOPPED enforcement scoped to one deployment on a shared hedged account.

    Same contract as :func:`_enforce_one_stopped_deployment` - ``True`` only
    when stamped - but every broker mutation names this deployment's own
    orders and positions: its unfilled order refs per symbol, then the
    positions whose opening orders resolve exclusively to its entry signals
    (the same exclusive-opener rule hedged exits use, never "by symbol"),
    then the account-wide orphaned-protection sweep, which is already safe -
    it only touches protections whose position is gone. A position that
    cannot be proven foreign-or-owned counts as outstanding: the deployment
    stays unstamped and is retried, and nothing of a sibling's is closed.
    """
    deployment_id = str(deployment.id)
    cancel_error: Exception | None = None
    try:
        cancelled = await _cancel_stopped_deployment_orders(deployment, adapter)
    except NotImplementedError:
        cancelled = None
    except Exception as exc:  # except-kind: money-decision
        # Still close this deployment's own positions: the cancel failing
        # says nothing about whether they can be closed.
        cancelled = None
        cancel_error = exc
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_cancel_error",
            "Failed to cancel this deployment's orders for the scoped STOPPED "
            "sweep; closing its positions anyway",
            extra_data={"error": repr(exc)},
        )

    # A partial cancel must not stop the close: closing the positions is the
    # money-safety action, and the remaining order is retried next tick. It
    # does gate the stamp - the deployment may still have something resting.
    cancel_ok = cancelled is not None and cancelled.complete
    if cancel_error is None:
        if cancelled is None:
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_cancel_error",
                "Adapter cannot cancel named orders; closing this deployment's "
                "positions anyway and keeping it unenforced",
                extra_data={"adapter": type(adapter).__name__},
            )
        elif not cancel_ok:
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_cancel_incomplete",
                "Order cancel was incomplete for the scoped STOPPED sweep; "
                "closing this deployment's positions anyway and retrying the "
                "cancel: %s",
                cancelled.describe(),
                extra_data={"cancel": cancelled.describe()},
            )

    # Resolve before closing: only positions whose opening orders all resolve
    # into this deployment's own entry signals may be closed. A book-level
    # read failure raises and nothing is closed; a per-position failure lands
    # in ``resolution.unresolved`` and blocks the stamp below - guessing which
    # positions are ours is exactly what this sweep exists to prevent.
    try:
        owned_signal_ids = await asyncio.to_thread(
            list_live_deployment_entry_signal_ids, deployment_id
        )
        resolution = await adapter.resolve_owned_positions(owned_signal_ids)
    except NotImplementedError:
        resolution = None
    except Exception as exc:  # except-kind: money-decision
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_attribution_error",
            "Failed to attribute positions for the scoped STOPPED sweep; "
            "closing nothing rather than risk a sibling's position",
            extra_data={"error": repr(exc)},
        )
        return False
    if resolution is None:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_attribution_error",
            "Adapter cannot attribute positions to signals; the scoped STOPPED "
            "sweep cannot prove which positions are this deployment's",
            extra_data={"adapter": type(adapter).__name__},
        )
        return False

    # Account for the whole open book every pass: owned positions are closed
    # below, unresolved ones block the stamp, and provably-foreign ones are
    # named here so a skip is never silent.
    logger.info(
        "Scoped STOPPED sweep attributed positions for deployment %s: "
        "%d owned, %d unresolved, %d foreign",
        deployment_id,
        len(resolution.owned_position_ids),
        len(resolution.unresolved),
        len(getattr(resolution, "foreign_position_ids", ())),
        extra={
            "data": {
                "deployment_id": deployment_id,
                "account_id": deployment.account_id,
                "owned": len(resolution.owned_position_ids),
                "unresolved": len(resolution.unresolved),
                "foreign": len(getattr(resolution, "foreign_position_ids", ())),
            }
        },
    )

    try:
        flattened = (
            await adapter.close_positions(resolution.owned_position_ids)
            if resolution.owned_position_ids
            else ControlOutcome()
        )
    except NotImplementedError:
        flattened = None
    except Exception as exc:  # except-kind: money-decision
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_close_error",
            "Failed to close this deployment's positions for the scoped "
            "STOPPED sweep",
            extra_data={"error": repr(exc)},
        )
        # The close may have flattened some positions before raising; sweep
        # the protections they orphaned even though this pass cannot stamp.
        await _sweep_orphaned_protections(deployment, adapter, scoped=True)
        return False
    if flattened is None:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_close_error",
            "Adapter cannot close named positions; the scoped STOPPED sweep "
            "closed nothing",
            extra_data={"adapter": type(adapter).__name__},
        )
        return False
    # The closes above may have flattened this deployment's positions while
    # unresolved positions still block the stamp; sweep the protections they
    # orphaned now - a resting stop on a closed position can still trigger -
    # and carry the result into the stamp path so it is not swept twice.
    orphan_sweep = (
        await _sweep_orphaned_protections(deployment, adapter, scoped=True)
        if resolution.owned_position_ids
        else None
    )
    # blocks_stamp is field-driven on OwnedPositionsResolution so a future
    # non-owned bucket cannot be silently ignored.
    if resolution.blocks_stamp:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_unresolved",
            "Scoped STOPPED sweep could not attribute every open position; "
            "this deployment's own positions were still closed but it stays "
            "unstamped: %s",
            ", ".join(str(item) for item in resolution.unresolved),
            extra_data={"unresolved": list(resolution.unresolved)},
        )
        return False
    if not flattened.complete:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_scoped_close_incomplete",
            "Scoped position close was incomplete for stopped deployment; "
            "keeping it unenforced and retrying: %s",
            flattened.describe(),
            extra_data={"close": flattened.describe()},
        )
        return False

    return await _sweep_orphans_and_stamp(
        deployment,
        adapter,
        cancelled=cancelled,
        flattened=flattened,
        cancel_error=cancel_error,
        orphan_sweep=orphan_sweep,
        scoped=True,
    )


def _log_netted_shared_refusal(
    deployment: LiveDeploymentConfig,
    shared_symbols: Collection[str],
) -> None:
    """Refuse the netted sweep's shared symbols: ERROR once, WARNING per pass.

    Same episode cadence as the account-wide shared-account refusal - the
    ``shared_account_stop_refusals`` ledger gates the ERROR to one per
    STOPPED episode and every later pass stays a WARNING, because a refused
    symbol leaves this deployment's exposure on it live. The alert names
    the symbols so an operator knows exactly what is still shared.
    """
    runtime = current_runtime()
    deployment_id = str(deployment.id)
    refusal_key = (deployment_id, str(deployment.account_id))
    symbols = sorted(str(symbol) for symbol in shared_symbols)
    reason = (
        "symbols "
        + ", ".join(symbols)
        + " are also traded by other deployments on the account"
    )
    data = {
        "alert": "stopped_shared_account_refused",
        "deployment_id": deployment_id,
        "account_id": deployment.account_id,
        "reason": reason,
        "symbols": symbols,
    }
    if refusal_key not in runtime.shared_account_stop_refusals:
        runtime.shared_account_stop_refusals.add(refusal_key)
        logger.error(
            "STOPPED deployment %s shares symbols %s on account %s with "
            "deployments that are still trading; refusing to touch those "
            "symbols so the siblings' orders and positions stay untouched. "
            "Its exclusive symbols are still flattened each pass; the "
            "deployment stays unstamped and is retried each tick",
            deployment_id,
            ", ".join(symbols),
            deployment.account_id,
            extra={"data": data},
        )
    else:
        logger.warning(
            "STOPPED deployment %s still unenforced: symbols %s on account "
            "%s are shared with deployments that are still trading; "
            "refusing to touch them",
            deployment_id,
            ", ".join(symbols),
            deployment.account_id,
            extra={"data": data},
        )


async def _enforce_one_stopped_deployment_netted(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
    siblings: Sequence[LiveDeploymentConfig],
) -> bool:
    """STOPPED enforcement scoped to this deployment's exclusive symbols.

    The netted counterpart of the hedged scoped sweep (#422): on a
    proven-netted account, or one whose adapter exposes no account type
    (Alpaca), where per-position ownership cannot be proven, "own" means "by
    symbol" - every symbol the deployment signalled that no other trading
    deployment on the account also trades. ``adapter.flatten_symbols``
    cancels every working order on those symbols and closes their net
    positions; symbols a sibling also trades are refused by name and never
    touched, and manual positions on symbols no deployment trades are never
    in scope at all.

    The stamp lands only when every exclusive symbol is flat and clear AND
    no shared or unattributed symbol remains: shared symbols are a permanent
    refusal while a sibling trades them, so the deployment keeps escalating
    exactly like the old account-wide refusal did.

    The split is read here, inside the account order-placement lock the
    caller holds, because it is a read-then-act decision: a sibling that
    started trading between the caller's deployment snapshot and this sweep
    is otherwise never noticed, and its fresh order could be flattened as
    "exclusive". Unreadable - the query raising - stays fail closed: nothing
    is touched and the pass retries next tick.

    Before any of that, this deployment's own resting pending entries are
    cancelled BY LEDGER REF - unlike a position on a netted book, a pending
    entry is attributable exactly, so one resting on a symbol a sibling
    also trades is retired even though that symbol's positions and orders
    stay refused. Without it a shared-symbol pending could fill after the
    stop, unmanaged.
    """
    try:
        working = {
            str(order_id) for order_id in await adapter.working_order_ids()
        }
    except Exception:  # except-kind: money-decision
        # Unprovable working list: the sweep still retires every
        # broker-acknowledged pending and retries the rest next pass.
        working = None
    await _cancel_pending_entries_for_one_deployment(
        deployment.account_id, adapter, str(deployment.id), working
    )
    try:
        plan = await _stopped_netted_symbol_plan(deployment, siblings)
    except Exception as exc:  # except-kind: money-decision
        # Fail closed: without the symbol sets we cannot prove any symbol is
        # this deployment's alone, so nothing is touched.
        _log_scoped_stop_blocked(
            deployment,
            "stopped_netted_plan_error",
            "Failed to read deployment symbols for the netted STOPPED "
            "sweep; refusing to touch anything rather than risk a "
            "sibling's symbols",
            extra_data={"error": repr(exc)},
        )
        return False
    if plan.shared_symbols:
        _log_netted_shared_refusal(deployment, plan.shared_symbols)
    if plan.sibling_set_changed:
        # The split itself is not trustworthy: a sibling resumed between the
        # two reads this plan is built from is in neither the sibling list
        # nor the symbol set, so "exclusive" can name its live exposure.
        # Refuse the whole sweep before anything is touched - one tick's
        # delay rather than a sibling's position closed with the sweep
        # reporting complete.
        _log_scoped_stop_blocked(
            deployment,
            "stopped_netted_sibling_set_changed",
            "The account's trading deployments changed while the netting "
            "STOPPED sweep was deciding which symbols are exclusive; "
            "refusing to touch anything this pass and retrying",
        )
        return False

    flattened, flatten_error = await _flatten_exclusive_symbols(
        deployment, adapter, plan
    )
    if _netted_sweep_blocked(plan, flattened, flatten_error):
        # Whatever was closed above may have orphaned protections; sweep
        # them even though this pass cannot stamp. The sweep is
        # account-wide but only touches protections whose position is
        # gone, so a sibling's live protections are never hit.
        if plan.exclusive_symbols:
            await _sweep_orphaned_protections(deployment, adapter, scoped=True)
        _log_netted_blocked_reason(
            deployment, adapter, plan, flattened, flatten_error
        )
        return False

    # ``flattened`` doubles as the cancel outcome: ``flatten_symbols``
    # merges the per-symbol order cancels and position closes into one
    # outcome, so ``complete`` gates the stamp on both halves at once. The
    # blocked branch above returned for every case where it is ``None``.
    if flattened is None:  # pragma: no cover - defensive
        return False
    return await _sweep_orphans_and_stamp(
        deployment,
        adapter,
        cancelled=flattened,
        flattened=flattened,
        cancel_error=flatten_error,
        scoped=True,
    )


async def _flatten_exclusive_symbols(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
    plan: _NettedStopPlan,
) -> tuple[ControlOutcome | None, Exception | None]:
    """Flatten the plan's exclusive symbols; ``(outcome, error)``.

    ``outcome`` is ``None`` when the adapter cannot flatten named symbols at
    all - ``flatten_symbols`` raising ``NotImplementedError`` - so the sweep
    closed nothing, which the blocker log below names; and an empty
    ``ControlOutcome`` when there is nothing to flatten. A raise mid-sweep
    comes back in ``error`` rather than being swallowed: closes may already
    have landed before it, and a resting protection on a closed position can
    still trigger, so the caller sweeps protections anyway.
    """
    if not plan.exclusive_symbols:
        return ControlOutcome(), None
    try:
        return await adapter.flatten_symbols(plan.exclusive_symbols), None
    except NotImplementedError:
        return None, None
    except Exception as exc:  # except-kind: money-decision
        logger.error(
            "Failed to flatten this deployment's exclusive symbols for "
            "the netted STOPPED sweep",
            extra={
                "data": {
                    "deployment_id": str(deployment.id),
                    "account_id": deployment.account_id,
                    "symbols": sorted(plan.exclusive_symbols),
                    "error": repr(exc),
                }
            },
        )
        return None, exc


def _netted_sweep_blocked(
    plan: _NettedStopPlan,
    flattened: ControlOutcome | None,
    flatten_error: Exception | None,
) -> bool:
    """Whether the netted sweep may not stamp this pass.

    Three independent reasons, any one of which withholds the stamp: a
    symbol a trading sibling shares (refused for as long as the sibling
    trades it), an own signal whose blank symbol can never be cancelled by
    symbol, and a flatten that was not complete - including one that raised
    or one the adapter cannot perform at all. Folded into one predicate so
    the sweep reads as a question about its own outcome instead of a chain
    of conditions any caller has to re-derive. The fourth reason - the
    account's trading-deployment set moving between the two reads the
    symbol split is built from - is checked before anything is closed,
    because a split that moved cannot be flattened in part.
    """
    return (
        bool(plan.shared_symbols)
        or plan.has_unattributed_signals
        or flatten_error is not None
        or flattened is None
        or not flattened.complete
    )


def _log_netted_blocked_reason(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
    plan: _NettedStopPlan,
    flattened: ControlOutcome | None,
    flatten_error: Exception | None,
) -> None:
    """Name every reason the netted sweep withheld the stamp.

    More than one can hold at once, and an operator chasing "why is this
    deployment still not stopped?" needs all of them: the shared-symbol
    refusal is logged by the sweep itself, so this names what else stands in
    the way - the unmappable signal rows, an adapter that cannot flatten
    named symbols at all, and a flatten that reported outstanding items.
    Each is logged under its own alert so the scoped-stop escalation ledger
    counts them separately.
    """
    if plan.has_unattributed_signals:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_netted_unattributed",
            "Netting STOPPED sweep cannot map every persisted signal to "
            "a symbol; the deployment stays unstamped until the "
            "unattributed rows resolve",
        )
    if flatten_error is not None:
        return
    if flattened is None:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_netted_flatten_unsupported",
            "Adapter cannot flatten named symbols; the netted STOPPED "
            "sweep closed nothing",
            extra_data={"adapter": type(adapter).__name__},
        )
    elif not flattened.complete:
        _log_scoped_stop_blocked(
            deployment,
            "stopped_netted_flatten_incomplete",
            "Netting STOPPED symbol flatten was incomplete; keeping the "
            "deployment unenforced and retrying: %s",
            flattened.describe(),
            extra_data={"flatten": flattened.describe()},
        )


async def _sweep_orphaned_protections(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
    *,
    scoped: bool = False,
) -> tuple[ControlOutcome | None, bool]:
    """Cancel protections whose position is gone; ``(outcome, unsupported)``.

    Not merely cosmetic: a stop that outlived its position can still trigger,
    and a triggered sell-stop with nothing to sell opens a short. Callers run
    this on every path that may have flattened positions - including paths
    that will not stamp - so no closed position leaves a live protection.
    ``scoped`` marks the shared-account sweep, whose per-tick blockers
    escalate through the scoped-stop ledger instead of logging ERROR every
    pass.
    """
    deployment_id = str(deployment.id)
    try:
        orphaned = await adapter.cancel_orphaned_protections()
    except NotImplementedError:
        return None, True
    except Exception as exc:  # except-kind: money-decision
        if scoped:
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_orphan_error",
                "Failed to sweep protections orphaned by the flatten; the "
                "account is flat but a resting protection could still "
                "trigger",
                extra_data={"error": repr(exc)},
            )
        else:
            logger.error(
                "Failed to sweep protections orphaned by the flatten; the account "
                "is flat but a resting protection could still trigger",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "account_id": deployment.account_id,
                        "error": repr(exc),
                    }
                },
            )
        return None, False
    if orphaned is not None and not orphaned.complete:
        if scoped:
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_orphan_incomplete",
                "Orphaned-protection sweep was incomplete; the account is "
                "flat but protections may still be resting: %s",
                orphaned.describe(),
                extra_data={"orphaned": orphaned.describe()},
            )
        else:
            logger.error(
                "Orphaned-protection sweep was incomplete; the account is flat but "
                "protections may still be resting: %s",
                orphaned.describe(),
                extra={"data": {"deployment_id": deployment_id}},
            )
    return orphaned, False


async def _sweep_orphans_and_stamp(
    deployment: LiveDeploymentConfig,
    adapter: BaseLiveAdapter,
    *,
    cancelled: ControlOutcome | None,
    flattened: ControlOutcome,
    cancel_error: Exception | None,
    orphan_sweep: tuple[ControlOutcome | None, bool] | None = None,
    scoped: bool = False,
) -> bool:
    """Orphaned-protection sweep and stamp gates shared by both STOPPED paths.

    ``cancelled``/``flattened`` are the caller's sweep outcomes - account-wide
    for a lone deployment, this deployment's own for the scoped shared-account
    sweep. ``orphan_sweep`` is a ``(outcome, unsupported)`` pair the scoped
    path already ran on an earlier exit path; ``None`` sweeps here. ``scoped``
    marks the shared-account sweep so the stamp log does not read as "the
    account is flat". Returns ``True`` only when the deployment was stamped
    as enforced.
    """
    deployment_id = str(deployment.id)
    if orphan_sweep is None:
        orphan_sweep = await _sweep_orphaned_protections(
            deployment, adapter, scoped=scoped
        )
    orphaned, orphan_sweep_unsupported = orphan_sweep
    if orphan_sweep_unsupported:
        logger.warning(
            "Adapter cannot identify orphaned protections; the account is flat "
            "but protection orders may still be listed by the broker",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "adapter": type(adapter).__name__,
                }
            },
        )

    # Every sweep must be complete before the deployment counts as
    # enforced. The account is flat either way - the money-safety part is
    # done - but a surviving order means the next tick must try again.
    cancel_ok = cancelled is not None and cancelled.complete
    if not cancel_ok:
        cancel_detail = (
            cancelled.describe()
            if cancelled is not None
            else (
                f"cancel failed: {cancel_error!r}"
                if cancel_error is not None
                else "adapter cannot cancel open orders"
            )
        )
        if scoped:
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_cancel_incomplete",
                "Not recording STOPPED enforcement: the order cancel did not "
                "complete, so orders may still be resting. Retrying next "
                "tick: %s",
                cancel_detail,
                extra_data={"cancel": cancel_detail},
            )
        else:
            logger.error(
                "Not recording STOPPED enforcement: the order cancel did not "
                "complete, so orders may still be resting. Retrying next tick: %s",
                cancel_detail,
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "account_id": deployment.account_id,
                    }
                },
            )
        return False
    # Narrow the outcome before it is read below. ``cancel_ok`` is a bool, so the
    # checker cannot see that the branch above returned for every case where
    # ``cancelled`` is ``None`` (no outcome, a raised cancel or an adapter that
    # cannot cancel orders); stating it keeps the union resolved by types rather
    # than by an ignore, and answers the money path the safe way - an outcome
    # that is not there cannot be stamped as enforced.
    if cancelled is None:  # pragma: no cover - defensive: cancel_ok returned above
        return False
    if cancelled.pending_cancel:
        passes = current_runtime().record_pending_cancel_pass(deployment_id)
        log = (
            logger.error
            if passes >= PENDING_CANCEL_ESCALATION_PASSES
            else logger.warning
        )
        log(
            "Not recording STOPPED enforcement: order(s) %s still pending_cancel "
            "and may yet fill (pass %d). Retrying next tick",
            sorted(cancelled.pending_cancel),
            passes,
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                    "pending_cancel": sorted(cancelled.pending_cancel),
                    "passes": passes,
                }
            },
        )
        return False
    current_runtime().clear_pending_cancel_pass(deployment_id)
    if not orphan_sweep_unsupported and (
        orphaned is None or not orphaned.complete
    ):
        if scoped:
            _log_scoped_stop_blocked(
                deployment,
                "stopped_scoped_orphan_incomplete",
                "Not recording STOPPED enforcement: the orphaned-protection "
                "sweep did not complete. Retrying next tick",
            )
        else:
            logger.error(
                "Not recording STOPPED enforcement: the orphaned-protection sweep "
                "did not complete. Retrying next tick",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "account_id": deployment.account_id,
                    }
                },
            )
        return False

    try:
        stamped = await asyncio.to_thread(
            mark_live_deployment_stopped_enforced, deployment_id
        )
    except Exception as exc:  # pragma: no cover - defensive  # except-kind: money-decision
        logger.warning(
            "Could not record STOPPED enforcement for a deployment; retrying next tick",
            extra={"data": {"deployment_id": deployment_id, "error": repr(exc)}},
        )
        return False
    if not stamped:
        # Refused by the database: the deployment left STOPPED, or a submission
        # lease (live or expired-but-unreleased) says an order may still fill.
        # Either way the sweep does not count yet; the next tick runs it again.
        logger.warning(
            "Not recording STOPPED enforcement: the deployment is no longer STOPPED "
            "or a submission lease is outstanding, so an in-flight order could still "
            "fill. Retrying next tick",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                }
            },
        )
        return False
    logger.warning(
        (
            "Enforced STOPPED deployment on a shared account: its own orders "
            "cancelled and positions flattened (siblings untouched)"
            if scoped
            else "Enforced STOPPED deployment: orders cancelled and positions flattened"
        ),
        extra={
            "data": {
                "deployment_id": deployment_id,
                "account_id": deployment.account_id,
                "scoped": scoped,
                "cancelled": cancelled.describe(),
                "flattened": flattened.describe(),
            }
        },
    )
    return True


def deployment_entry_quarantine_reason(deployment_id: object) -> str | None:
    """The validation reason a stored deployment is quarantined for, or None.

    Read by the entry gate's ``deployment_quarantine`` step through the
    ``daemon`` module attribute, like every other gate seam. The registry
    itself lives on ``DaemonRuntime`` (G28): ``deployment_entry_quarantine``
    is rebuilt every sync tick by ``_load_db_accounts_and_deployments`` and
    holds ``deployment_id`` -> reason for rows that failed
    :func:`validate_deployment`.

    G05 quarantine: a row that fails validation is NEVER dropped - it stays
    in ``deployment_snapshot``, the enforcement sets and the
    adapter-retention sets exactly as on main, so STOP/PAUSE enforcement,
    strategy exits, trailing amendments, breaker scopes and reconciliation
    keep working for it. Only its ENTRIES are refused, by the entry gate's
    ``deployment_quarantine`` step, with this reason.
    """
    return current_runtime().deployment_entry_quarantine.get(str(deployment_id))


def _alert_quarantined_deployments(
    quarantined: Mapping[str, str],
    deployments: Sequence[LiveDeploymentConfig],
) -> None:
    """ERROR + ``data.alert`` once per quarantined row per reason.

    Mirrors ``_warn_untradeable_active_deployments``: the same reason for the
    same row is not repeated on every sync tick, but a row whose reason
    changes - or that leaves quarantine and relapses - is reported again.
    The dedup map is ``DaemonRuntime.quarantine_alerted``.
    """
    alerted = current_runtime().quarantine_alerted
    by_id = {str(deployment.id): deployment for deployment in deployments}
    for deployment_id, reason in quarantined.items():
        if alerted.get(deployment_id) == reason:
            continue
        deployment = by_id.get(deployment_id)
        logger.error(
            "ALERT: stored live deployment failed validation and is quarantined "
            "for entries: %s. The row stays managed - STOP/PAUSE enforcement, "
            "exits and reconciliation keep working - but no entry signal it "
            "makes will be submitted until the row is fixed or retired.",
            reason,
            extra={
                "data": {
                    "alert": "deployment_entry_quarantine",
                    "deployment_id": deployment_id,
                    "account_id": (
                        deployment.account_id if deployment is not None else None
                    ),
                    "strategy_name": (
                        deployment.strategy_name if deployment is not None else None
                    ),
                    "status": (
                        deployment.status if deployment is not None else None
                    ),
                    "reason": reason,
                }
            },
        )
        alerted[deployment_id] = reason
    # A row that left quarantine (fixed, retired or deleted) alerts again if
    # it ever comes back, instead of staying quiet on a stale reason. The
    # comprehension snapshots the keys first: entries are deleted while
    # iterating.
    for deployment_id in [k for k in alerted if k not in quarantined]:
        del alerted[deployment_id]


async def _load_db_accounts_and_deployments(
    *,
    accounts_env_values: Mapping[str, str] | None = None,
) -> tuple[list[LiveAccountConfig], list[LiveDeploymentConfig]]:
    accounts_task = asyncio.to_thread(list_live_accounts)
    deployments_task = asyncio.to_thread(list_live_deployments)
    accounts, deployments = await asyncio.gather(accounts_task, deployments_task)
    # G05: every stored deployment goes through the one validator. A row that
    # fails is QUARANTINED, never dropped (review B1): it stays in the
    # returned list - snapshot, enforcement sets and adapter retention treat
    # it exactly as on main - and only its entries are refused, by the entry
    # gate, with the validation reason logged once per row per reason.
    # Retired ``discord`` rows are the exception: they are recognised, not
    # invalid, so they keep the legacy trailing-mode check and their single
    # retirement WARNING exactly as before.
    account_lookup = {account.id: account for account in accounts}
    quarantined: dict[str, str] = {}
    managed_deployments: list[LiveDeploymentConfig] = []
    for deployment in deployments:
        managed_deployments.append(deployment)
        if normalize_signal_source(deployment.signal_source) == RETIRED_DISCORD_SIGNAL_SOURCE:
            _check_stored_trailing_mode(deployment, account_lookup)
            continue
        try:
            validate_deployment(
                deployment,
                account_lookup.get(deployment.account_id),
                accounts_env_values=accounts_env_values,
            )
        except Exception as exc:  # except-kind: loop-survival
            # Quarantine, not skip: dropping the row would also drop its STOP
            # enforcement, exits, breaker scopes and reconciliation - the
            # pre-G05 daemon managed every stored row. Entries are refused by
            # ``deployment_entry_quarantine_reason`` in the entry gate.
            if isinstance(exc, ValueError):
                # A refused rule: the reason IS the validation message.
                reason = str(exc) or type(exc).__name__
            else:
                # A defect in the validator or its inputs is not a config
                # refusal. Quarantine fail-closed all the same, but attribute
                # it separately so the operator does not read a code bug as
                # "invalid deployment data" and go edit the wrong thing.
                logger.error(
                    "validate_deployment raised an unexpected error for "
                    "stored live deployment %s; quarantining its entries "
                    "anyway",
                    deployment.id,
                    exc_info=True,
                    extra={
                        "data": {
                            "alert": "deployment_validation_internal_error",
                            "deployment_id": str(deployment.id),
                            "account_id": deployment.account_id,
                            "strategy_name": deployment.strategy_name,
                        }
                    },
                )
                reason = (
                    f"internal validation error ({type(exc).__name__}): {exc}"
                )
            quarantined[str(deployment.id)] = reason
            continue
    # Rebuild the quarantine registry atomically on the runtime: no await
    # between the clear and the update, so the entry gate never reads a
    # half-built map.
    quarantine = current_runtime().deployment_entry_quarantine
    quarantine.clear()
    quarantine.update(quarantined)
    _alert_quarantined_deployments(quarantined, deployments)
    return accounts, managed_deployments


def _check_stored_trailing_mode(
    deployment: LiveDeploymentConfig,
    account_lookup: Mapping[str, LiveAccountConfig],
) -> None:
    """The pre-G05 load-path check kept for retired ``discord`` rows only."""
    try:
        validate_live_deployment_trailing_mode(
            deployment,
            context=f"live deployment '{deployment.strategy_name}' ({deployment.id})",
            broker=(
                account_lookup[deployment.account_id].broker
                if deployment.account_id in account_lookup
                else ANY_BROKER
            ),
            timeframe=_deployment_signal_timeframe(deployment),
        )
    except ValueError as exc:
        logger.error(
            "Stored live deployment has an unsupported trailing mode; its entry "
            "signals will be refused: %s",
            exc,
            extra={"data": {"deployment_id": str(deployment.id)}},
        )
    except Exception as exc:  # except-kind: loop-survival
        # Anything else reading the deployment's trailing mode can raise. It
        # must not cost the whole deployment list its sync tick: the
        # signal-time gates still refuse every signal this deployment makes,
        # so a stored row is surfaced here and traded nowhere.
        logger.exception(
            "Stored live deployment's trailing mode could not be checked; its entry "
            "signals will be refused: %s",
            exc,
            extra={"data": {"deployment_id": str(deployment.id)}},
        )


def _warn_retired_discord_deployments(
    deployments: Sequence[LiveDeploymentConfig],
    already_warned: set[str],
) -> None:
    """One WARNING per stored ``discord`` deployment per process.

    Discord signal ingestion was removed (maintainer decision 2026-11-26): the
    rows stay in the database and keep loading - the viewer still lists them -
    but nothing listens for their signals, so the daemon skips them entirely.
    A single warning at first sight tells the operator the deployment is
    retired instead of silently inert; ``already_warned`` keeps the 10 s sync
    tick from repeating it.
    """
    for deployment in deployments:
        if normalize_signal_source(deployment.signal_source) != "discord":
            continue
        deployment_id = str(deployment.id)
        if deployment_id in already_warned:
            continue
        already_warned.add(deployment_id)
        logger.warning(
            "Live deployment uses the retired 'discord' signal source and is "
            "skipped: Discord signal ingestion was removed; it will never "
            "place an order",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                    "strategy_name": deployment.strategy_name,
                    "signal_source": "discord",
                    "status": deployment.status,
                }
            },
        )


def _active_deployment_untradeable_reason(
    deployment: LiveDeploymentConfig,
) -> str | None:
    """Why an ACTIVE deployment can never trade, or ``None`` when it can.

    ``internal`` is not runner-less: the internal strategy runner trades the
    rows that opted in and resolve a strategy, so the runner's own
    ``internal_runner_untradeable_reason`` refines the source-level answer —
    the alert then names the real reason, or stays quiet for a deployment
    that can trade. Retired-source rows return ``None`` here: the retired
    warning owns them (it fires for every status, once per process), so an
    ACTIVE discord row is not double-reported.
    """
    if normalize_signal_source(deployment.signal_source) == RETIRED_DISCORD_SIGNAL_SOURCE:
        return None
    reason = untradeable_signal_source_reason(deployment.signal_source)
    if reason is None:
        return None
    if normalize_signal_source(deployment.signal_source) == DEFAULT_SIGNAL_SOURCE:
        return internal_runner_untradeable_reason(deployment)
    return reason


def _warn_untradeable_active_deployments(
    deployments: Sequence[LiveDeploymentConfig],
    already_warned: dict[str, str] | None = None,
) -> None:
    """Alert (ERROR, which Sentry turns into an event) per untradeable ACTIVE deployment (#242).

    An ``internal`` deployment is traded by the internal strategy runner (#348) — but only when
    the deployment opted in (``settings["internal_runner_enabled"]``) and its
    strategy name resolves through ``live_runner.promotion.strategy_target``;
    anything else, and any signal source the daemon has no runner for, can be
    ACTIVE, hold an adapter and an execution listener, and still never place an
    order. The daemon does not block on this -- the operator stops, opts in, or
    repoints the row -- but silence makes an untradeable ACTIVE deployment look
    live.

    "Untradeable" starts as ``live_runner.deployment_policy``'s source-level
    answer; for ``internal`` rows the runner's own
    ``internal_runner_untradeable_reason`` refines it, so this log cannot drift
    from what the runner will actually evaluate. The read-only preflights keep
    the source-level answer: they warn on every ACTIVE ``internal`` row because
    they cannot see the per-deployment opt-in, which is a warning, not the
    alert this loop owns.

    ``already_warned`` is the operator's memory of what this process already
    reported, keyed by deployment id: the same reason for the same row is not
    repeated on every sync tick (a daemon polls forever), but a row that becomes
    untradeable, stops being it, or changes how it is untradeable is reported
    again. Pass None to log every row unconditionally (what the unit tests do).
    """
    still_untradeable: dict[str, str] = {}
    for deployment in deployments:
        if _normalize_deployment_status(deployment.status) != "ACTIVE":
            continue
        reason = _active_deployment_untradeable_reason(deployment)
        if reason is None:
            continue
        deployment_id = str(deployment.id)
        # A change of state, never a repeat of one already reported: the reason
        # also encodes the signal source, so repointing a row re-warns it.
        if already_warned is not None and already_warned.get(deployment_id) == reason:
            still_untradeable[deployment_id] = reason
            continue
        signal_source = str(deployment.signal_source or "internal").lower()
        logger.error(
            "ACTIVE live deployment cannot trade: %s. It will never place an order; "
            "stop it or move it to a signal source the daemon runs.",
            f"{deployment.strategy_name} ({deployment.id}, account "
            f"{deployment.account_id}): {reason}",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "account_id": deployment.account_id,
                    "strategy_name": deployment.strategy_name,
                    "signal_source": signal_source,
                    "untradeable_reason": reason,
                    # #242 asks for an alert, not just a log line. In this daemon the
                    # alert *is* the ERROR record: Sentry's LoggingIntegration sends
                    # event_level=ERROR (where a DSN is configured), and this field
                    # rides in the record's data -- a log field and Sentry extra,
                    # not a Sentry tag.
                    "alert": "untradeable_active_deployment",
                }
            },
        )
        still_untradeable[deployment_id] = reason
    if already_warned is not None:
        # Drop rows that are no longer ACTIVE/untradeable, so a row that comes
        # back to it is alerted again instead of staying quiet.
        already_warned.clear()
        already_warned.update(still_untradeable)


async def _ensure_adapter_for_active_account(
    account_id: str,
    account_lookup: dict[str, LiveAccountConfig],
    active_adapters: dict[str, BaseLiveAdapter],
    *,
    accounts_env_values: Mapping[str, str],
    accounts_env_path: Path | str | None = None,
) -> None:
    if account_id in current_runtime().ctrader_auth_blocked_accounts:
        return
    account = account_lookup.get(account_id)
    if account is None:
        logger.error(
            "Refusing to construct an adapter for an unknown account",
            extra={"data": {"account_id": account_id}},
        )
        stale = active_adapters.pop(account_id, None)
        if stale is not None:
            await disconnect_adapter(
                stale,
                account_id=account_id,
                reason="unknown_account",
            )
        return
    adapter = active_adapters.get(account_id)
    if adapter is not None and not _adapter_is_demo(adapter):
        logger.error(
            "Existing adapter is not in demo/paper mode; refusing continued use",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                }
            },
        )
        active_adapters.pop(account_id, None)
        await disconnect_adapter(
            adapter,
            account_id=account_id,
            reason="non_demo_adapter",
        )
        return
    if adapter is not None:
        if _adapter_is_ready(adapter):
            return
    else:
        try:
            adapter = _create_adapter_for_account(
                account,
                accounts_env_values=accounts_env_values,
                accounts_env_path=accounts_env_path,
            )
        except ValueError as exc:
            # Strict-boolean config errors (e.g. a typo'd ALPACA_PAPER_ACC{N})
            # must skip this account, not propagate through asyncio.gather and
            # abort the whole deployment sync iteration every cycle.
            logger.exception(
                "Invalid credential config; skipping account",
                extra={"data": {"account_id": account_id, "error": str(exc)}},
            )
            return
        if adapter is None:
            return
        if not _adapter_is_demo(adapter):
            logger.error(
                "Refusing a newly created adapter that is not in demo/paper mode",
                extra={
                    "data": {
                        "account_id": account_id,
                        "adapter": type(adapter).__name__,
                    }
                },
            )
            return
        active_adapters[account_id] = adapter

    refresh_budget = current_runtime().token_refresh_budget(account_id)
    if isinstance(adapter, CTraderLiveAdapter):
        adapter.token_refresh_budget = refresh_budget
    try:
        await adapter.connect()
    except Exception as exc:  # except-kind: money-decision
        if _is_terminal_ctrader_runtime_error(exc):
            _block_ctrader_account(account_id, exc)
            active_adapters.pop(account_id, None)
            await disconnect_adapter(
                adapter,
                account_id=account_id,
                reason="terminal_auth_failure",
            )
            logger.warning(
                _ACCOUNT_NOT_AUTHORIZED_LOG,
                account_id,
                extra={
                    "data": {
                        "account_id": account_id,
                        "adapter": type(adapter).__name__,
                        "error": str(exc),
                    }
                },
            )
            return
        logger.info(
            "Adapter connect not ready for active deployment account; will retry",
            extra={
                "data": {
                    "account_id": account_id,
                    "adapter": type(adapter).__name__,
                    "error": str(exc),
                }
            },
        )
        return

    refresh_budget.restart_quiet_period()
    logger.info(
        "Adapter started for active deployment account",
        extra={"data": {"account_id": account_id, "adapter": type(adapter).__name__}},
    )


async def _connect_active_accounts(
    account_ids: set[str],
    account_lookup: dict[str, LiveAccountConfig],
    active_adapters: dict[str, BaseLiveAdapter],
    *,
    accounts_env_values: Mapping[str, str],
    accounts_env_path: Path | str | None = None,
) -> None:
    # B2: per-account isolation — one failing connect must not fail the
    # whole tick (bare gather propagated the first exception).
    results = await asyncio.gather(
        *(
            _ensure_adapter_for_active_account(
                account_id,
                account_lookup,
                active_adapters,
                accounts_env_values=accounts_env_values,
                accounts_env_path=accounts_env_path,
            )
            for account_id in sorted(account_ids)
        ),
        return_exceptions=True,
    )
    # `results` is one entry per `account_ids` element: `asyncio.gather`
    # returns one result per awaitable it was given, in order. `strict=True`
    # turns "the two got out of step" into an error instead of into weights
    # read off the wrong account.
    for account_id, result in zip(sorted(account_ids), results, strict=True):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            logger.warning(
                "Adapter connect failed; will retry",
                extra={
                    "data": {"account_id": account_id, "error": str(result)}
                },
            )


async def _rotate_changed_ctrader_adapters(
    changed_account_ids: set[str],
    active_adapters: dict[str, BaseLiveAdapter],
    active_tasks: dict[str, asyncio.Task[None]],
) -> None:
    await _cancel_listener_tasks(changed_account_ids, active_tasks)

    for account_id in sorted(changed_account_ids):
        adapter = active_adapters.pop(account_id, None)
        if adapter is None:
            continue
        await disconnect_adapter(
            adapter,
            account_id=account_id,
            reason="credentials_changed",
        )
        logger.info(
            "Rotated cTrader adapter after credential change",
            extra={"data": {"account_id": account_id}},
        )


def _deployment_dispatchable_account_ids(
    deployments: list[LiveDeploymentConfig],
) -> set[str]:
    """Accounts whose deployments can still be dispatched to.

    PAUSED is included (#126 decision): a paused deployment still closes what it
    holds, and a close needs the account's adapter - the same thing an entry
    needs. An account whose deployments are all paused is therefore still
    connected; nothing trades from it, because every status gate
    below the task level refuses an entry.
    """
    return {
        deployment.account_id
        for deployment in deployments
        if _normalize_deployment_status(deployment.status) in EXIT_DISPATCH_STATUSES
    }


async def _disconnect_blocked_adapters(
    active_adapters: dict[str, BaseLiveAdapter],
    blocked_account_ids: Iterable[str],
) -> None:
    for blocked_account_id in sorted(blocked_account_ids):
        adapter = active_adapters.pop(blocked_account_id, None)
        if adapter is not None:
            await disconnect_adapter(
                adapter,
                account_id=blocked_account_id,
                reason="terminal_auth_blocked",
            )


async def sync_deployments_loop(
    active_adapters: dict[str, BaseLiveAdapter],
    active_tasks: dict[str, asyncio.Task[None]],
    *,
    accounts_env: Path | str | None = None,
    interval_seconds: int = DEPLOYMENT_POLL_INTERVAL_SECONDS,
    deployment_snapshot: list[LiveDeploymentConfig] | None = None,
    first_sync_complete: asyncio.Event | None = None,
) -> None:
    accounts_env = _accounts_env_file(accounts_env)
    known_deployment_statuses: dict[str, str] = {}
    # #242: what this process has already alerted about, keyed by deployment id, so
    # an untradeable ACTIVE row is reported on the first tick of every start and
    # again whenever it changes, but not on every tick of a loop that runs for days.
    already_warned_untradeable: dict[str, str] = {}
    # Discord signal ingestion was removed (maintainer decision 2026-11-26):
    # a stored ``discord`` deployment is recognised but has no runner, so it is
    # skipped with one warning per deployment per process - never an error,
    # never a dispatch.
    warned_retired_discord: set[str] = set()
    # Seeded from the database, not empty. Every restart used to re-run cancel
    # and flatten for deployments that were already stopped, because this set
    # was process-local while the stamp it mirrors is persisted.
    try:
        enforced_stopped_deployments = await asyncio.to_thread(
            list_stopped_enforced_deployment_ids
        )
    except Exception as exc:  # pragma: no cover - defensive  # except-kind: money-decision
        # Fail toward re-enforcing rather than toward skipping it: an empty
        # ledger repeats work, a wrong one would leave a stopped deployment with
        # open positions.
        enforced_stopped_deployments = set()
        logger.warning(
            "Could not read the persisted STOPPED enforcement ledger; "
            "enforcement will be re-run for every stopped deployment this tick",
            extra={"data": {"error": repr(exc)}},
        )
    accounts_env_values = _load_accounts_env_values(accounts_env)
    accounts_env_mtime = _accounts_env_mtime(accounts_env)
    # One halt state for the process, refreshed in place once per tick (#300). The
    # halts are re-read every time - that is what makes a halt written while
    # nothing was running, or across a restart, take effect - while the sweep
    # ledger it carries (which account was already swept in which mode) has to
    # outlive a tick, or a flat account would be re-flattened every 10 s.
    halt_state = read_kill_switch_state()
    while True:
        # Resolved per tick rather than once before the loop: cheap, and it
        # keeps the loop honest about which runtime it is reading (G28).
        runtime = current_runtime()
        try:
            # Once the stop flag is set for this loop the shutdown drain owns
            # every broker mutation and the cleanup phases own every adapter
            # and task: a tick from here could only start what both are trying
            # to stop - a new adapter connect, a listener task, an
            # enforcement sweep the mutation gate would refuse a moment later.
            # ``requested_on`` ties the flag to THIS loop: the coordinator is
            # process-wide and its ``requested`` stays set after a run until
            # the next ``bind``, so a stale flag from a finished run must not
            # idle this loop forever. Sleep through the drain instead; the
            # flag cannot be cleared, so there is nothing left to reconcile.
            if runtime.active_shutdown.requested_on(asyncio.get_running_loop()):
                await asyncio.sleep(interval_seconds)
                continue
            # Read credential file directly without repeatedly mutating process env.
            current_mtime = _accounts_env_mtime(accounts_env)
            if current_mtime != accounts_env_mtime:
                accounts_env_values = _load_accounts_env_values(accounts_env)
                accounts_env_mtime = current_mtime
            # The halt is read first, before any adapter work: it decides which
            # accounts need one (a mode that has to touch the broker) and the
            # entry gate asks for it on every order. Never raises - an
            # unreadable state answers 'halted in entries mode'.
            await asyncio.to_thread(halt_state.refresh)
            accounts, deployments = await _load_db_accounts_and_deployments(
                accounts_env_values=accounts_env_values
            )
            # #242: an ACTIVE row nothing can trade gets a broker adapter and an
            # execution listener, so it looks live in the log and the dashboard.
            _warn_untradeable_active_deployments(
                deployments, already_warned=already_warned_untradeable
            )
            _warn_retired_discord_deployments(deployments, warned_retired_discord)
            if deployment_snapshot is not None:
                # Shared with the trailing-stop loop (#167) so it never has to
                # query deployments itself. Replaced in place: the reader
                # holds this same list object.
                deployment_snapshot[:] = deployments
            validate_live_account_routes(accounts)
            changed_ctrader_account_ids = _refresh_ctrader_blocked_state_for_accounts(
                accounts, accounts_env_values
            )
            await _rotate_changed_ctrader_adapters(
                changed_ctrader_account_ids,
                active_adapters,
                active_tasks,
            )
            await _release_due_ctrader_blocks(active_tasks)
            account_lookup = {account.id: account for account in accounts}
            _cleanup_finished_listener_tasks(active_tasks)
            _log_deployment_status_observations(deployments, known_deployment_statuses)

            dispatchable_account_ids = _deployment_dispatchable_account_ids(deployments)
            await _disconnect_blocked_adapters(
                active_adapters,
                dispatchable_account_ids & runtime.ctrader_auth_blocked_accounts,
            )
            logger.debug(
                "Evaluating deployment activation state",
                extra={
                    "data": {
                        "active_account_ids": sorted(dispatchable_account_ids),
                        "known_adapters": sorted(active_adapters.keys()),
                    }
                },
            )
            runnable_account_ids = (
                set(dispatchable_account_ids) - runtime.ctrader_auth_blocked_accounts
            )

            # A STOPPED deployment can only be flattened by an adapter, and a PAUSED one
            # can only close what it holds with one, so an account whose deployments are
            # all PAUSED or STOPPED still needs one (#126). The retained set is the union
            # of runnable and enforcement accounts; only an ACTIVE deployment accepts an
            # entry, and that is checked per signal (`_deployment_can_dispatch`) rather
            # than by which tasks run, so the task sets below use runnable alone and
            # connecting for enforcement never grants permission.
            stopped_account_ids = _account_ids_needing_stopped_enforcement(
                deployments,
                enforced_stopped_deployments,
            )
            enforcement_account_ids = (
                stopped_account_ids - runtime.ctrader_auth_blocked_accounts
            )
            # A halt in a mode that has to touch the broker needs an adapter for
            # the same reason (#300). Retention only: the runnable set below is
            # what may trade. The reporting set keeps the pre-block accounts:
            # an auth-blocked account cannot be retained, but its halt must
            # still be named unenforceable rather than vanish with the adapter.
            halt_reporting_account_ids = _accounts_needing_halt_enforcement(
                halt_state, deployments, (account.id for account in accounts)
            )
            halt_enforcement_account_ids = (
                halt_reporting_account_ids - runtime.ctrader_auth_blocked_accounts
            )
            retained_account_ids = (
                runnable_account_ids | enforcement_account_ids | halt_enforcement_account_ids
            )

            # B2: disconnect against retained (blocked-excluded) ids — a
            # blocked account must never keep a live adapter via either path.
            await _disconnect_inactive_adapters(active_adapters, retained_account_ids)
            _forget_unneeded_ctrader_outages(
                set(dispatchable_account_ids)
                | stopped_account_ids
                | halt_reporting_account_ids
            )

            await _connect_active_accounts(
                retained_account_ids,
                account_lookup,
                active_adapters,
                accounts_env_values=accounts_env_values,
                accounts_env_path=accounts_env,
            )

            _cancel_inactive_tasks(active_tasks, runnable_account_ids)
            _start_missing_tasks(active_adapters, active_tasks, runnable_account_ids)

            # STOPPED means "cancel entries, flatten, sweep orphaned
            # protections", enforced here rather than only in the status
            # endpoint so it also holds when another operator changed the status
            # or the daemon restarted. It runs after the connect because the
            # adapter is what performs the sweep.
            await _enforce_stopped_deployments(
                deployments,
                active_adapters,
                already_enforced=enforced_stopped_deployments,
                account_lookup=account_lookup,
            )
            # The kill switch (#300), enforced on the same tick it is read. This
            # is the second of its two checkpoints: the entry gate refuses new
            # entries, and this makes the modes that have to touch the broker
            # actually touch it - a halt written while the daemon was down is
            # enforced by the first tick after it starts. Same account set the
            # STOPPED sweep above just used, plus every connected adapter.
            unavailable_account_reasons = {
                account_id: "cTrader auth-blocked: "
                + (
                    (runtime.ctrader_auth_blocked_reasons.get(account_id) or "").strip()
                    or "authorization failed"
                )
                for account_id in (
                    runtime.ctrader_auth_blocked_accounts & halt_reporting_account_ids
                )
            }
            kill_switch_report = await enforce_live_kill_switch(
                active_adapters,
                # Reporting, not enforcement: auth-blocked accounts stay
                # candidates so their halt is named unenforceable. The reasons
                # map only annotates; it does not add candidates.
                halt_reporting_account_ids | retained_account_ids | set(active_adapters),
                state=halt_state,
                # A sweep is broker work like the STOPPED enforcement above:
                # the drain waits for one already running and none may start
                # once the stop flag is set.
                mutation_gate=_broker_mutation,
                unavailable_account_reasons=unavailable_account_reasons,
                # #527 review (decision b): an entries-only halt still
                # retires resting pending entries — they are new exposure.
                deployments=deployments,
            )
            if kill_switch_report.modes:
                logger.warning(
                    "Kill switch state enforced",
                    extra={"data": {"report": kill_switch_report.describe()}},
                )
            if first_sync_complete is not None:
                # The snapshot and adapters now reflect the DB: background
                # loops gated on this event (broker reconciliation, #303) may
                # take their first real pass.
                first_sync_complete.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: loop-survival
            logger.warning(
                "Deployment sync iteration failed",
                extra={"data": {"error": str(exc)}},
            )
        await asyncio.sleep(interval_seconds)


async def _start_daemon_services(
    scheduler: ServiceScheduler,
) -> None:
    """The startup work that runs before the daemon's loops exist.

    Kept as one coroutine so ``run_daemon`` can race it against the shutdown
    waiter: a signal during startup must stop the daemon starting services, not
    be noticed only after the last startup await returned.
    """
    await asyncio.to_thread(_recover_failed_services)
    await scheduler.start()


def _start_balance_poller(
    active_adapters: dict[str, BaseLiveAdapter],
    deployment_snapshot: list[LiveDeploymentConfig],
) -> asyncio.Task[None]:
    """Start the balance-poll task for ``run_daemon``.

    ``current_deployments`` feeds the loss breaker's per-deployment scopes
    (#301): without it the poll would only ever observe account scopes and a
    deployment breaker could never trip between entries.
    """
    return asyncio.create_task(
        _poll_balances(
            active_adapters,
            current_deployments=lambda: list(deployment_snapshot),
        ),
        name="balance-poller",
    )


async def _run_daemon_locked(
    *,
    accounts_env: Path | str | None = None,
    shutdown: ShutdownCoordinator | None = None,
    install_signal_handlers: bool = True,
    drain_timeout_seconds: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
    cleanup_timeout_seconds: float | None = None,
) -> int:
    """The daemon's body; it runs only while this process holds the single-instance lock (#310).

    Returns the process exit code: ``EXIT_OK`` on a clean shutdown,
    ``EXIT_CLEANUP_TIMEOUT`` when the drain or a cleanup phase timed out or
    failed, so a broker outcome may be unknown and needs reconciliation. A
    crash re-raises after the bounded cleanup ran.
    """
    validate_shutdown_budgets(
        drain_timeout=drain_timeout_seconds, cleanup_timeout=cleanup_timeout_seconds
    )
    accounts_env = _accounts_env_file(accounts_env)
    runtime = current_runtime()
    shutdown = shutdown if shutdown is not None else runtime.shutdown
    # The submission gate must follow the coordinator this run drains on.
    runtime.active_shutdown = shutdown
    shutdown.bind(asyncio.get_running_loop())
    installed_signals: list[str] = []
    if install_signal_handlers:
        installed_signals = shutdown.install_signal_handlers()
    logger.info(
        "Starting live daemon",
        extra={
            "data": {
                "accounts_env": str(accounts_env),
                "shutdown_signals": installed_signals,
            }
        },
    )
    # The loss breaker resolves LOSS_BREAKER_* env file-first through the same
    # accounts file the daemon was started with; without this a per-account
    # override in a non-default --accounts-env file would be silently ignored.
    set_accounts_env_file(accounts_env)
    active_adapters: dict[str, BaseLiveAdapter] = {}
    active_listener_tasks: dict[str, asyncio.Task[None]] = {}
    scheduler = ServiceScheduler()
    loop_tasks: tuple[asyncio.Task[None], ...] = ()
    stop_waiter: asyncio.Task[None] | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    cleanup_ok = True
    startup_phase = True
    deployment_snapshot: list[LiveDeploymentConfig] = []
    try:
        # The shutdown waiter is created first so a signal that lands during
        # startup is acted on immediately: the startup work runs as its own task
        # and is cancelled, instead of the daemon finishing an unbounded start
        # before it notices the flag. (A startup thread already running cannot be
        # interrupted; the second signal's forced exit covers that.)
        stop_waiter = asyncio.create_task(shutdown.wait(), name="shutdown-waiter")
        startup_task = asyncio.create_task(
            _start_daemon_services(scheduler), name="daemon-startup"
        )
        started, _ = await asyncio.wait(
            {startup_task, stop_waiter}, return_when=asyncio.FIRST_COMPLETED
        )
        if startup_task in started:
            startup_task.result()  # re-raise a startup crash
        else:
            startup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await startup_task

        if not shutdown.requested:
            first_sync_complete = asyncio.Event()
            sync_task = asyncio.create_task(
                sync_deployments_loop(
                    active_adapters,
                    active_listener_tasks,
                    accounts_env=accounts_env,
                    deployment_snapshot=deployment_snapshot,
                    first_sync_complete=first_sync_complete,
                ),
                name="deployment-sync-loop",
            )
            service_sync_task = asyncio.create_task(
                # Read through the owning module, not this module's import
                # binding: tests stub the loop on ``daemon_supervisor``, and a
                # re-imported name here would let a stale patch run the real
                # 60 s tick.
                daemon_supervisor.sync_services_loop(scheduler),
                name="service-sync-loop",
            )
            balance_task = _start_balance_poller(active_adapters, deployment_snapshot)
            trailing_task = asyncio.create_task(
                run_trailing_stops_loop(
                    # A stop amendment is a broker mutation the shutdown drain must
                    # wait for, and must not start once the stop flag is set.
                    LiveTrailingStopManager(mutation_gate=_broker_mutation),
                    eligible_adapters=lambda: _trailing_eligible_adapters(
                        active_adapters
                    ),
                    current_deployments=lambda: list(deployment_snapshot),
                ),
                name="trailing-stops-loop",
            )
            commission_task = asyncio.create_task(
                _backfill_commissions_loop(active_adapters), name="commission-backfill"
            )
            reconciliation_task = asyncio.create_task(
                run_broker_reconciliation_loop(
                    active_adapters,
                    current_deployments=lambda: list(deployment_snapshot),
                    deployments_ready=first_sync_complete,
                ),
                name="broker-reconciliation",
            )
            internal_strategy_task = asyncio.create_task(
                run_internal_strategy_loop(
                    current_deployments=lambda: list(deployment_snapshot),
                    eligible_adapters=lambda: _trailing_eligible_adapters(
                        active_adapters
                    ),
                    submit_signal=_submit_internal_strategy_signal,
                    # The runner's pre-exit cancel of still-working entry
                    # orders is a broker mutation like a stop amendment: the
                    # drain waits for it and the stop flag refuses a new one.
                    mutation_gate=_broker_mutation,
                ),
                name="internal-strategy-loop",
            )
            # Protective-stop maintenance (expired DAY legs, Alpaca's ~90-day
            # aged-order cancels) can place, cancel and close orders, so it
            # runs under the same mutation gate as the trailing loop. Its
            # eligibility is its OWN helper - every ready adapter, demo or
            # real: this pass only restores or replaces protection an entry
            # already had, and the platform's real-money hard block is the
            # daemon-level refusal to construct a non-paper adapter, not
            # this filter. Reusing ``_trailing_eligible_adapters`` here
            # would leave real accounts with connect-time-only coverage -
            # positions would lose their stops at day 90 between restarts
            # once the platform block is lifted (maintainer decision).
            protective_maintenance_task = asyncio.create_task(
                run_protective_stop_maintenance_loop(
                    lambda: _protective_maintenance_eligible_adapters(
                        active_adapters
                    ),
                    mutation_gate=_broker_mutation,
                ),
                name="protective-stop-maintenance",
            )
            # Liveness file for the systemd watchdog timer (#304). It touches
            # one file from this event loop and nothing else: no broker, no
            # database, no trading state, and a write failure is swallowed
            # inside the loop, so it cannot change a trading decision or crash
            # the daemon. A dead process or a blocked loop stops beating.
            # Deliberately NOT in ``loop_tasks``: those are the supervised
            # trading loops (one ending is a daemon failure, and the shutdown
            # cleanup cancels them first). The beat must go on through the
            # graceful shutdown's bounded drain - a daemon that is still
            # draining is alive - and stops only after it, in ``finally``.
            heartbeat_task = asyncio.create_task(
                run_heartbeat_loop(), name="daemon-heartbeat"
            )
            loop_tasks = (
                sync_task,
                service_sync_task,
                balance_task,
                trailing_task,
                commission_task,
                reconciliation_task,
                internal_strategy_task,
                protective_maintenance_task,
            )
            startup_phase = False

            await supervise_loop_tasks(loop_tasks, stop_waiter, shutdown)
        if shutdown.requested:
            logger.info(
                "Live daemon shutting down",
                extra={"data": {"reason": shutdown.reason}},
            )
    except asyncio.CancelledError:
        logger.info("Live daemon cancelled")
        raise
    except Exception as exc:  # except-kind: money-decision
        # A startup failure (broken DB, bad config) propagates out of the
        # process entry as a bounded exit, not an unbounded interpreter
        # teardown - log one here so the alert sink can page on the very
        # failure an operator needs. A loop crash after startup gets its own
        # message: "failed to start" would misreport a daemon that ran.
        logger.exception(
            "Live daemon failed to start" if startup_phase else "Live daemon crashed"
        )
        with contextlib.suppress(Exception):  # except-kind: loop-survival - telemetry
            capture_exception(
                exc,
                service_name="live-runner",
                context={"component": "live_daemon", "phase": "run_daemon"},
            )
        raise
    finally:
        # Refuse new submissions on every exit path (crash, cancel, signal).
        shutdown.request("run_daemon_exit")
        if shutdown is not runtime.shutdown:
            # An injected coordinator gates this run, but
            # ``runtime.active_shutdown`` is restored to the process-wide
            # one below - and whatever reaches the submission gate after
            # that consults it. Without the same verdict here a signal
            # that was already refused by this run's coordinator could
            # slip through the process gate and reach the broker while the
            # daemon is on its way out. ``bind`` clears the flag for the
            # next run, so this cannot leak into one.
            runtime.shutdown.request("run_daemon_exit")
        if stop_waiter is not None and not stop_waiter.done():
            stop_waiter.cancel()
        try:
            cleanup_ok = await shutdown_cleanup(
                loop_tasks=loop_tasks,
                active_listener_tasks=active_listener_tasks,
                active_adapters=active_adapters,
                scheduler=scheduler,
                shutdown=shutdown,
                drain_timeout=drain_timeout_seconds,
                cleanup_timeout=cleanup_timeout_seconds,
            )
        finally:
            # The beat outlives the drain (a daemon still draining is alive) but
            # must not outlive the run, whatever the cleanup did.
            if heartbeat_task is not None:
                await stop_heartbeat(heartbeat_task)
        shutdown.restore_signal_handlers()
        # Only after the cleanup has awaited every in-flight submission's
        # ``_end_submission``: the last submission of this run must still be
        # accounted on the coordinator this run used, not on the process one.
        runtime.active_shutdown = runtime.shutdown
        logger.info(
            "Stopping live daemon",
            extra={
                "data": {
                    "active_listener_tasks": len(active_listener_tasks),
                    "cleanup_ok": cleanup_ok,
                }
            },
        )
    return EXIT_OK if cleanup_ok else EXIT_CLEANUP_TIMEOUT


async def run_daemon(
    *,
    accounts_env: Path | str | None = None,
    shutdown: ShutdownCoordinator | None = None,
    install_signal_handlers: bool = True,
    drain_timeout_seconds: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
    cleanup_timeout_seconds: float | None = None,
    worker_join_timeout_seconds: float | None = None,
) -> int:
    """Run the live daemon under the single-instance lock (#310).

    The lock is acquired here, before the first database touch and every broker connect (both
    happen inside ``_run_daemon_locked``), so a second daemon is refused with a
    ``SingleInstanceError`` instead of running the schema and data migrations underneath a running
    build - the 2026-11-21 incident, where a ``--help`` invocation started a second daemon that
    migrated the live database under the old one. The operating system owns the lock and releases
    it when this process exits, including on SIGKILL, so a killed daemon never blocks a restart. On
    a clean exit the daemon joins its worker threads first, so it never releases the lock while its
    own database work is still in flight either; if that join is interrupted or does not finish
    inside ``WORKER_JOIN_TIMEOUT_SECONDS``, the process keeps the lock and the OS releases it on
    death. Joining shuts the loop's default executor down - as :func:`asyncio.run` does at exit
    anyway - so an embedder must give each daemon run its own event loop.

    Returns the exit code ``_run_daemon_locked`` reports: ``EXIT_OK`` or
    ``EXIT_CLEANUP_TIMEOUT``. SIGINT/SIGTERM are handled by the shutdown
    coordinator inside ``_run_daemon_locked`` (unless ``install_signal_handlers``
    is false, e.g. in tests that drive the coordinator directly).
    """
    # Runtime init and the alert sink come first: every refusal below -
    # a bad budget, an unverifiable worker join, an unresolvable DATABASE_URL,
    # a held single-instance lock - must page through the ops channel, not
    # just reach the journal. ``initialize_runtime`` is cheap and idempotent;
    # ``install_alert_sink`` only reads the environment and attaches a log
    # handler, so running them before validation changes nothing for a start
    # that succeeds.
    initialize_runtime()
    # Ops alert channel (#304): ERROR records and explicit `alert=` records are
    # pushed to OPS_ALERT_WEBHOOK_URL when configured; unset disables it and the
    # daemon behaves exactly as before. Installed here rather than at import so
    # tools that merely import daemon helpers (--help, smoke scripts, tests)
    # stay free of the worker thread and webhook side effects. Fire-and-forget:
    # it cannot block or raise into the trading paths. The scope wraps the
    # single-instance lock too, so a lock refusal or a WorkerJoinTimeout ERROR
    # is flushed like every other daemon failure (#313).
    install_alert_sink()
    try:
        # Before anything runs: a budget override that cannot honour the
        # documented worst case fails here, never inside the shutdown ``finally``
        # where it would mask an in-flight crash's verdict. Every refusal
        # below sits inside this try so the alert sink flush in the outer
        # ``finally`` still delivers the ERROR record - a refusal that
        # pages nowhere is a refusal nobody sees.
        try:
            validate_shutdown_budgets(
                drain_timeout=drain_timeout_seconds,
                cleanup_timeout=cleanup_timeout_seconds,
                worker_join_timeout=worker_join_timeout_seconds,
            )
        except Exception as exc:  # except-kind: propagate - startup refusal, logged then re-raised
            logger.error("Refusing to start: %s", exc)
            raise
        # ``join_default_executor`` reads the loop's ``_default_executor`` at
        # shutdown and fails closed when it is absent - refuse a loop whose
        # workers cannot be verified once at boot, before the lock.
        try:
            require_verifiable_worker_join()
        except Exception as exc:  # except-kind: propagate - startup refusal, logged then re-raised
            logger.error("Refusing to start: %s", exc)
            raise
        try:
            lock_path = daemon_lock_path()
        except DatabaseFileUnresolvableError as exc:
            # Fail closed (G21): a DATABASE_URL that names no file unambiguously
            # has no lock to take, and guessing one would exclude nobody.
            logger.error("Refusing to start: %s", exc)
            raise
        lock = SingleInstanceLock(lock_path)
        try:
            lock.acquire()
        except SingleInstanceError:
            logger.error(
                "Refusing to start: another live daemon holds the single-instance lock %s",
                lock.lock_path,
            )
            raise
        try:
            exit_code = await _run_daemon_locked(
                accounts_env=accounts_env,
                shutdown=shutdown,
                install_signal_handlers=install_signal_handlers,
                drain_timeout_seconds=drain_timeout_seconds,
                cleanup_timeout_seconds=cleanup_timeout_seconds,
            )
        finally:
            joined = True
            try:
                # Join the daemon's worker threads before the lock goes: an `asyncio.to_thread` body
                # that is still writing (the startup discovery, a loop iteration's database work)
                # outlives its cancelled await, and a daemon that released the lock while its own
                # thread was still writing would hand the next daemon exactly the overlap this lock
                # exists to prevent.
                #
                # The join is bounded (``worker_join_timeout_seconds``) and synchronous: an
                # await could be interrupted by the next cancellation and abandoned, and a
                # stop whose in-flight database work cannot finish must not hand the lock on.
                # Blocking the loop thread here cannot deadlock - none of the daemon's worker
                # functions calls back into the loop.
                join_default_executor(
                    WORKER_JOIN_TIMEOUT_SECONDS
                    if worker_join_timeout_seconds is None
                    else worker_join_timeout_seconds
                )
                # ``executor.shutdown(wait=True)`` ran on the joiner thread, so the executor is
                # closed but still attached as the loop's default: the next ``to_thread`` on this
                # loop would fail with "cannot schedule new futures after shutdown". Detach it -
                # the loop creates a fresh one on demand - so a caller whose loop outlives this run
                # (a test, an embedder) keeps working.
                with contextlib.suppress(AttributeError):
                    asyncio.get_running_loop()._default_executor = None  # type: ignore[attr-defined]
            except BaseException:  # except-kind: money-decision - keeps the lock on exit
                # Interrupted mid-join (a signal, a KeyboardInterrupt), or the join budget expired
                # with a worker still running. Releasing now would hand the next daemon the overlap
                # this lock exists to prevent, so the process keeps the lock and the OS releases it
                # when the process dies. The lock is anchored to the process here: the coroutine
                # frame, the task and the traceback that held the last reference all die with this
                # exception, and garbage collection would otherwise close the descriptor and release
                # the OS lock while the workers still write.
                joined = False
                keep_for_process_lifetime(lock)
                # The join gave up or was interrupted, so abandoned threads may still be in the
                # executor and the pieces of the interpreter that wait for them are still armed:
                # `asyncio.run` would spend its own 300s budget closing this loop and the
                # interpreter's exit would then join the same threads with no budget at all.
                # Detaching the executor is what `EventLoop.close()` does too, and it is what
                # makes leaving the process the caller's job (`daemon_cli` exits 4 on a
                # WorkerJoinTimeout) rather than the interpreter's. The ignore is exact:
                # `_default_executor` is a CPython private attribute `AbstractEventLoop` does
                # not declare (a foreign loop simply has none to detach, which the suppress
                # below already tolerates).
                with contextlib.suppress(AttributeError):
                    asyncio.get_running_loop()._default_executor = None  # type: ignore[attr-defined]
                raise
            finally:
                if joined:
                    lock.release()
        return exit_code
    finally:
        # Flush queued alerts (bounded): the shutdown/crash/startup-failure
        # ERROR records are the ones most likely to be sitting in the queue.
        # Covers startup failures and lock refusals too, where the task-cleanup
        # finally inside ``_run_daemon_locked`` never ran.
        with contextlib.suppress(Exception):  # except-kind: loop-survival - exit path
            close_alert_sink(timeout=SHUTDOWN_FLUSH_SECONDS)


def _crash_exit_code(exc: BaseException) -> int:
    """The code the interpreter itself would have used for this exception.

    ``main`` leaves through ``os._exit``, which runs no ``sys.excepthook``, so
    the number has to be produced here rather than inherited: a Ctrl-C that
    landed before the shutdown handler was installed (during start-up) is still
    reported as 130, the same 128+SIGINT the interpreter gives an unhandled
    ``KeyboardInterrupt``, and every other crash keeps the 1 it always had.
    """
    return FORCED_EXIT_CODE if isinstance(exc, KeyboardInterrupt) else EXIT_CRASH


def _leave_the_process(exit_code: int) -> None:
    """Flush what has to reach the outside world, then leave with ``exit_code``.

    The daemon leaves the process this way on every path - a clean shutdown, a
    timed-out phase and a crash alike - rather than letting the interpreter finish
    on its own, because the teardown that would run next joins every thread the
    daemon left alive and that join has no deadline:

    * ``concurrent.futures.thread._python_exit`` joins every live executor worker,
      and a worker running a broker request - an Alpaca REST call, a balance
      poll - is cancelled at the await but never at the call, so a task that
      *honoured* its cancel still leaves one running. A clean shutdown reports
      ``EXIT_OK`` in milliseconds and then waits out the broker's own timeout.
    * ``threading`` joins every non-daemon thread, which is what Twisted's reactor
      pool workers are when the release above was abandoned.

    Either wait is past the unit's ``TimeoutStopSec``, so systemd would report the
    SIGKILL it sent itself instead of the exit code - the code an operator needs
    when a broker outcome was left unknown. Flushing first is what ``os._exit``
    skips: the log handlers, and the Sentry queue (bounded, and counted in the
    exit window the runbook publishes).

    The cost is real and is the reason this is a maintainer decision: no
    interpreter teardown ever runs for the live daemon, so no ``atexit`` hook, no
    ``__del__``, no second pass of generator finalisation. Everything the daemon
    needs on the way out is already closed by the bounded shutdown above.

    The order of the tail is the contract: the bounded Sentry flush runs while
    the log handlers are still open - its own failure is a log record - then
    the handlers, then the standard streams, because ``os._exit`` skips every
    flush the interpreter would have done and a traceback or print still
    buffered at this point would be lost with the process.
    """
    flush_sentry(SENTRY_FLUSH_TIMEOUT_SECONDS)
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):  # except-kind: loop-survival - exit path
            stream.flush()
    os._exit(exit_code)



def main() -> None:
    """Run the daemon and report its exit code, never past the shutdown budget.

    The loop is run by hand rather than by ``asyncio.run`` because of how
    ``asyncio.run`` closes a loop whose coroutine has returned: it cancels every
    task still on the loop and gathers those cancels with no deadline, then joins
    the loop's default executor. Both are unbounded, and the bounded shutdown
    feeds both of them: a loop task that ignored the cancels the cleanup already
    gave up on, and a broker request the drain did not cover (already handed to a
    ``to_thread`` worker, which no cancel can stop). The exit code that says a
    broker outcome was left unknown would then arrive only after the unit file's
    ``TimeoutStopSec``, so systemd reports the SIGKILL it sent itself instead -
    hence ``close_the_loop_bounded`` in place of that close.

    The tail is then left immediately, through ``_leave_the_process``, on every
    path: bounding the close is not enough, because the close only reports what
    is unfinished *on the loop*. A task that awaited a ``to_thread`` call reports
    nothing unfinished when it is cancelled and leaves the worker thread running,
    and a reactor release that timed out leaves Twisted's non-daemon pool workers
    behind; the interpreter would join both at its own pace.

    A crashed daemon logs its traceback here and exits ``EXIT_CRASH`` instead of
    re-raising: the interpreter's traceback dump is part of the teardown this
    skips, and an operator acts on that traceback, so it is written explicitly -
    before the handlers are closed - rather than lost with the rest.
    """
    initialize_runtime()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    exit_code = EXIT_OK
    exit_path_clean = True
    crashed: BaseException | None = None
    try:
        exit_code = loop.run_until_complete(run_daemon()) or EXIT_OK
        exit_path_clean = loop.run_until_complete(
            close_the_loop_bounded(EXIT_PATH_TIMEOUT_SECONDS)
        )
    except BaseException as exc:  # except-kind: loop-survival - the bounded tail still runs
        # A crashed run leaves exactly the leftovers above, so the tail it gets
        # is the bounded one; the exception itself is reported below.
        crashed = exc
        with contextlib.suppress(BaseException):  # except-kind: loop-survival - exit path
            exit_path_clean = loop.run_until_complete(
                close_the_loop_bounded(EXIT_PATH_TIMEOUT_SECONDS)
            )
    finally:
        # The daemon owns this loop for the process lifetime: no other code may
        # run on a loop the daemon is about to close.
        asyncio.set_event_loop(None)
        loop.close()
    if crashed is not None:
        if isinstance(
            crashed,
            (
                SingleInstanceError,
                WorkerJoinTimeout,
                WorkerJoinUnsupportedError,
                DatabaseFileUnresolvableError,
                ShutdownBudgetError,
            ),
        ):
            # Not a crash: the caller maps these to their own exit codes
            # (``daemon_cli``: 3 for a held lock, 4 for an incomplete worker
            # join, 5 for a DATABASE_URL that names no unambiguous SQLite
            # file, a loop whose workers cannot be verified, or a shutdown
            # budget that cannot honour the documented worst case). The
            # bounded close above already ran, so re-raising here cannot
            # strand the loop's leftovers on the interpreter.
            raise crashed
        # Before the flush, because ``logging.shutdown`` closes the handlers and
        # ``os._exit`` runs no ``sys.excepthook``: without this line a crashed
        # daemon would exit ``1`` in silence.
        crash_code = _crash_exit_code(crashed)
        logger.error(
            "The live daemon crashed; exiting immediately without interpreter "
            "teardown",
            exc_info=crashed,
            extra={"data": {"exit_code": crash_code}},
        )
        _leave_the_process(crash_code)
    # Whatever the verdict, ``_leave_the_process`` runs next: a bounded close does
    # not make the interpreter's teardown safe to wait for. What was left behind
    # gets one line each, because this is the end of the log an operator reads -
    # and the reactor release that timed out is one of those leftovers, recorded
    # by the phase that gave up on it.
    if current_runtime().shutdown.reactor_release_abandoned:
        logger.error(
            "Leaving immediately: the reactor release was abandoned, so Twisted's "
            "pool workers may still be alive",
            extra={"data": {"exit_code": exit_code}},
        )
    if not exit_path_clean:
        logger.error(
            "Leaving immediately: the exit path could not account for everything "
            "left on the loop",
            extra={"data": {"exit_code": exit_code}},
        )
    _leave_the_process(exit_code)
