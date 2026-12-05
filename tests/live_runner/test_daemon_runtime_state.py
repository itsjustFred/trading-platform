"""Characterization tests for the daemon's process-global mutable state (G28).

``live_runner.daemon`` keeps mutable process state (the cTrader auth-block sets,
the STOPPED pending-cancel pass counter and the shutdown coordinators) that is
moving into ``live_runner.runtime.DaemonRuntime``. These tests pin the
*observable* behaviour of that state - which accounts get skipped, when a block
is cleared, how the pending-cancel escalation logs, and which coordinator the
submission gate follows - through seams that exist both before and after the
move: ``_block_ctrader_account``, ``_clear_ctrader_blocked_state``,
``_refresh_ctrader_blocked_state_for_accounts``,
``_ensure_adapter_for_active_account``, ``_enforce_stopped_deployments``,
``_begin_submission``/``_end_submission`` and ``run_daemon``. They must pass on
main and after the refactor unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import live_runner.daemon as daemon
from live_runner.base_adapter import ControlOutcome
from live_runner.ctrader_adapter import CTraderAuthTerminalError
from live_runner.deployments_store import (
    get_live_deployment,
    update_live_deployment_status,
)
from live_runner.runtime import current_runtime
from live_runner.shutdown import ShutdownCoordinator
from shared.db import core as _db_core
from shared.models import LiveAccountConfig

ACCOUNTS_ENV = Path(__file__).resolve().parents[2] / ".accounts.env"
DEPLOYMENT_ID = "33333333-3333-3333-3333-333333333333"
ACCOUNT_ID = "acc-char-1"

CTRADER_ENV = {
    "CTRADER_APP_ID": "app",
    "CTRADER_APP_SECRET": "secret",
    "CTRADER_ACCESS_TOKEN": "token-1",
}


def _live_logger_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Records of ``trading.live-runner``; its logger does not propagate."""
    return [r for r in caplog.records if r.name == "trading.live-runner"]


def _unknown_account_refusal_logged(
    caplog: pytest.LogCaptureFixture, account_id: str
) -> bool:
    """Probe the auth-block skip: an *unblocked* unknown account reaches the
    lookup and logs the refusal; a blocked one returns before it, silently."""
    live_logger = logging.getLogger("trading.live-runner")
    live_logger.addHandler(caplog.handler)
    caplog.set_level(logging.ERROR, logger="trading.live-runner")
    try:
        asyncio.run(
            daemon._ensure_adapter_for_active_account(
                account_id,
                {},
                {},
                accounts_env_values={},
            )
        )
    finally:
        live_logger.removeHandler(caplog.handler)
    return any(
        "unknown account" in record.getMessage()
        for record in _live_logger_records(caplog)
    )


def test_terminal_auth_error_blocks_the_account_and_skips_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    account_id = "char-acct-terminal"
    try:
        daemon._block_ctrader_account(
            account_id, CTraderAuthTerminalError("Trading account is not authorized")
        )
        # Blocked: the adapter-ensure path returns before the account lookup,
        # so the unknown-account refusal is never logged for it.
        assert not _unknown_account_refusal_logged(caplog, account_id)
    finally:
        daemon._clear_ctrader_blocked_state(account_id)


def test_transient_auth_error_does_not_block_the_account(
    caplog: pytest.LogCaptureFixture,
) -> None:
    account_id = "char-acct-transient"
    daemon._block_ctrader_account(account_id, RuntimeError("Connection timeout"))
    try:
        # Not blocked: the same probe reaches the lookup and logs the refusal.
        assert _unknown_account_refusal_logged(caplog, account_id)
    finally:
        daemon._clear_ctrader_blocked_state(account_id)


def test_credential_change_clears_the_block_and_same_credentials_keep_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    account_id = "char-acct-rotate"
    accounts = [LiveAccountConfig(id=account_id, broker="ctrader", name="Demo")]
    try:
        # First sighting records the credential signature; no change reported.
        assert daemon._refresh_ctrader_blocked_state_for_accounts(
            accounts, CTRADER_ENV
        ) == set()
        daemon._block_ctrader_account(
            account_id, CTraderAuthTerminalError("bad token")
        )

        # Unrelated env churn keeps the same credential signature: still blocked.
        assert daemon._refresh_ctrader_blocked_state_for_accounts(
            accounts, {**CTRADER_ENV, "DISCORD_BOT_TOKEN": "new"}
        ) == set()
        assert not _unknown_account_refusal_logged(caplog, account_id)

        # A real credential rotation reports the account and clears the block.
        assert daemon._refresh_ctrader_blocked_state_for_accounts(
            accounts, {**CTRADER_ENV, "CTRADER_ACCESS_TOKEN": "token-2"}
        ) == {account_id}
        assert _unknown_account_refusal_logged(caplog, account_id)
    finally:
        daemon._clear_ctrader_blocked_state(account_id)


# ─── pending-cancel passes ────────────────────────────────────────────────────


@dataclass
class _PendingCancelAdapter:
    """Broker stand-in whose order cancel stays ``pending_cancel``."""

    cancel_outcome: ControlOutcome = field(
        default_factory=lambda: ControlOutcome(
            completed=1, pending_cancel=("entry-1",)
        )
    )
    supports_cancel_orders: bool = True
    supports_flatten: bool = True
    calls: list[str] = field(default_factory=list)

    async def cancel_open_orders(self) -> ControlOutcome:
        self.calls.append("cancel")
        return self.cancel_outcome

    async def close_all_positions(self) -> ControlOutcome:
        self.calls.append("flatten")
        return ControlOutcome(completed=1)

    async def cancel_orphaned_protections(self) -> ControlOutcome:
        self.calls.append("orphan")
        return ControlOutcome(completed=1)


def _seed_stopped(database: Any) -> None:
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(
            database.LiveAccountModel(
                id=ACCOUNT_ID,
                broker="ctrader",
                name="demo",
                is_demo=True,
            )
        )
        session.add(
            database.LiveDeploymentModel(
                id=DEPLOYMENT_ID,
                strategy_name="char::strategy",
                account_id=ACCOUNT_ID,
                symbols_json=["AAPL"],
                timeframe="1h",
                status="STOPPED",
            )
        )
        session.commit()


def _deployment(database: Any):
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    return deployment


def _enforce(database: Any, adapter: _PendingCancelAdapter) -> set[str]:
    ledger: set[str] = set()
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


def _stamped(database: Any) -> bool:
    return get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at is not None


def _pending_cancel_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in _live_logger_records(caplog)
        if "pending_cancel" in r.getMessage()
    ]


def _run_enforcement_passes(
    database: Any, adapter: _PendingCancelAdapter, passes: int
) -> None:
    for _ in range(passes):
        _enforce(database, adapter)


def test_pending_cancel_passes_warn_then_escalate_without_stamping(
    isolated_db_sandbox: Any, caplog: pytest.LogCaptureFixture
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed_stopped(database)
    adapter = _PendingCancelAdapter()
    limit = daemon.PENDING_CANCEL_ESCALATION_PASSES

    live_logger = logging.getLogger("trading.live-runner")
    live_logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING, logger="trading.live-runner")
    try:
        _run_enforcement_passes(database, adapter, limit - 1)
        assert not [r for r in _pending_cancel_records(caplog) if r.levelname == "ERROR"]
        _run_enforcement_passes(database, adapter, 1)
    finally:
        live_logger.removeHandler(caplog.handler)
        # Leave no counter behind for other tests: an empty deployment list
        # prunes every tracked id.
        asyncio.run(
            daemon._enforce_stopped_deployments([], {}, already_enforced=set())
        )

    records = _pending_cancel_records(caplog)
    assert len(records) == limit
    assert all(r.levelname == "WARNING" for r in records[:-1])
    assert records[-1].levelname == "ERROR"
    assert adapter.calls == ["cancel", "flatten", "orphan"] * limit
    assert not _stamped(database)


def test_pending_cancel_counter_clears_once_cancels_settle(
    isolated_db_sandbox: Any,
) -> None:
    """A clean enforcement pass drops the deployment's pending-cancel count.

    The count belongs to one stuck-cancel episode: once the cancels settle the
    deployment is stamped enforced, and a later STOPPED episode must start at
    pass 1 rather than inheriting the old count.
    """
    database, _, _ = isolated_db_sandbox
    _seed_stopped(database)
    adapter = _PendingCancelAdapter()
    _run_enforcement_passes(database, adapter, 3)
    assert current_runtime().pending_cancel_passes.get(DEPLOYMENT_ID) == 3

    adapter.cancel_outcome = ControlOutcome(completed=1)
    _enforce(database, adapter)

    assert _stamped(database), "the clean pass must complete enforcement"
    assert DEPLOYMENT_ID not in current_runtime().pending_cancel_passes


def test_pending_cancel_counter_resets_when_deployment_leaves_stopped(
    isolated_db_sandbox: Any, caplog: pytest.LogCaptureFixture
) -> None:
    database, _, _ = isolated_db_sandbox
    _seed_stopped(database)
    adapter = _PendingCancelAdapter()

    live_logger = logging.getLogger("trading.live-runner")
    live_logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING, logger="trading.live-runner")
    try:
        _run_enforcement_passes(database, adapter, 3)
        update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")
        _enforce(database, adapter)
        update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
        caplog.clear()
        # A full fresh escalation: the first ``limit - 1`` passes warn and
        # only the last errors. If the old count of 3 were kept, the third
        # pass here would already be an ERROR.
        _run_enforcement_passes(
            database, adapter, daemon.PENDING_CANCEL_ESCALATION_PASSES
        )
    finally:
        live_logger.removeHandler(caplog.handler)
        asyncio.run(
            daemon._enforce_stopped_deployments([], {}, already_enforced=set())
        )

    # A later STOPPED episode starts from pass 1 and escalates only after a
    # full count of fresh passes.
    records = _pending_cancel_records(caplog)
    assert len(records) == daemon.PENDING_CANCEL_ESCALATION_PASSES
    assert all(r.levelname == "WARNING" for r in records[:-1])
    assert records[-1].levelname == "ERROR"
    assert not _stamped(database)


# ─── shutdown coordination ────────────────────────────────────────────────────


def _gate_open() -> bool:
    """One balanced probe of the submission gate the order path consults."""
    if daemon._begin_submission():
        daemon._end_submission()
        return True
    return False


def test_run_daemon_gates_submissions_on_the_injected_coordinator(
    isolated_db_sandbox: Any,
) -> None:
    """``run_daemon(shutdown=...)`` swaps the active coordinator for the run.

    While the run is live the submission gate follows the injected coordinator:
    requesting shutdown on it refuses new broker work. Afterwards the gate is
    restored to the process-wide coordinator - which this run also marked
    ``run_daemon_exit``, so it stays closed.
    """
    _database, _, _ = isolated_db_sandbox
    _db_core.init_db()
    coordinator = ShutdownCoordinator(
        force_exit_fn=lambda code: pytest.fail("forced exit")
    )

    async def _probe() -> int:
        task = asyncio.get_running_loop().create_task(
            daemon.run_daemon(
                accounts_env=ACCOUNTS_ENV,
                shutdown=coordinator,
                install_signal_handlers=False,
                drain_timeout_seconds=1.0,
                cleanup_timeout_seconds=1.0,
            )
        )
        # The swap runs just before ``bind``, and both complete before the
        # daemon next yields to the loop, so a bound event proves the swap
        # already happened.
        for _ in range(200):
            if coordinator._event is not None:
                break
            await asyncio.sleep(0.05)
        else:
            task.cancel()
            raise AssertionError("run_daemon never bound the injected coordinator")
        assert _gate_open() is True
        coordinator.request("SIGTERM")
        assert _gate_open() is False
        return await asyncio.wait_for(task, timeout=30)

    assert asyncio.run(_probe()) == daemon.EXIT_OK
    assert coordinator.requested is True
    # The gate is back on the process-wide coordinator, which this run's exit
    # also marked ``run_daemon_exit`` - so it stays closed.
    assert current_runtime().active_shutdown is current_runtime().shutdown
    assert _gate_open() is False
