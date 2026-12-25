"""Periodic broker reconciliation (#303): ledger vs broker, fail closed, no flap."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

import viewer.routers.live
from live_runner.base_adapter import BrokerOrderView, ProtectiveStop
from live_runner.broker_reconciliation import (
    MAX_POSITION_RESOLVER_LOOKUPS,
    POSITION_READ_IN_FLIGHT_MAX_PASSES,
    POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS,
    AccountReconciliationReport,
    BrokerReconciliationConfig,
    BrokerReconciliationManager,
    BrokerStateSnapshot,
    _confirmed_position_drift,
    _finding,
    load_reconciliation_report,
)
from live_runner.control_state import (
    list_live_control_audit,
    live_deployment_entries_halted,
    resume_live_deployment_entries_halt,
    set_live_deployment_entries_halt,
)
from live_runner.deployments_store import (
    ENTRIES_HALT_SETTINGS_KEY,
    claim_live_deployment_submission,
    get_live_deployment,
    release_live_deployment_submission,
    update_live_deployment_status,
)
from live_runner.ledger.store import (
    save_live_execution,
    save_live_signal,
)
from shared.models import LiveDeploymentConfig, LiveExecution
from tests.builders import make_live_deployment, make_live_signal
from tests.conftest import seed_live_deployments
from tests.helpers.adapter import FakeLiveAdapter

ACCOUNT_ID = "acct-recon"
DEPLOYMENT_ID = str(uuid4())


class FakeAdapter(FakeLiveAdapter):
    broker_name = "fake"
    # The reconciler only trusts protective-stop listings from adapters that
    # declare stop-amendment capability (cTrader deliberately does not, #168).
    supports_stop_amendment = True

    def __init__(
        self,
        *,
        positions=None,
        orders=None,
        stops=None,
        stops_supported=True,
        positions_error=None,
        orders_error=None,
    ) -> None:
        super().__init__()
        self.positions = list(positions or [])
        self.orders = list(orders or [])
        self.stops = list(stops or [])
        self.stops_supported = stops_supported
        self.positions_error = positions_error
        self.orders_error = orders_error

    async def get_positions(self):
        if self.positions_error is not None:
            raise self.positions_error
        return list(self.positions)

    async def list_reconciliation_orders(self):
        if self.orders_error is not None:
            raise self.orders_error
        return list(self.orders)

    async def list_protective_stops(self):
        if not self.stops_supported:
            raise NotImplementedError("no protective stops")
        return list(self.stops)

    def position_qty_tolerance(self, symbol: str) -> float:
        return 1e-9


def _deployment(
    *, status: str = "ACTIVE", settings: dict | None = None, deployment_id: str = DEPLOYMENT_ID
) -> LiveDeploymentConfig:
    return make_live_deployment(
        id=UUID(deployment_id),
        strategy_name="recon-strategy",
        account_id=ACCOUNT_ID,
        symbols=["AAPL"],
        timeframe="1m",
        status=status,  # type: ignore[arg-type]
        settings=settings or {},
    )


def _seed_db(database, deployment_id: str = DEPLOYMENT_ID) -> None:
    seed_live_deployments(database, [deployment_id], account_id=ACCOUNT_ID)
    update_live_deployment_status(deployment_id, "ACTIVE")


def _fill(signal_id: str, *, broker_order_id: str, qty: float) -> None:
    save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=100.0,
            filled_qty=qty,
            commission=0.0,
            timestamp=datetime.now(timezone.utc),
            broker_order_id=broker_order_id,
        )
    )


def _manager(tmp_path: Path, halted: list[str]) -> BrokerReconciliationManager:
    async def halt(deployment_id: str, detail: dict) -> None:
        halted.append(deployment_id)
        set_live_deployment_entries_halt(deployment_id, detail)

    return BrokerReconciliationManager(
        report_path=tmp_path / "report.json", halt_entries=halt
    )


def _reconcile(manager: BrokerReconciliationManager, deployments, adapters):
    return asyncio.run(manager.reconcile_once(deployments, adapters))


#: How long a wedged read blocks if the test never releases it. A test releases it
#: once its passes are done, so only a pass that waits for the read gets this far.
_WEDGE_BACKSTOP_SECONDS = 30.0


def _run_then_release(passes, release: threading.Event):
    """Run ``passes``, then free the worker thread a wedged read is blocking.

    ``asyncio.run`` joins the executor's threads on the way out, so a read that is
    still wedged when the passes return would cost its full wait there.
    """

    async def _main():
        try:
            return await passes
        finally:
            release.set()

    return asyncio.run(_main())


def test_clean_account_reconciles_and_writes_report(isolated_db, tmp_path) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-1", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-1", qty=10.0)

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 10.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    reports = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    report = reports[ACCOUNT_ID]
    assert report.ok is True
    assert report.findings == ()
    assert halted == []
    assert get_live_deployment(DEPLOYMENT_ID).status == "ACTIVE"
    assert ENTRIES_HALT_SETTINGS_KEY not in (get_live_deployment(DEPLOYMENT_ID).settings or {})
    payload = json.loads(manager.report_path.read_text())
    assert payload["accounts"][ACCOUNT_ID]["ok"] is True


def test_position_mismatch_halts_entries_only_after_two_consecutive_passes(
    isolated_db, tmp_path, caplog
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-1", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-1", qty=10.0)

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 9.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    with caplog.at_level("WARNING"):
        first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert first[ACCOUNT_ID].consecutive_mismatches == 1
    assert first[ACCOUNT_ID].entries_halted_deployment_ids == ()
    assert second[ACCOUNT_ID].consecutive_mismatches == 2
    assert second[ACCOUNT_ID].entries_halted_deployment_ids == (DEPLOYMENT_ID,)
    assert halted == [DEPLOYMENT_ID]
    # The halt is entry-only: the deployment stays ACTIVE so exits, in-flight
    # orders and trailing stops keep working.
    current = get_live_deployment(DEPLOYMENT_ID)
    assert current.status == "ACTIVE"
    assert (current.settings or {}).get(ENTRIES_HALT_SETTINGS_KEY, {}).get("by") == (
        "broker_reconciliation"
    )
    assert any(
        getattr(record, "data", {}).get("alert") == "broker_reconciliation_mismatch"
        for record in caplog.records
    )
    audit_actions = {row["action"] for row in list_live_control_audit(target_id=DEPLOYMENT_ID)}
    assert "broker_reconciliation_entries_halt" in audit_actions


def test_clean_pass_resets_the_mismatch_streak(isolated_db, tmp_path) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-1", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-1", qty=10.0)

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 9.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    adapter.positions = [{"symbol": "AAPL", "qty": 10.0}]
    clean = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    adapter.positions = [{"symbol": "AAPL", "qty": 9.0}]
    again = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert clean[ACCOUNT_ID].ok is True
    assert clean[ACCOUNT_ID].consecutive_mismatches == 0
    assert again[ACCOUNT_ID].consecutive_mismatches == 1
    assert halted == []


def test_unreadable_broker_state_is_a_mismatch_and_halts_after_threshold(
    isolated_db, tmp_path
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment = _deployment()
    adapter = FakeAdapter(positions_error=RuntimeError("broker down"))
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert first[ACCOUNT_ID].unreadable is True
    assert second[ACCOUNT_ID].entries_halted_deployment_ids == (DEPLOYMENT_ID,)
    assert halted == [DEPLOYMENT_ID]


def test_missing_working_order_and_untracked_order_are_findings(
    isolated_db, tmp_path
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-expected", "qty": 10.0},
        )
    )
    assert signal_id

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[],
        orders=[
            BrokerOrderView(
                order_id="ord-stray",
                client_order_id="",
                symbol="AAPL",
                side="buy",
                qty=1.0,
                order_type="limit",
                protection=False,
            )
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    kinds = {finding.kind for finding in report[ACCOUNT_ID].findings}

    assert "missing_working_order" in kinds
    assert "untracked_working_order" in kinds


def test_missing_protective_stop_is_a_finding(isolated_db, tmp_path) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-1", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-1", qty=10.0)

    deployment = _deployment()
    adapter = FakeAdapter(positions=[{"symbol": "AAPL", "qty": 10.0}], stops=[])
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert {finding.kind for finding in report[ACCOUNT_ID].findings} == {
        "position_without_protective_stop"
    }


def test_load_reconciliation_report_reads_written_payload(tmp_path) -> None:
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"generated_at": "now", "accounts": {"a": {"ok": True}}}))
    payload = load_reconciliation_report(path)
    assert payload["accounts"]["a"]["ok"] is True
    assert load_reconciliation_report(tmp_path / "missing.json") == {
        "generated_at": None,
        "accounts": {},
    }


def test_reconciliation_endpoint_returns_read_only_report(viewer_client, monkeypatch) -> None:
    payload = {"generated_at": "now", "accounts": {ACCOUNT_ID: {"ok": True}}}
    monkeypatch.setattr(viewer.routers.live, "load_reconciliation_report", lambda: payload)
    response = viewer_client.get("/api/live/reconciliation")
    assert response.status_code == 200
    assert response.json() == payload


def _unfilled_signal(
    deployment_id: str,
    *,
    broker_order_id: str,
    timestamp: datetime | None = None,
    symbol: str = "AAPL",
) -> str:
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=deployment_id,
            symbol=symbol,
            action="buy",
            theoretical_price=100.0,
            timestamp=timestamp or datetime.now(timezone.utc),
            metadata={"broker_order_id": broker_order_id, "qty": 10.0},
        )
    )
    return signal_id


def test_refused_delete_endpoint_preserves_the_entries_halt(isolated_db) -> None:
    """The endpoint's status rollback is not an operator resume (#303)."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _unfilled_signal(DEPLOYMENT_ID, broker_order_id="ord-delete")
    set_live_deployment_entries_halt(
        DEPLOYMENT_ID,
        {"by": "broker_reconciliation", "at": "now", "account_id": ACCOUNT_ID},
    )

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main

    response = TestClient(viewer_main.app).delete(
        f"/api/live/deployments/{DEPLOYMENT_ID}"
        f"?confirm_deployment_id={DEPLOYMENT_ID}"
    )

    assert response.status_code == 409, response.text
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    assert deployment.status == "ACTIVE"
    assert (deployment.settings or {}).get(ENTRIES_HALT_SETTINGS_KEY, {}).get(
        "by"
    ) == "broker_reconciliation"


def test_historical_unfilled_order_is_not_expected(isolated_db, tmp_path) -> None:
    """A cancelled/expired order from weeks ago must not pause a healthy account."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    old = datetime.now(timezone.utc) - timedelta(days=30)
    _unfilled_signal(DEPLOYMENT_ID, broker_order_id="ord-ancient", timestamp=old)

    deployment = _deployment()
    adapter = FakeAdapter(positions=[], orders=[])
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


def test_stopped_deployments_orders_are_not_expected(isolated_db, tmp_path) -> None:
    """Leftover unfilled orders of a STOPPED deployment were already enforced away."""
    database, _engine, _data_dir = isolated_db
    stopped_id = str(uuid4())
    _seed_db(database)
    seed_live_deployments(database, [stopped_id], account_id=ACCOUNT_ID)
    update_live_deployment_status(stopped_id, "STOPPED")
    _unfilled_signal(stopped_id, broker_order_id="ord-stopped")

    deployment = _deployment()
    adapter = FakeAdapter(positions=[], orders=[])
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


def test_expected_order_matches_a_protection_flagged_broker_order(
    isolated_db, tmp_path
) -> None:
    """An expected working order stays matched even when the adapter marks it
    protection: the flag only suppresses the *untracked* finding."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _unfilled_signal(DEPLOYMENT_ID, broker_order_id="ord-exit")

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[],
        orders=[
            BrokerOrderView(
                order_id="ord-exit",
                client_order_id="",
                symbol="AAPL",
                side="sell",
                qty=10.0,
                order_type="market",
                protection=True,
            )
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


def test_broker_read_timeout_is_an_unreadable_pass(isolated_db, tmp_path, monkeypatch) -> None:
    import live_runner.broker_reconciliation as recon

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    monkeypatch.setattr(recon, "BROKER_READ_TIMEOUT_SECONDS", 0.05)

    class SlowAdapter(FakeAdapter):
        async def get_positions(self):
            await asyncio.sleep(5)
            return []

    deployment = _deployment()
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: SlowAdapter()})

    assert report[ACCOUNT_ID].unreadable is True
    assert "timed out" in report[ACCOUNT_ID].findings[0].detail["error"]


def test_pending_read_makes_the_next_pass_unreadable_without_restacking(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """A timed-out worker still owns the account until it actually finishes."""
    import live_runner.broker_reconciliation as recon

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    monkeypatch.setattr(recon, "BROKER_READ_TIMEOUT_SECONDS", 0.02)

    release = asyncio.Event()
    calls = 0

    class BlockingAdapter(FakeAdapter):
        async def get_positions(self):
            nonlocal calls
            calls += 1
            await release.wait()
            return []

    deployment = _deployment()
    adapter = BlockingAdapter(positions=[], orders=[])
    manager = _manager(tmp_path, [])

    async def run_passes():
        first = await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        second = await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        assert calls == 1
        assert "still in flight" in second[ACCOUNT_ID].findings[0].detail["error"]

        release.set()
        await asyncio.sleep(0.01)
        third = await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        return first, second, third

    first, second, third = asyncio.run(run_passes())

    assert first[ACCOUNT_ID].unreadable is True
    assert "timed out" in first[ACCOUNT_ID].findings[0].detail["error"]
    assert second[ACCOUNT_ID].unreadable is True
    assert calls == 2
    assert third[ACCOUNT_ID].ok is True


def test_comparison_failure_fails_closed_as_unreadable(isolated_db, tmp_path, monkeypatch) -> None:
    import live_runner.broker_reconciliation as recon

    database, _engine, _data_dir = isolated_db
    _seed_db(database)

    def _boom(**_kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(recon, "compare_account_state", _boom)
    deployment = _deployment()
    adapter = FakeAdapter(positions=[], orders=[])
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert first[ACCOUNT_ID].unreadable is True
    assert second[ACCOUNT_ID].entries_halted_deployment_ids == (DEPLOYMENT_ID,)
    assert halted == [DEPLOYMENT_ID]


def test_accounts_that_leave_the_snapshot_lose_streak_and_report(
    isolated_db, tmp_path
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment = _deployment()
    adapter = FakeAdapter(positions=[{"symbol": "AAPL", "qty": 9.0}], stops=[])
    manager = _manager(tmp_path, [])

    _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    assert ACCOUNT_ID in manager.latest_report()["accounts"]

    # The deployment is gone (deleted/stopped): nothing may keep its streak.
    _reconcile(manager, [], {})

    assert manager.latest_report()["accounts"] == {}


def test_unrecognised_enabled_value_fails_closed_to_enabled() -> None:
    from live_runner.broker_reconciliation import reconciliation_config_for_deployment

    config = reconciliation_config_for_deployment(
        _deployment(settings={"broker_reconciliation_enabled": "flase"})
    )
    assert config.enabled is True
    disabled = reconciliation_config_for_deployment(
        _deployment(settings={"broker_reconciliation_enabled": "false"})
    )
    assert disabled.enabled is False


def test_clean_pass_releases_a_reconciler_entry_halt(isolated_db, tmp_path) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-1", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-1", qty=10.0)

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 9.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    manager = _manager(tmp_path, [])
    _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    assert ENTRIES_HALT_SETTINGS_KEY in (get_live_deployment(DEPLOYMENT_ID).settings or {})

    adapter.positions = [{"symbol": "AAPL", "qty": 10.0}]
    clean = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert clean[ACCOUNT_ID].ok is True
    assert ENTRIES_HALT_SETTINGS_KEY not in (get_live_deployment(DEPLOYMENT_ID).settings or {})
    audit_actions = {
        row["action"] for row in list_live_control_audit(target_id=DEPLOYMENT_ID)
    }
    assert "broker_reconciliation_entries_resume" in audit_actions


def test_operator_resume_clears_the_entry_halt(isolated_db, tmp_path) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    set_live_deployment_entries_halt(
        DEPLOYMENT_ID, {"by": "broker_reconciliation", "at": "now", "account_id": ACCOUNT_ID}
    )
    assert ENTRIES_HALT_SETTINGS_KEY in (get_live_deployment(DEPLOYMENT_ID).settings or {})

    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")

    assert ENTRIES_HALT_SETTINGS_KEY not in (get_live_deployment(DEPLOYMENT_ID).settings or {})


def test_resume_helper_refuses_a_foreign_halt_marker(isolated_db) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    set_live_deployment_entries_halt(DEPLOYMENT_ID, {"by": "operator", "reason": "manual"})

    assert resume_live_deployment_entries_halt(DEPLOYMENT_ID) is False
    assert ENTRIES_HALT_SETTINGS_KEY in (get_live_deployment(DEPLOYMENT_ID).settings or {})


def _adapter_with_order_states(states: dict[str, str]) -> FakeAdapter:
    """A FakeAdapter whose ``get_order_state`` answers from ``states``."""
    adapter = FakeAdapter(positions=[], orders=[])

    async def get_order_state(order_id: str, *, client_order_id: str = "") -> str | None:
        return states.get(order_id) or states.get(client_order_id)

    adapter.get_order_state = get_order_state  # type: ignore[attr-defined]
    return adapter


def test_terminal_expected_order_is_not_a_finding(isolated_db, tmp_path) -> None:
    """A 1-day-old expired Alpaca DAY limit must not pause a healthy account."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    recent = datetime.now(timezone.utc) - timedelta(days=1)
    _unfilled_signal(
        DEPLOYMENT_ID, broker_order_id="ord-expired", timestamp=recent
    )

    deployment = _deployment()
    adapter = _adapter_with_order_states({"ord-expired": "terminal"})
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


def test_partially_filled_ioc_with_cancelled_remainder_is_not_a_finding(
    isolated_db, tmp_path
) -> None:
    """A partial fill whose remainder the broker cancelled is terminal, not missing."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc) - timedelta(hours=2),
            metadata={"broker_order_id": "ord-ioc", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-ioc", qty=4.0)

    deployment = _deployment()
    adapter = _adapter_with_order_states({"ord-ioc": "terminal"})
    # The partial fill is real at the broker: position and protection agree,
    # so the only thing that could mismatch is the missing working order.
    adapter.positions = [{"symbol": "AAPL", "qty": 4.0}]
    adapter.stops = [
        ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)
    ]
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


def test_non_terminal_or_unknown_expected_order_still_finds(
    isolated_db, tmp_path
) -> None:
    """Working, unknown and unreadable lookups all keep the finding (fail closed)."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _unfilled_signal(DEPLOYMENT_ID, broker_order_id="ord-live")

    deployment = _deployment()
    for state in ("working", None):
        adapter = _adapter_with_order_states({"ord-live": state} if state else {})
        manager = _manager(tmp_path, [])
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        kinds = {f.kind for f in report[ACCOUNT_ID].findings}
        assert "missing_working_order" in kinds
        finding = next(
            f for f in report[ACCOUNT_ID].findings if f.kind == "missing_working_order"
        )
        assert finding.detail["broker_order_state"] == (state or "unknown")

    raising = FakeAdapter(positions=[], orders=[])

    async def _raise(order_id: str, *, client_order_id: str = ""):
        raise RuntimeError("broker lookup failed")

    raising.get_order_state = _raise  # type: ignore[attr-defined]

    manager = _manager(tmp_path, [])
    report = _reconcile(manager, [deployment], {ACCOUNT_ID: raising})
    assert "missing_working_order" in {
        f.kind for f in report[ACCOUNT_ID].findings
    }


class _SteppedAdapter(FakeAdapter):
    """A FakeAdapter that names the instrument's broker volume step."""

    def __init__(self, step: float, **kwargs) -> None:
        super().__init__(**kwargs)
        self._step = step

    def exit_qty_step(self, symbol: str) -> float:
        return self._step


def _filled_entry_signal(
    deployment_id: str,
    *,
    symbol: str,
    requested_qty: float,
    filled_qty: float,
    broker_order_id: str,
) -> str:
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=deployment_id,
            symbol=symbol,
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            # Rows persisted before the adapters stamped the normalized
            # submitted qty carry the unrounded risk-sized qty here - exactly
            # the rows the live cTrader soak produced.
            metadata={
                "broker_order_id": broker_order_id,
                "qty": requested_qty,
                "explicit_qty": requested_qty,
            },
        )
    )
    _fill(signal_id, broker_order_id=broker_order_id, qty=filled_qty)
    return signal_id


def test_sub_step_remainder_of_a_filled_entry_is_not_expected(isolated_db, tmp_path) -> None:
    """Live repro (cTrader demo 49714635, 2026-11-26): a market entry sized
    1174.9875 was submitted on the broker volume grid and filled 1174. The
    persisted requested qty kept the unrounded size, so the reconciler
    expected a working order for the 0.9875 remainder forever - a remainder
    below one volume step can never be a working order."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _filled_entry_signal(
        DEPLOYMENT_ID,
        symbol="ETHUSD",
        requested_qty=1174.9875223319393,
        filled_qty=1174.0,
        broker_order_id="330977245",
    )

    deployment = _deployment()
    adapter = _SteppedAdapter(
        1.0,
        positions=[{"symbol": "ETHUSD", "qty": 1174.0}],
        stops=[
            ProtectiveStop(
                order_id="stop-1", symbol="ETHUSD", side="sell", stop_price=95.0
            )
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


def test_partial_fill_with_a_step_sized_remainder_is_still_expected(
    isolated_db, tmp_path
) -> None:
    """A remainder of one broker volume step or more can still be working:
    it must keep producing the missing-order finding (fail closed)."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _filled_entry_signal(
        DEPLOYMENT_ID,
        symbol="ETHUSD",
        requested_qty=11.0,
        filled_qty=10.0,
        broker_order_id="ord-partial",
    )

    deployment = _deployment()
    adapter = _SteppedAdapter(
        1.0,
        positions=[{"symbol": "ETHUSD", "qty": 10.0}],
        stops=[
            ProtectiveStop(
                order_id="stop-1", symbol="ETHUSD", side="sell", stop_price=95.0
            )
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    kinds = {finding.kind for finding in report[ACCOUNT_ID].findings}
    assert "missing_working_order" in kinds


def test_sub_step_remainder_still_expected_when_adapter_names_no_step(
    isolated_db, tmp_path
) -> None:
    """An adapter that cannot state the instrument's volume step keeps the
    expectation: an unknown grid must never hide a real remainder."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _filled_entry_signal(
        DEPLOYMENT_ID,
        symbol="ETHUSD",
        requested_qty=5.5,
        filled_qty=5.0,
        broker_order_id="ord-nostep",
    )

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[{"symbol": "ETHUSD", "qty": 5.0}],
        stops=[
            ProtectiveStop(
                order_id="stop-1", symbol="ETHUSD", side="sell", stop_price=95.0
            )
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    kinds = {finding.kind for finding in report[ACCOUNT_ID].findings}
    assert "missing_working_order" in kinds


class _FlakyStepAdapter(_SteppedAdapter):
    """A stepped adapter whose step lookup raises for named symbols."""

    def __init__(self, step: float, *, raises_for: set[str], **kwargs) -> None:
        super().__init__(step, **kwargs)
        self._raises_for = raises_for

    def exit_qty_step(self, symbol: str) -> float:
        if symbol in self._raises_for:
            raise RuntimeError(f"no instrument props for {symbol}")
        return self._step


def test_unusable_step_lookup_keeps_that_expectation_and_the_pass_completes(
    isolated_db, tmp_path
) -> None:
    """A symbol whose step lookup raises keeps its expectation (fail closed)
    without aborting the rest of the account pass: the ETHUSD remainder is
    still recognized as sub-step dust while NOPE's is still expected."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _filled_entry_signal(
        DEPLOYMENT_ID,
        symbol="NOPE",
        requested_qty=5.5,
        filled_qty=5.0,
        broker_order_id="ord-nope",
    )
    _filled_entry_signal(
        DEPLOYMENT_ID,
        symbol="ETHUSD",
        requested_qty=1174.9875223319393,
        filled_qty=1174.0,
        broker_order_id="ord-eth",
    )

    deployment = _deployment()
    adapter = _FlakyStepAdapter(
        1.0,
        raises_for={"NOPE"},
        positions=[
            {"symbol": "NOPE", "qty": 5.0},
            {"symbol": "ETHUSD", "qty": 1174.0},
        ],
        stops=[
            ProtectiveStop(
                order_id="stop-1", symbol="NOPE", side="sell", stop_price=95.0
            ),
            ProtectiveStop(
                order_id="stop-2", symbol="ETHUSD", side="sell", stop_price=95.0
            ),
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    missing = [
        finding
        for finding in report[ACCOUNT_ID].findings
        if finding.kind == "missing_working_order"
    ]
    assert [finding.detail["symbol"] for finding in missing] == ["NOPE"]


@pytest.mark.parametrize("bad_step", [float("nan"), 0.0, -1.0])
def test_nonpositive_or_nonfinite_step_keeps_the_expectation(
    isolated_db, tmp_path, bad_step
) -> None:
    """A step that is NaN, zero or negative is unusable: the expectation
    stays (fail closed) instead of flooring against a bogus grid."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _filled_entry_signal(
        DEPLOYMENT_ID,
        symbol="ETHUSD",
        requested_qty=5.5,
        filled_qty=5.0,
        broker_order_id="ord-badstep",
    )

    deployment = _deployment()
    adapter = _SteppedAdapter(
        bad_step,
        positions=[{"symbol": "ETHUSD", "qty": 5.0}],
        stops=[
            ProtectiveStop(
                order_id="stop-1", symbol="ETHUSD", side="sell", stop_price=95.0
            )
        ],
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    kinds = {finding.kind for finding in report[ACCOUNT_ID].findings}
    assert "missing_working_order" in kinds


@pytest.mark.parametrize("explicit_qty", [5.5, 5.0 + 1e-12])
def test_disagreeing_qty_keys_keep_the_expectation(
    isolated_db, tmp_path, caplog, explicit_qty
) -> None:
    """``qty`` and ``explicit_qty`` disagreeing is adapter corruption: the
    reconciler must not silently pick one - it logs and keeps the
    working-order expectation (fail closed), even when the two values differ
    by less than any plausible tolerance (they are written as the same
    float). Here either key alone would have produced no expectation (5.0 is
    fully filled; the explicit remainder is sub-step or inside tolerance),
    so only the fail-closed path yields the finding."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="ETHUSD",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={
                "broker_order_id": "ord-split",
                "qty": 5.0,
                "explicit_qty": explicit_qty,
            },
        )
    )
    _fill(signal_id, broker_order_id="ord-split", qty=5.0)

    deployment = _deployment()
    adapter = _SteppedAdapter(
        1.0,
        positions=[{"symbol": "ETHUSD", "qty": 5.0}],
        stops=[
            ProtectiveStop(
                order_id="stop-1", symbol="ETHUSD", side="sell", stop_price=95.0
            )
        ],
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("WARNING"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    kinds = {finding.kind for finding in report[ACCOUNT_ID].findings}
    assert "missing_working_order" in kinds
    assert "qty keys disagree" in caplog.text


def test_order_expectations_survives_a_raising_step_lookup() -> None:
    """``step_for`` is the fail-closed seam inside ``_order_expectations``:
    even a callable that raises keeps the working-order expectation instead
    of aborting the account pass."""
    import live_runner.broker_reconciliation as recon

    row = {
        "signal_id": "sig-1",
        "broker_order_id": "ord-1",
        "deployment_id": DEPLOYMENT_ID,
        "symbol": "ETHUSD",
        "action": "buy",
        "timestamp": datetime.now(timezone.utc),
        "metadata": {"qty": 5.5, "explicit_qty": 5.5},
        "filled_qty": 5.0,
    }

    def _raise(_symbol: str) -> float:
        raise RuntimeError("no instrument props")

    expected, _tracked = recon._order_expectations(
        [row],
        lambda _symbol: 1e-9,
        step_for=_raise,
        expected_deployment_ids={DEPLOYMENT_ID},
        now=datetime.now(timezone.utc),
    )

    assert [item["signal_id"] for item in expected] == ["sig-1"]


def _missing_order_findings(recon: Any, count: int) -> list[Any]:
    return [
        recon.ReconciliationFinding(
            kind="missing_working_order",
            detail={"broker_order_id": f"ord-{index}"},
        )
        for index in range(count)
    ]


def test_order_state_lookups_share_one_phase_deadline(tmp_path, monkeypatch) -> None:
    """Ten slow lookups must not serialize into a ten-minute stall (#303).

    Each lookup answers after 40 s of a 60 s phase, so the second one uses the
    phase up and the third is never asked. No read is left pending: only the
    shared deadline can stop the third lookup. The seconds pass on the loop's
    clock, not in real time, so the machine's speed does not matter (#284).
    """
    import live_runner.broker_reconciliation as recon

    monkeypatch.setattr(recon, "ORDER_STATE_LOOKUP_PHASE_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(recon, "BROKER_READ_TIMEOUT_SECONDS", 3600.0)

    calls: list[str] = []
    skipped_seconds = 0.0

    class SlowLookupAdapter(FakeAdapter):
        async def get_order_state(self, order_id: str, *, client_order_id: str = ""):
            nonlocal skipped_seconds
            calls.append(order_id)
            skipped_seconds += 40.0
            return "terminal"

    summary: dict = {}
    pending: set[asyncio.Task] = set()
    manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")

    async def run_phase() -> list[Any]:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: real_time() + skipped_seconds)
        return await manager._resolve_terminal_missing_orders(
            ACCOUNT_ID,
            SlowLookupAdapter(),
            _missing_order_findings(recon, 3),
            summary,
            pending,
        )

    kept = asyncio.run(run_phase())

    assert calls == ["ord-0", "ord-1"]
    assert all(task.done() for task in pending)
    # ``ord-1`` answers past the deadline, so whether that answer still counts is
    # not asserted; ``ord-2`` was never asked and must stay a finding.
    assert kept[-1].detail == {"broker_order_id": "ord-2"}


def test_a_hung_order_state_lookup_ends_with_the_phase(tmp_path, monkeypatch) -> None:
    """A lookup gets only what is left of the phase, not a full phase or its own timeout.

    The first lookup uses 40 s of the 60 s phase. The second one hangs while the
    simulated clock moves on to 80 s: the shared phase is over by then, a phase of
    its own would last until 100 s, and the test gives up at 90 s.
    """
    import live_runner.broker_reconciliation as recon

    monkeypatch.setattr(recon, "ORDER_STATE_LOOKUP_PHASE_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(recon, "BROKER_READ_TIMEOUT_SECONDS", 3600.0)

    calls: list[str] = []
    skipped_seconds = 0.0

    class HungLookupAdapter(FakeAdapter):
        async def get_order_state(self, order_id: str, *, client_order_id: str = ""):
            nonlocal skipped_seconds
            calls.append(order_id)
            skipped_seconds += 40.0
            if order_id == "ord-0":
                return "terminal"
            await asyncio.Event().wait()

    manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")

    async def run_phase() -> list[Any]:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: real_time() + skipped_seconds)
        return await asyncio.wait_for(
            manager._resolve_terminal_missing_orders(
                ACCOUNT_ID,
                HungLookupAdapter(),
                _missing_order_findings(recon, 3),
                {},
                set(),
            ),
            timeout=90.0,
        )

    kept = asyncio.run(run_phase())

    assert calls == ["ord-0", "ord-1"]
    assert [finding.detail for finding in kept] == [
        {"broker_order_id": "ord-1", "broker_order_state": "unknown"},
        {"broker_order_id": "ord-2"},
    ]


def test_no_order_state_lookup_starts_while_one_still_hangs(tmp_path, monkeypatch) -> None:
    """A read given up on its own timeout keeps running, so no second one is started.

    Almost the whole phase is left here: only the unfinished read stops the loop.
    """
    import live_runner.broker_reconciliation as recon

    monkeypatch.setattr(recon, "ORDER_STATE_LOOKUP_PHASE_TIMEOUT_SECONDS", 3600.0)
    monkeypatch.setattr(recon, "BROKER_READ_TIMEOUT_SECONDS", 0.01)

    calls: list[str] = []

    class HungLookupAdapter(FakeAdapter):
        async def get_order_state(self, order_id: str, *, client_order_id: str = ""):
            calls.append(order_id)
            await asyncio.Event().wait()

    manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")

    kept = asyncio.run(
        manager._resolve_terminal_missing_orders(
            ACCOUNT_ID,
            HungLookupAdapter(),
            _missing_order_findings(recon, 3),
            {},
            set(),
        )
    )

    assert calls == ["ord-0"]
    assert [finding.detail for finding in kept] == [
        {"broker_order_id": "ord-0", "broker_order_state": "unknown"},
        {"broker_order_id": "ord-1"},
        {"broker_order_id": "ord-2"},
    ]


def test_halt_is_written_and_audited_only_on_transition(
    isolated_db, tmp_path
) -> None:
    """Every mismatched pass keeps the halt, but writes and audits it once."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-1", "qty": 10.0},
        )
    )
    _fill(signal_id, broker_order_id="ord-1", qty=10.0)

    deployment = _deployment()
    adapter = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 9.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    reports = [
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter}) for _ in range(4)
    ]

    # The halt write ran once (first pass over the threshold); later passes
    # still report the deployment as halted without rewriting the marker.
    assert halted == [DEPLOYMENT_ID]
    for report in reports[1:]:
        assert report[ACCOUNT_ID].entries_halted_deployment_ids == (DEPLOYMENT_ID,)
    halt_audits = [
        row
        for row in list_live_control_audit(target_id=DEPLOYMENT_ID)
        if row["action"] == "broker_reconciliation_entries_halt"
    ]
    assert len(halt_audits) == 1


def test_failed_resume_is_surfaced_instead_of_ok(
    isolated_db, tmp_path, monkeypatch, caplog
) -> None:
    """A resume that fails must not let the report claim a clean pass."""
    import live_runner.broker_reconciliation as recon

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    set_live_deployment_entries_halt(
        DEPLOYMENT_ID,
        {"by": "broker_reconciliation", "at": "earlier", "account_id": ACCOUNT_ID},
    )

    def _boom(deployment_id: str) -> bool:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(recon, "resume_live_deployment_entries_halt", _boom)

    deployment = _deployment()
    adapter = FakeAdapter(positions=[], orders=[])
    manager = _manager(tmp_path, [])

    with caplog.at_level("ERROR"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    result = report[ACCOUNT_ID]
    assert result.ok is False
    assert result.resume_failed_deployment_ids == (DEPLOYMENT_ID,)
    assert result.findings == ()
    assert any(
        getattr(record, "data", {}).get("alert") == "broker_reconciliation_resume_failed"
        for record in caplog.records
    )
    # The halt itself is still in force: the failed resume changed nothing.
    assert ENTRIES_HALT_SETTINGS_KEY in (get_live_deployment(DEPLOYMENT_ID).settings or {})


def test_submission_claim_gates_entries_on_the_halt(isolated_db) -> None:
    """The claim re-checks the halt atomically; exits are never gated by it."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    set_live_deployment_entries_halt(
        DEPLOYMENT_ID, {"by": "broker_reconciliation", "at": "now"}
    )

    assert (
        claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-entry", refuse_entries_halt=True
        )
        is False
    )
    # The same deployment still claims for an exit: the halt is entry-only.
    assert (
        claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-exit", refuse_entries_halt=False
        )
        is True
    )
    release_live_deployment_submission("tok-exit")

    resume_live_deployment_entries_halt(DEPLOYMENT_ID)
    assert (
        claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-entry-2", refuse_entries_halt=True
        )
        is True
    )
    release_live_deployment_submission("tok-entry-2")


def test_empty_entries_halt_marker_fails_closed_everywhere(isolated_db) -> None:
    """An empty JSON marker must not split the reader and the claim gate."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    set_live_deployment_entries_halt(DEPLOYMENT_ID, {})

    assert live_deployment_entries_halted(DEPLOYMENT_ID) is True
    assert (
        claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-empty-halt", refuse_entries_halt=True
        )
        is False
    )
    assert (
        claim_live_deployment_submission(
            DEPLOYMENT_ID, "tok-empty-halt-exit", refuse_entries_halt=False
        )
        is True
    )
    release_live_deployment_submission("tok-empty-halt-exit")


def test_status_restore_without_release_keeps_the_entries_halt(
    isolated_db,
) -> None:
    """A refused delete's status rollback is not an operator resume."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    set_live_deployment_entries_halt(
        DEPLOYMENT_ID, {"by": "broker_reconciliation", "at": "now"}
    )

    # Mirrors the delete endpoint: PAUSED gate, then ACTIVE restore with
    # release_entries_halt=False because the delete was refused.
    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED", release_entries_halt=False)
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE", release_entries_halt=False)

    assert ENTRIES_HALT_SETTINGS_KEY in (get_live_deployment(DEPLOYMENT_ID).settings or {})

    # The explicit operator resume still releases it.
    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    assert ENTRIES_HALT_SETTINGS_KEY not in (get_live_deployment(DEPLOYMENT_ID).settings or {})


def test_validate_reconciliation_settings_accepts_good_values() -> None:
    from live_runner.broker_reconciliation import validate_broker_reconciliation_settings

    validate_broker_reconciliation_settings(
        {
            "broker_reconciliation_interval_seconds": 600,
            "broker_reconciliation_consecutive_mismatches": 3,
            "broker_reconciliation_enabled": "false",
            "broker_reconciliation_qty_tolerance": 0.5,
        }
    )
    validate_broker_reconciliation_settings({})
    validate_broker_reconciliation_settings(None)


@pytest.mark.parametrize(
    "settings",
    [
        {"broker_reconciliation_interval_seconds": 5},
        {"broker_reconciliation_interval_seconds": "soon"},
        {"broker_reconciliation_consecutive_mismatches": 0},
        {"broker_reconciliation_enabled": "flase"},
        {"broker_reconciliation_qty_tolerance": "wide"},
        {"broker_reconciliation_qty_tolerance": 2.0},
    ],
)
def test_validate_reconciliation_settings_refuses_bad_values(settings) -> None:
    from live_runner.broker_reconciliation import validate_broker_reconciliation_settings

    with pytest.raises(ValueError, match="broker_reconciliation"):
        validate_broker_reconciliation_settings(settings)


def test_create_live_deployment_refuses_bad_reconciliation_settings(isolated_db) -> None:
    from live_runner.deployments_store import create_live_deployment

    with pytest.raises(ValueError, match="broker_reconciliation"):
        create_live_deployment(
            _deployment(settings={"broker_reconciliation_enabled": "flase"})
        )


def test_explicit_tolerance_never_exceeds_adapter_precision() -> None:
    from live_runner.broker_reconciliation import _position_qty_tolerance

    class PrecisionAdapter(FakeAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            return 0.01

    class NoPrecisionAdapter(FakeAdapter):
        position_qty_tolerance = None  # type: ignore[assignment]

    adapter = PrecisionAdapter()
    # Loose explicit tolerance is reduced to what the adapter can represent.
    assert _position_qty_tolerance(adapter, "AAPL", 0.5) == pytest.approx(0.01)
    # A tighter explicit tolerance is kept.
    assert _position_qty_tolerance(adapter, "AAPL", 1e-12) == pytest.approx(1e-12)
    # No explicit tolerance still means adapter precision.
    assert _position_qty_tolerance(adapter, "AAPL", None) == pytest.approx(0.01)
    # An adapter that cannot report precision keeps honouring the setting.
    assert _position_qty_tolerance(NoPrecisionAdapter(), "AAPL", 0.5) == pytest.approx(0.5)
    assert _position_qty_tolerance(NoPrecisionAdapter(), "AAPL", None) == pytest.approx(1e-9)


def test_account_tolerance_includes_an_unset_deployments_adapter_default() -> None:
    """A loose explicit tolerance must not widen a deployment using defaults."""
    from live_runner.broker_reconciliation import (
        _position_qty_tolerance,
        effective_reconciliation_config,
    )
    from live_runner.exit_signals import DEFAULT_QTY_TOLERANCE

    explicit = _deployment(
        settings={"broker_reconciliation_qty_tolerance": 0.5},
        deployment_id=str(uuid4()),
    )
    unset = _deployment(settings={}, deployment_id=str(uuid4()))

    config = effective_reconciliation_config([explicit, unset], ACCOUNT_ID)

    assert config is not None
    assert config.qty_tolerance == pytest.approx(0.5)
    assert config.qty_tolerance_includes_adapter_default is True

    class NoPrecisionAdapter(FakeAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            raise RuntimeError("precision unavailable")

    assert _position_qty_tolerance(
        NoPrecisionAdapter(),
        "AAPL",
        config.qty_tolerance,
        include_adapter_default=config.qty_tolerance_includes_adapter_default,
    ) == pytest.approx(DEFAULT_QTY_TOLERANCE)


_HALT_MARKER_CASES = [
    (None, False),
    (False, False),
    (0, False),
    (0.0, False),
    ("", False),
    (True, True),
    (1, True),
    (-1, True),
    (0.5, True),
    (float("nan"), True),
    ("x", True),
    ("0", True),
    ({}, True),
    ([], True),
    ({"halted_at": "2026-11-22T00:00:00Z", "reason": "mismatch"}, True),
]


@pytest.mark.parametrize(("value", "halted"), _HALT_MARKER_CASES)
def test_entries_halt_marker_truth_table(value, halted):
    from live_runner.control_state import entries_halt_marker_is_halted

    assert entries_halt_marker_is_halted(value) is halted


@pytest.mark.parametrize(
    ("value", "halted"),
    [
        case
        for case in _HALT_MARKER_CASES
        if not (isinstance(case[0], float) and case[0] != case[0])  # JSON has no NaN
    ],
)
def test_entries_halt_marker_mirrors_the_claim_sql_predicate(value, halted):
    """The Python helper and the atomic claim's SQL must agree on every JSON value."""
    import sqlite3

    from live_runner.deployments_store import ENTRIES_HALT_SETTINGS_KEY

    settings = json.dumps({ENTRIES_HALT_SETTINGS_KEY: value})
    with sqlite3.connect(":memory:") as conn:
        (not_halted,) = conn.execute(
            "SELECT COALESCE(json_extract(?, "
            f"'$.{ENTRIES_HALT_SETTINGS_KEY}'), 0) IN (0, '')",
            (settings,),
        ).fetchone()
    assert (not not_halted) is halted


# ── #168 gates: protective-stop listing and FILLED order state ──────────────


def test_protective_stops_are_only_read_from_amend_capable_adapters() -> None:
    """The stop-listing gate: no ``supports_stop_amendment`` -> stops unread.

    cTrader deliberately declares no stop-amendment capability, so its flip
    workflow's position-addressed stops must never leak into the reconciler's
    protective-stop view (#168 review). Removing the gate makes this fail.
    """
    import asyncio

    import live_runner.broker_reconciliation as recon

    adapter = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 10.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    adapter.supports_stop_amendment = False  # type: ignore[attr-defined]

    snapshot = asyncio.run(recon._broker_state(adapter))

    assert snapshot.protective_stops_supported is False
    assert snapshot.protective_stops == ()

    # Control: the same adapter WITH the capability does feed the view.
    capable = FakeAdapter(
        positions=[{"symbol": "AAPL", "qty": 10.0}],
        stops=[ProtectiveStop(order_id="stop-1", symbol="AAPL", side="sell", stop_price=95.0)],
    )
    snapshot = asyncio.run(recon._broker_state(capable))
    assert snapshot.protective_stops_supported is True
    assert len(snapshot.protective_stops) == 1


def test_filled_expected_order_is_not_a_finding(isolated_db, tmp_path) -> None:
    """``ORDER_STATE_FILLED`` resolves a missing working order like terminal.

    An order the broker reports FILLED is not "missing" - reverting the
    filled-state handling turns this into a ``missing_working_order`` finding.
    """
    from live_runner.base_adapter import ORDER_STATE_FILLED

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _unfilled_signal(DEPLOYMENT_ID, broker_order_id="ord-filled")

    deployment = _deployment()
    adapter = _adapter_with_order_states({"ord-filled": ORDER_STATE_FILLED})
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert report[ACCOUNT_ID].findings == ()


# ── G01: NotImplementedError capability branches ────────────────────────────
#
# ``BaseLiveAdapter`` declares the capability surface; an adapter that cannot
# provide a member raises ``NotImplementedError`` and every caller maps that
# to its fail-closed branch. These pin those branches.


def test_broker_state_reports_positions_unsupported() -> None:
    """An adapter that cannot list positions yields an unreadable snapshot,
    never a flat book."""
    import live_runner.broker_reconciliation as recon

    adapter = FakeAdapter(positions_error=NotImplementedError("no positions"))

    snapshot = asyncio.run(recon._broker_state(adapter))

    assert snapshot.error == "positions unreadable: adapter cannot report positions"


def test_unusable_qty_step_keeps_the_expectation() -> None:
    """``exit_qty_step`` on the base default is "cannot say": the remainder
    expectation stays rather than being floored to a guessed grid."""
    import live_runner.broker_reconciliation as recon

    assert recon._instrument_qty_step(FakeAdapter(), "AAPL") is None


def test_missing_position_precision_never_widens_past_the_strict_default() -> None:
    """An adapter on the base ``position_qty_tolerance`` default cannot say
    the instrument's precision, so only the strict default applies - an
    explicit tolerance may tighten but never loosen past it."""
    from live_runner.broker_reconciliation import _position_qty_tolerance
    from live_runner.exit_signals import DEFAULT_QTY_TOLERANCE, usable_qty_tolerance

    adapter = FakeLiveAdapter()  # inherits every base default

    assert _position_qty_tolerance(adapter, "AAPL", None) == pytest.approx(
        usable_qty_tolerance(DEFAULT_QTY_TOLERANCE)
    )
    assert _position_qty_tolerance(adapter, "AAPL", 0.5) == pytest.approx(0.5)
    assert _position_qty_tolerance(
        adapter, "AAPL", 0.5, include_adapter_default=True
    ) == pytest.approx(usable_qty_tolerance(DEFAULT_QTY_TOLERANCE))


def test_missing_order_state_capability_keeps_findings_untouched(tmp_path) -> None:
    """An adapter on the base ``get_order_state`` default cannot classify a
    missing order, so the finding is kept exactly as raised - no lookup is
    even attempted and no ``broker_order_state`` detail is stamped."""
    import live_runner.broker_reconciliation as recon

    findings = [
        recon.ReconciliationFinding(
            kind="missing_working_order",
            detail={"broker_order_id": "ord-1", "signal_id": "sig-1"},
        )
    ]
    summary: dict = {}
    manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")

    kept = asyncio.run(
        manager._resolve_terminal_missing_orders(
            ACCOUNT_ID, FakeAdapter(), findings, summary, set()
        )
    )

    assert kept == findings
    assert "broker_order_state" not in kept[0].detail
    assert "expected_orders_terminal_at_broker" not in summary


class FakeHedgedAdapter(FakeAdapter):
    """A FakeAdapter on a proven-hedging cTrader account (#422 step 5).

    ``position_targets`` maps an entry signal id to the broker position id
    ``resolve_exit_position_target`` returns for it - the order-list opener
    fallback the reconciler must only pay for when no persisted
    ``broker_position_id`` answers first.
    """

    # cTrader declares no stop-amendment capability, so the reconciler never
    # asks it for protective stops (#168).
    supports_stop_amendment = False

    def __init__(
        self,
        *,
        account_type: str | None = "hedged",
        position_targets: dict[str, int] | None = None,
        resolve_error: Exception | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._account_type = account_type
        self.position_targets = dict(position_targets or {})
        self.resolve_error = resolve_error
        self.resolve_calls: list[tuple[str, str]] = []

    async def account_type(self) -> str | None:
        return self._account_type

    async def resolve_exit_position_target(self, symbol, entry_signal_id):
        self.resolve_calls.append((str(symbol), str(entry_signal_id)))
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.position_targets.get(str(entry_signal_id))


def _fill_position(
    signal_id: str,
    *,
    broker_order_id: str,
    qty: float,
    position_id: int | None,
) -> None:
    save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=100.0,
            filled_qty=qty,
            commission=0.0,
            timestamp=datetime.now(timezone.utc),
            broker_order_id=broker_order_id,
            broker_position_id=position_id,
        )
    )


def _entry_signal(
    deployment_id: str,
    *,
    symbol: str = "AAPL",
    action: str = "buy",
    qty: float = 10.0,
    broker_order_id: str,
    position_id: int | None = None,
    metadata: dict | None = None,
) -> str:
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=deployment_id,
            symbol=symbol,
            action=action,
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": broker_order_id, "qty": qty, **(metadata or {})},
        )
    )
    _fill_position(
        signal_id,
        broker_order_id=broker_order_id,
        qty=qty,
        position_id=position_id,
    )
    return signal_id


def _second_deployment(database) -> str:
    deployment_id = str(uuid4())
    seed_live_deployments(database, [deployment_id], account_id=ACCOUNT_ID)
    update_live_deployment_status(deployment_id, "ACTIVE")
    return deployment_id


def _position_row(position_id: int, qty: float, symbol: str = "AAPL") -> dict:
    return {"symbol": symbol, "qty": qty, "position_id": position_id}


def test_hedged_missing_and_extra_positions_are_findings(isolated_db, tmp_path) -> None:
    """Net per symbol matches (+10 vs +10) but the ledger's lot points at a
    position that is not open and the broker holds a position no ledger lot
    claims - only the per-position pass can see the drift (#422 step 5)."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
    report = second[ACCOUNT_ID]

    assert report.findings == ()
    assert report.consecutive_mismatches == 0
    # Per-position findings alert and mark the report, but never feed the
    # entry-halt streak on their own.
    assert report.entries_halted_deployment_ids == ()
    assert report.ok is False
    kinds = {finding.kind for finding in report.position_findings}
    assert kinds == {"position_lot_missing", "position_without_ledger_lot"}
    missing = next(
        f for f in report.position_findings if f.kind == "position_lot_missing"
    )
    assert missing.detail["deployment_id"] == DEPLOYMENT_ID
    assert missing.detail["symbol"] == "AAPL"
    assert missing.detail["broker_position_id"] == 999
    extra = next(
        f for f in report.position_findings if f.kind == "position_without_ledger_lot"
    )
    assert extra.detail["broker_position_id"] == 101
    assert first[ACCOUNT_ID].position_findings == report.position_findings


def test_hedged_cross_attribution_is_reported_per_deployment(
    isolated_db, tmp_path
) -> None:
    """Two same-side lots on two deployments both recorded position 101: the
    symbol nets out (+20 vs +20) yet the position cannot belong to both - the
    per-position pass names the deployments and the position id."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment_b = _second_deployment(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    _entry_signal(
        deployment_b, qty=10.0, broker_order_id="ord-b", position_id=101
    )

    deployments = [_deployment(), _deployment(deployment_id=deployment_b)]
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0), _position_row(102, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, deployments, {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.findings == ()
    cross = [
        f for f in report.position_findings if f.kind == "position_cross_attribution"
    ]
    assert len(cross) == 1
    detail = cross[0].detail
    assert detail["symbol"] == "AAPL"
    assert detail["broker_position_id"] == 101
    assert set(detail["deployment_ids"]) == {DEPLOYMENT_ID, deployment_b}
    # Both reasons fire: two lots claim the position and both deployments'
    # recorded fills name it - which reason fired is the operator's evidence.
    assert detail["reasons"] == ["multiple_lots", "persisted_multiple_deployments"]
    extra = [
        f for f in report.position_findings if f.kind == "position_without_ledger_lot"
    ]
    assert [f.detail["broker_position_id"] for f in extra] == [102]


def test_hedged_volume_mismatch_behind_a_clean_net(isolated_db, tmp_path) -> None:
    """Deployment B's position is 2 lots short at the broker while an
    unattributed extra position makes the symbol net match exactly - the
    per-symbol floor stays silent, the per-position pass does not."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment_b = _second_deployment(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    _entry_signal(
        deployment_b, qty=10.0, broker_order_id="ord-b", position_id=102
    )

    deployments = [_deployment(), _deployment(deployment_id=deployment_b)]
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(101, 10.0),
            _position_row(102, 8.0),
            _position_row(103, 2.0),
        ],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, deployments, {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.findings == ()
    mismatch = [
        f for f in report.position_findings if f.kind == "position_lot_qty_mismatch"
    ]
    assert len(mismatch) == 1
    detail = mismatch[0].detail
    assert detail["deployment_id"] == deployment_b
    assert detail["symbol"] == "AAPL"
    assert detail["broker_position_id"] == 102
    assert detail["broker_qty"] == pytest.approx(8.0)
    assert detail["ledger_qty"] == pytest.approx(10.0)
    extra = [
        f for f in report.position_findings if f.kind == "position_without_ledger_lot"
    ]
    assert [f.detail["broker_position_id"] for f in extra] == [103]


def test_hedged_attributed_position_without_a_lot(isolated_db, tmp_path) -> None:
    """The ledger shows the entry fully exited but the broker position is
    still open: attributed to the deployment through its recorded fills,
    claimed by no lot."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    exit_signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="sell",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={
                "broker_order_id": "ord-x",
                "qty": 10.0,
                "exit_only": True,
            },
        )
    )
    _fill_position(
        exit_signal_id, broker_order_id="ord-x", qty=10.0, position_id=101
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    extra = [
        f for f in report.position_findings if f.kind == "position_without_ledger_lot"
    ]
    assert len(extra) == 1
    assert extra[0].detail["broker_position_id"] == 101
    assert extra[0].detail["attributed_deployment_ids"] == [DEPLOYMENT_ID]


def test_netted_account_keeps_per_symbol_reconciliation_only(
    isolated_db, tmp_path
) -> None:
    """A proven-netted account runs exactly the per-symbol check: the same
    drift the hedged pass reports produces no position findings."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        account_type="netted",
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True


def test_unproven_account_type_keeps_per_symbol_reconciliation_only(
    isolated_db, tmp_path
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        account_type=None,
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True


def test_persisted_position_id_skips_the_order_list_read(isolated_db, tmp_path) -> None:
    """A lot whose fills recorded ``broker_position_id`` resolves without an
    order-list read; only the legacy row pays for the opener resolver."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=5.0, broker_order_id="ord-a", position_id=101
    )
    legacy_signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=5.0, broker_order_id="ord-b", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 5.0), _position_row(102, 5.0)],
        orders=[],
        stops_supported=False,
        position_targets={legacy_signal_id: 102},
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert adapter.resolve_calls == [("AAPL", legacy_signal_id)]
    assert report.position_findings == ()
    assert report.ok is True


def test_hedged_lot_without_a_position_is_a_finding(isolated_db, tmp_path) -> None:
    """No persisted id, no open position on the symbol at all and the opener
    resolver proves no match: the lot is missing its position even though the
    symbol nets out."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[],
        orders=[],
        stops_supported=False,
        position_targets={},
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    kinds = {finding.kind for finding in report.position_findings}
    assert "position_lot_missing" in kinds
    assert report.ok is False


def test_a_resolver_none_on_a_symbol_with_open_positions_is_degraded(
    isolated_db, tmp_path
) -> None:
    """A legacy lot (no persisted ``broker_position_id``) whose symbol still
    shows open positions but whose opener resolver answers ``None`` is
    UNVERIFIED, not missing: the broker's default order window can miss a
    months-old opener, so ``None`` is not proof the position is gone. The
    pass reports a degraded ``position_attribution_unreadable`` and the
    matching orphan names the lot as a possible owner instead of an
    unqualified phantom an operator would close."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    legacy_signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
        position_targets={},
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    kinds = {finding.kind for finding in report.position_findings}
    assert "position_lot_missing" not in kinds
    degraded = [
        f
        for f in report.position_findings
        if f.kind == "position_attribution_unreadable"
    ]
    assert len(degraded) == 1
    assert degraded[0].detail["reason"] == "resolver_no_match"
    assert degraded[0].detail["signal_id"] == legacy_signal_id
    orphan = [
        f
        for f in report.position_findings
        if f.kind == "position_without_ledger_lot"
    ]
    assert len(orphan) == 1
    assert orphan[0].detail["reason"] == "resolver_no_match"
    assert orphan[0].detail["possible_owner_signal_ids"] == [legacy_signal_id]
    assert report.ok is False


def test_hedged_attribution_error_is_a_finding(isolated_db, tmp_path) -> None:
    """An unreadable order list during opener resolution fails closed as a
    position finding, not a crashed pass - and the open position the lot may
    own is reported as possibly theirs, never as an unqualified orphan an
    operator would close."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
        resolve_error=ValueError("order list unreadable"),
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    kinds = {finding.kind for finding in report.position_findings}
    assert "position_attribution_unreadable" in kinds
    unreadable = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_attribution_unreadable"
    ]
    assert unreadable[0].detail["reason"] == "resolver_unreadable"
    # The resolver's degraded path reports ``repr(exc)``: a class whose
    # ``str`` is empty (a timeout) must still be named rather than served as
    # an empty string.
    assert unreadable[0].detail["error"] == repr(
        ValueError("order list unreadable")
    )
    orphan = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_without_ledger_lot"
    ]
    assert len(orphan) == 1
    assert orphan[0].detail["broker_position_id"] == 101
    assert orphan[0].detail["reason"] == "resolver_unreadable"
    assert orphan[0].detail["possible_owner_signal_ids"] == [signal_id]
    assert report.ok is False


def test_hedged_resolver_timeout_marks_the_orphan_unverified(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """A resolver read that outlives its timeout is the same degraded mode as
    an unreadable order list: the lot stays unverified and its position names
    it as a possible owner instead of reading as a phantom orphan."""
    from live_runner import broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    class SlowResolverAdapter(FakeHedgedAdapter):
        async def resolve_exit_position_target(self, symbol, entry_signal_id):
            self.resolve_calls.append((str(symbol), str(entry_signal_id)))
            # Outlives the read's own timeout; the shielded task stays tracked.
            await asyncio.sleep(2.0)
            return None

    deployment = _deployment()
    adapter = SlowResolverAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    monkeypatch.setattr(
        broker_reconciliation_module, "BROKER_READ_TIMEOUT_SECONDS", 0.05
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    unreadable = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_attribution_unreadable"
    ]
    assert len(unreadable) == 1
    assert unreadable[0].detail["reason"] == "resolver_unreadable"
    # A timeout's ``str`` is empty, so this is the assertion that makes the
    # served error name the class: the repr is what keeps a timed-out read
    # distinguishable from a blank message.
    assert unreadable[0].detail["error"] == "TimeoutError()"
    orphan = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_without_ledger_lot"
    ]
    assert len(orphan) == 1
    assert orphan[0].detail["broker_position_id"] == 101
    assert orphan[0].detail["reason"] == "resolver_unreadable"
    assert orphan[0].detail["possible_owner_signal_ids"] == [signal_id]
    assert report.ok is False
    # Every finding this degraded mode produces, fed to the filter the
    # advertised policy change must use: the helper is exercised against the
    # REAL findings of a real pass, not only synthetic ones, and an unreadable
    # resolver read never counts as drift.
    assert _confirmed_position_drift([], list(report.position_findings)) is False


def test_position_resolver_reads_are_bounded_and_fail_closed(isolated_db, tmp_path) -> None:
    """A legacy book (every lot predates ``broker_position_id``) costs at most
    ``MAX_POSITION_RESOLVER_LOOKUPS`` order-list reads per pass; the lots the
    budget could not reach stay unverified instead of silently passing."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    legacy_lots = MAX_POSITION_RESOLVER_LOOKUPS + 2
    legacy_signals = [
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )
        for index in range(legacy_lots)
    ]

    deployment = _deployment()
    # The pass spends its budget in its own (symbol, deployment, signal id)
    # order, so the resolvable set is built in that order: the first
    # MAX_POSITION_RESOLVER_LOOKUPS lots resolve to their positions and only
    # the tail past the cap stays unverified.
    ordered_signals = sorted(legacy_signals)
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(100 + index, 10.0) for index in range(legacy_lots)
        ],
        orders=[],
        stops_supported=False,
        position_targets={
            signal_id: 100 + index
            for index, signal_id in enumerate(ordered_signals)
            if index < MAX_POSITION_RESOLVER_LOOKUPS
        },
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    unreadable = [
        f
        for f in report.position_findings
        if f.kind == "position_attribution_unreadable"
    ]
    assert len(adapter.resolve_calls) == MAX_POSITION_RESOLVER_LOOKUPS
    assert len(unreadable) == legacy_lots - MAX_POSITION_RESOLVER_LOOKUPS
    assert "resolver budget exhausted" in unreadable[0].detail["error"]
    # The wiring from the pass's own counters into the reported cause: every
    # lot here ran out of lookups, so the emitted cause names the cap (and not
    # a deadline or a pending read the pass never hit).
    assert {f.detail["budget_cause"] for f in unreadable} == {"lookup_cap"}
    # Report-only, as every position finding: the net-per-symbol floor stays
    # clean, so the streak and the entry halt are untouched.
    assert report.ok is False
    assert report.consecutive_mismatches == 0
    assert report.entries_halted_deployment_ids == ()
    # The cap is a bound in its own right, not a number a test derives from
    # the constant it is pinning: shrinking it silently would leave more
    # legacy lots unverified while every assertion above still adapted.
    assert MAX_POSITION_RESOLVER_LOOKUPS == 10


def test_position_ledger_reads_start_before_the_slow_phases(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The per-position pass's two ledger reads are issued right after the
    broker snapshot, so a fill or close landing during compare / terminal-order
    / halt work cannot be read as phantom drift against a stale ledger. The
    prefetch runs only once the account is KNOWN hedged - the first pass reads
    inside the phase, after the account-type check - so the ordering is
    asserted on the second pass."""
    import threading

    import live_runner.broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-1")

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    manager = _manager(tmp_path, [])

    # First pass: the account type is not proven yet, so the ledger reads run
    # inside the phase and nothing is prefetched.
    _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    events: list[str] = []
    ledger_reads_done = threading.Event()
    real_lots = broker_reconciliation_module.list_live_account_open_position_lots
    real_attributions = (
        broker_reconciliation_module.list_live_broker_position_attributions
    )
    real_compare = broker_reconciliation_module.compare_account_state

    def lots_spy(account_id):
        events.append("lots")
        if len(events) >= 2:
            ledger_reads_done.set()
        return real_lots(account_id)

    def attributions_spy(account_id):
        events.append("attributions")
        if len(events) >= 2:
            ledger_reads_done.set()
        return real_attributions(account_id)

    def compare_spy(**kwargs):
        # Without the prefetch the ledger reads only happen inside the
        # per-position phase, after this compare - the wait expires and the
        # recorded order proves the reads came too late.
        ledger_reads_done.wait(timeout=10)
        events.append("compare")
        return real_compare(**kwargs)

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        lots_spy,
    )
    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_broker_position_attributions",
        attributions_spy,
    )
    monkeypatch.setattr(
        broker_reconciliation_module, "compare_account_state", compare_spy
    )

    _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert events.index("compare") == 2
    assert {"lots", "attributions"} <= set(events[:2])


def test_a_timed_out_resolver_read_blocks_the_next_lots_lookup(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """A resolver read that timed out keeps its worker thread alive, so the
    NEXT lot's budget check must see the pending read and refuse to stack
    another lookup on the same executor: one hung broker call costs one
    orphaned thread, not one per remaining lot of the book."""
    from live_runner import broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    legacy_lots = 2
    for index in range(legacy_lots):
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )

    class HangingResolverAdapter(FakeHedgedAdapter):
        async def resolve_exit_position_target(self, symbol, entry_signal_id):
            self.resolve_calls.append((str(symbol), str(entry_signal_id)))
            # Outlives the read's own timeout, so the task stays tracked in the
            # pass's pending set (a shielded read cannot reclaim the thread).
            await asyncio.sleep(2.0)
            return None

    adapter = HangingResolverAdapter(
        positions=[_position_row(101, 10.0), _position_row(102, 10.0)],
        orders=[],
        stops_supported=False,
    )
    monkeypatch.setattr(broker_reconciliation_module, "BROKER_READ_TIMEOUT_SECONDS", 0.05)
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [_deployment()], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    # One lookup, not one per lot: the second lot's budget check read the
    # pending set and reported the cause it saw.
    assert len(adapter.resolve_calls) == 1
    causes = {
        f.detail.get("budget_cause")
        for f in report.position_findings
        if f.kind == "position_attribution_unreadable"
        and f.detail.get("reason") == "resolver_budget_exhausted"
    }
    assert causes == {"read_in_flight"}
    # Fail closed: the budget-skipped lot stays unverified rather than passing.
    assert report.ok is False
    assert any(
        f.kind == "position_attribution_unreadable"
        for f in report.position_findings
    )


def test_persisted_id_from_another_symbol_is_not_trusted(
    isolated_db, tmp_path
) -> None:
    """A persisted ``broker_position_id`` that names another symbol's open
    position is not this lot's position: the claim is refused, so a recording
    bug cannot leave the report green while the exit path pins its close to
    the same wrong id."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0, symbol="MSFT")],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    missing = [
        f for f in report.position_findings if f.kind == "position_lot_missing"
    ]
    assert len(missing) == 1
    assert missing[0].detail["symbol"] == "AAPL"
    assert missing[0].detail["broker_position_id"] == 101
    assert "MSFT" in missing[0].detail["reason"]
    assert report.ok is False


def test_same_symbol_swapped_ids_stay_blind_by_design(
    isolated_db, tmp_path
) -> None:
    """Two sibling lots of ONE deployment whose persisted ids name each
    other's positions, quantities matching.

    The #422 step-5 cost rule trusts a persisted ``broker_position_id``
    without an opener cross-check. Inside one symbol and one deployment a swap
    produces no evidence the pass can act on, so it stays invisible: this test
    pins that limit on purpose - an opener read of both positions is what would
    catch it, and that is the cost the brief refuses to pay (the PR body and
    the runbook both name it).
    """
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    lot_a = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )
    lot_b = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-b", position_id=None
    )
    _fill_position(lot_a, broker_order_id="ord-a-attr", qty=0.0, position_id=102)
    _fill_position(lot_b, broker_order_id="ord-b-attr", qty=0.0, position_id=101)

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0), _position_row(102, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True


def test_duplicate_broker_position_rows_are_reported(
    isolated_db, tmp_path
) -> None:
    """Two broker rows for one position id: reporting it beats overwriting it,
    which would drop a whole position from the pass silently."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(101, 10.0),
            _position_row(101, 10.0),
        ],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    unreadable = [
        f
        for f in report.position_findings
        if f.kind == "position_attribution_unreadable"
    ]
    assert len(unreadable) == 1
    assert unreadable[0].detail["broker_position_id"] == 101
    assert "more than one row" in unreadable[0].detail["error"]
    assert report.ok is False


def test_reconcile_once_forgets_an_account_that_left(
    isolated_db, tmp_path
) -> None:
    """An account that stops being reconciled does not keep its in-flight read
    set: a recreated deployment on that id must not inherit an unreadable first
    pass it did nothing to earn. A set whose read is still running stays: it is
    the anti-stacking guard for that account's executor pool."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    manager = _manager(tmp_path, [])
    manager._pending_reads[ACCOUNT_ID] = set()
    manager._position_pending_reads[ACCOUNT_ID] = set()
    manager._pending_reads["gone-net"] = set()
    manager._position_pending_reads["gone-position"] = set()
    manager._position_finding_signatures["gone-alerts"] = "[]"
    # The page gate is keyed (marker, account), so it must be pruned by that
    # key, not by the bare account id: a recreated deployment on the same
    # account would inherit a stale timestamp and mute its first skip page.
    manager._alert_paged_at = {
        "a-marker": {"gone-alerts": 0.0, "kept": 0.0},
        "b-marker": {"gone-alerts": 0.0, "kept": 0.0},
    }

    _reconcile(manager, [], {})

    assert manager._pending_reads == {}
    assert manager._position_pending_reads == {}
    # The dedupe memory goes too: a recreated deployment on the same account id
    # must not inherit a remembered finding set, or its first drifted pass
    # would read as "unchanged" and never raise the ERROR alert.
    assert manager._position_finding_signatures == {}
    # Whoever the account's last event was, its gate entries go with it.
    assert manager._alert_paged_at == {
        "a-marker": {"kept": 0.0},
        "b-marker": {"kept": 0.0},
    }

    async def prune_with_a_read_still_running() -> None:
        still_running: set[asyncio.Task] = {
            asyncio.ensure_future(asyncio.Event().wait())
        }
        manager._pending_reads["gone-hung"] = still_running
        manager._position_pending_reads["gone-hung-position"] = still_running
        try:
            await manager.reconcile_once([], {})
        finally:
            for task in still_running:
                task.cancel()

    asyncio.run(prune_with_a_read_still_running())

    assert "gone-hung" in manager._pending_reads
    assert "gone-hung-position" in manager._position_pending_reads


def test_position_findings_alert_on_change_not_every_pass(
    isolated_db, tmp_path, caplog
) -> None:
    """The report-only pass alerts when the account's position-finding SET
    changes. The served report carries the set itself, so a pass whose findings
    are unchanged logs a marker-less INFO instead of re-firing the alert every
    pass - on a bounded wall-clock cadence (POSITION_FINDING_REPAGE_SECONDS) it
    still re-pages, so a set that never changes cannot go quiet forever. A set
    that reappears after a clean pass is a change, so it alerts again."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    def alerts() -> list:
        return [
            record
            for record in caplog.records
            if getattr(record, "data", {}).get("alert")
            == "broker_reconciliation_position_mismatch"
        ]

    with caplog.at_level("INFO"):
        first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]
        assert any(record.levelname == "ERROR" for record in alerts())
        assert alerts()[-1].data["findings_changed"] is True

        caplog.clear()
        second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]
        unchanged = [
            record
            for record in caplog.records
            if record.getMessage() == (
                "Broker reconciliation per-position findings unchanged"
            )
        ]
        assert unchanged
        assert unchanged[-1].levelname == "INFO"
        assert unchanged[-1].data["findings_changed"] is False
        # The unchanged path carries no `alert` marker: a marker bypasses the
        # alert sink's level floor, so it would page every pass.
        assert alerts() == []
        # The report still carries the findings; only the alert deduped.
        assert second.position_findings == first.position_findings
        assert second.ok is False

        # A clean pass clears the remembered signature, so the same drift
        # re-appearing reads as CHANGED - and it is carried in the
        # "changed within the alert page window" INFO line, because the page
        # gate survives a clean pass: a book that flaps during active trading
        # must not page at every interval.
        adapter.positions = [_position_row(999, 10.0)]
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        caplog.clear()
        adapter.positions = [_position_row(101, 10.0)]
        third = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]
        assert third.position_findings
        windowed = [
            record
            for record in caplog.records
            if record.getMessage().startswith(
                "Broker reconciliation per-position findings changed within"
            )
        ]
        assert windowed
        assert windowed[-1].data["findings_changed"] is True
        assert alerts() == []


def test_changed_sets_inside_the_page_window_log_info(
    isolated_db, tmp_path, caplog, monkeypatch
) -> None:
    """The page gate is per ACCOUNT: a changed finding set inside the window -
    even several DISTINCT new sets, the oscillating-set case the bound exists
    for - is logged at INFO and the page is owed to the next window edge, so
    an oscillating book cannot page every pass."""
    import live_runner.broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment_b = _second_deployment(database)
    deployment_c = _second_deployment(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )
    _entry_signal(
        deployment_b, qty=10.0, broker_order_id="ord-b", position_id=998
    )
    _entry_signal(
        deployment_c, qty=10.0, broker_order_id="ord-c", position_id=997
    )

    deployments = [
        _deployment(),
        _deployment(deployment_id=deployment_b),
        _deployment(deployment_id=deployment_c),
    ]
    manager = _manager(tmp_path, [])
    sets = [
        [_position_row(999, 10.0), _position_row(101, 10.0)],
        [_position_row(998, 10.0), _position_row(101, 10.0)],
        [_position_row(997, 10.0), _position_row(101, 10.0)],
    ]

    def alerts() -> list:
        return [
            record
            for record in caplog.records
            if getattr(record, "data", {}).get("alert")
            == "broker_reconciliation_position_mismatch"
        ]

    def windowed() -> list:
        return [
            record
            for record in caplog.records
            if record.getMessage().startswith(
                "Broker reconciliation per-position findings changed within"
            )
        ]

    with caplog.at_level("INFO"):
        _reconcile(
            manager,
            deployments,
            {ACCOUNT_ID: FakeHedgedAdapter(
                positions=sets[0], orders=[], stops_supported=False
            )},
        )
        assert len(alerts()) == 1

        # TWO distinct new sets inside the same window: neither pages - the
        # bound is per account, not per digest, so a fresh signature every
        # pass cannot flood the channel.
        for position_set in sets[1:]:
            caplog.clear()
            _reconcile(
                manager,
                deployments,
                {ACCOUNT_ID: FakeHedgedAdapter(
                    positions=position_set, orders=[], stops_supported=False
                )},
            )
            assert alerts() == []
            muted = windowed()
            assert muted
            assert muted[-1].data["findings_changed"] is True

        # At the next window edge the owed page fires, carrying the CURRENT
        # set - the drift is never left un-paged, only deferred.
        monkeypatch.setattr(
            broker_reconciliation_module, "POSITION_MISMATCH_MIN_PAGE_SECONDS", 0.0
        )
        caplog.clear()
        _reconcile(
            manager,
            deployments,
            {ACCOUNT_ID: FakeHedgedAdapter(
                positions=sets[2], orders=[], stops_supported=False
            )},
        )
        assert len(alerts()) == 1
        assert alerts()[-1].levelname == "ERROR"


def test_the_page_gate_map_stays_bounded_and_digest_keyed(
    isolated_db, tmp_path, caplog, monkeypatch
) -> None:
    """Every distinct finding set that ever paged must not accumulate: the
    gate keeps only the 16-char digest of pages still inside the window, so a
    long-running daemon's map cannot grow one multi-KB signature per drift."""
    import live_runner.broker_reconciliation as broker_reconciliation_module
    from shared import alerts as shared_alerts

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployments = [_deployment()]
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    manager = _manager(tmp_path, [])
    # A zero window pages every changed set, the worst case for the map.
    monkeypatch.setattr(
        broker_reconciliation_module, "POSITION_MISMATCH_MIN_PAGE_SECONDS", 0.0
    )
    for index in range(5):
        _reconcile(
            manager,
            deployments,
            {
                ACCOUNT_ID: FakeHedgedAdapter(
                    positions=[_position_row(900 + index, 10.0)],
                    orders=[],
                    stops_supported=False,
                )
            },
        )

    paged = manager._position_mismatch_paged_at[ACCOUNT_ID]
    assert len(paged) == 1
    digest = next(iter(paged))
    assert len(digest) == 16
    int(digest, 16)  # hex
    # The served page carries the SAME 16-char digest as its dedup scope key,
    # never the multi-KB signature it was computed from: the sink folds that
    # scope key into the alert's dedup key, so a whole JSON blob here would be
    # both a log-line size regression and a second divergence from the map.
    pages = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_position_mismatch"
    ]
    assert pages
    for page in pages:
        scoped = page.data[shared_alerts.FINDINGS_DIGEST_KEY]
        assert len(scoped) == 16
        int(scoped, 16)  # hex
    # ... and the one that is still in the map is the set that paged last.
    scoped = pages[-1].data[shared_alerts.FINDINGS_DIGEST_KEY]
    assert scoped == digest


def test_a_budget_skipped_lot_names_its_orphan_candidate(
    isolated_db, tmp_path
) -> None:
    """A lot the resolver budget never verified may own the open position the
    same pass reports as unclaimed: the finding names the candidate owner
    instead of reading as a phantom orphan an operator would close."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    legacy_lots = MAX_POSITION_RESOLVER_LOOKUPS + 2
    legacy_signals = [
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )
        for index in range(legacy_lots)
    ]

    deployment = _deployment()
    # The pass spends its budget in its own (symbol, deployment, signal id)
    # order, so the resolvable set is built in that order.
    ordered_signals = sorted(legacy_signals)
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(100 + index, 10.0) for index in range(legacy_lots)
        ],
        orders=[],
        stops_supported=False,
        position_targets={
            signal_id: 100 + index
            for index, signal_id in enumerate(ordered_signals)
            if index < MAX_POSITION_RESOLVER_LOOKUPS
        },
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    orphan = [
        f
        for f in report.position_findings
        if f.kind == "position_without_ledger_lot"
    ]
    # Exactly the two lots past the resolver cap are left with unclaimed
    # positions, and each names the lot(s) that may own it.
    tail = ordered_signals[MAX_POSITION_RESOLVER_LOOKUPS:]
    assert len(orphan) == len(tail)
    assert {f.detail["broker_position_id"] for f in orphan} == {
        100 + MAX_POSITION_RESOLVER_LOOKUPS + offset
        for offset in range(len(tail))
    }
    for finding in orphan:
        assert finding.detail["reason"] == "resolver_budget_exhausted"
        assert set(finding.detail["possible_owner_signal_ids"]) <= set(tail)


def test_budget_noise_alerts_once_per_account_not_every_pass(
    isolated_db, tmp_path, caplog
) -> None:
    """Budget-exhausted lots stay loudly reported in the report and the first
    alert; the unchanged set logs the marker-less INFO line rather than
    re-firing the ERROR alert every pass, and re-pages on the bounded cadence."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment = _deployment()
    legacy_signals = [
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )
        for index in range(MAX_POSITION_RESOLVER_LOOKUPS + 1)
    ]
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(100 + index, 10.0)
            for index in range(MAX_POSITION_RESOLVER_LOOKUPS + 1)
        ],
        orders=[],
        stops_supported=False,
        position_targets={
            signal_id: 100 + index
            for index, signal_id in enumerate(
                legacy_signals[:MAX_POSITION_RESOLVER_LOOKUPS]
            )
        },
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("INFO"):
        first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]
        caplog.clear()
        second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert first.position_findings
    assert "resolver_budget_exhausted" in {
        f.detail.get("reason") for f in first.position_findings
    }
    # The unverified lot's open position is still a report finding, and the
    # second pass's identical set logs at INFO instead of ERROR.
    assert second.position_findings
    records = [
        record
        for record in caplog.records
        if record.getMessage() == (
            "Broker reconciliation per-position findings unchanged"
        )
    ]
    assert records
    assert {record.levelname for record in records} == {"INFO"}
    alerts_fired = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_position_mismatch"
    ]
    assert alerts_fired == []




def test_disabling_reconciliation_forgets_the_alert_memory(
    isolated_db, tmp_path, caplog
) -> None:
    """Every deployment on the account opting out clears the streak, the
    report AND the alert memory: re-enabling the setting later must not
    compare the first drifted pass of the fresh configuration against a stale
    signature and log a marker-less INFO instead of paging."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("WARNING"):
        _reconcile(manager, [_deployment()], {ACCOUNT_ID: adapter})
    assert ACCOUNT_ID in manager._position_finding_signatures

    # Disable reconciliation for the account's only deployment.
    disabled = _deployment(settings={"broker_reconciliation_enabled": "false"})
    with caplog.at_level("WARNING"):
        caplog.clear()
        _reconcile(manager, [disabled], {ACCOUNT_ID: adapter})

    assert ACCOUNT_ID not in manager._position_finding_signatures
    assert ACCOUNT_ID not in manager._streaks
    assert ACCOUNT_ID not in manager._reports

    # Re-enabled: the same drift pages again instead of reading as unchanged.
    caplog.clear()
    _reconcile(manager, [_deployment()], {ACCOUNT_ID: adapter})
    paged = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_position_mismatch"
    ]
    assert paged
    assert paged[-1].levelname == "ERROR"


def test_position_mismatches_never_feed_the_streak_or_the_halt(
    isolated_db, tmp_path
) -> None:
    """The served ``mismatches`` flag is deliberately wider than the streak
    input: per-position drift marks the report but only the net-per-symbol
    floor counts passes and halts entries (#422 step 5)."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    report = None
    for _ in range(3):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings
    assert report.ok is False
    assert report.mismatches is True
    assert report.consecutive_mismatches == 0
    assert report.entries_halted_deployment_ids == ()
    assert halted == []


def test_net_clean_pass_releases_a_halt_despite_position_drift(
    isolated_db, tmp_path
) -> None:
    """The halt and its release read ONE expression (``net_drift``). A pass
    whose net book is clean releases a halt the reconciler itself set, even
    with per-position drift still reported: widening only half of that
    expression could refuse entries forever on a net-clean account."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )
    set_live_deployment_entries_halt(
        DEPLOYMENT_ID, {"by": "broker_reconciliation", "at": "now"}
    )
    assert live_deployment_entries_halted(DEPLOYMENT_ID)

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings
    assert report.findings == ()
    assert live_deployment_entries_halted(DEPLOYMENT_ID) is False
    actions = {
        row["action"] for row in list_live_control_audit(target_id=DEPLOYMENT_ID)
    }
    assert "broker_reconciliation_entries_resume" in actions


def test_resolver_budget_noise_clears_once_the_legacy_lots_close(
    isolated_db, tmp_path
) -> None:
    """The cap's budget-exhausted findings are tied to the legacy lots that
    outgrow it: once those lots close, the same account reconciles clean
    instead of serving the noise forever."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    legacy_lots = MAX_POSITION_RESOLVER_LOOKUPS + 2
    signal_ids = [
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )
        for index in range(legacy_lots)
    ]

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(100 + index, 10.0) for index in range(legacy_lots)
        ],
        orders=[],
        stops_supported=False,
        # The surviving lots resolve through the opener resolver, so the
        # second pass spends exactly the budget it has and no more.
        position_targets={
            signal_id: 100 + index
            for index, signal_id in enumerate(signal_ids[:MAX_POSITION_RESOLVER_LOOKUPS])
        },
    )
    manager = _manager(tmp_path, [])

    first = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]
    assert "position_attribution_unreadable" in {
        f.kind for f in first.position_findings
    }

    # Two of the legacy lots close (their entries are fully reduced) and their
    # broker positions close with them: the book is inside the budget again.
    for signal_id in signal_ids[-2:]:
        exit_signal_id, _ = save_live_signal(
            make_live_signal(
                id=uuid4(),
                deployment_id=DEPLOYMENT_ID,
                symbol="AAPL",
                action="sell",
                theoretical_price=100.0,
                timestamp=datetime.now(timezone.utc),
                metadata={
                    "broker_order_id": f"ord-x-{signal_id}",
                    "qty": 10.0,
                    "exit_only": True,
                    "exit_target_signal_id": signal_id,
                },
            )
        )
        _fill(exit_signal_id, broker_order_id=f"ord-x-{signal_id}", qty=10.0)
    adapter.positions = [_position_row(100 + index, 10.0) for index in range(10)]

    second = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert second.position_findings == ()
    assert second.ok is True


def test_unreadable_account_type_logs_and_keeps_the_per_symbol_check(
    isolated_db, tmp_path, caplog
) -> None:
    """A proven cTrader read that fails (``account_type()`` is ``None``) skips
    the per-position pass by design, but says so: the skip is observable
    instead of silent, and the net-per-symbol floor is unchanged."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        account_type=None,
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("WARNING"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True
    # ... but NOT verified-clean: a skipped per-position check reads False so a
    # broker outage cannot serve a green report, even while `ok` stays True by
    # the documented report-only scope.
    assert report.position_check_verified is False
    assert any(
        getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_account_type_unreadable"
        for record in caplog.records
    )


def test_account_type_read_failure_logs_and_skips_the_position_check(
    isolated_db, tmp_path, caplog
) -> None:
    """``account_type()`` raising is an unreadable read: the pass is skipped
    (the per-symbol floor is what still runs) and says so instead of silently
    dropping the per-position check."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    class _RaisingAccountType(FakeHedgedAdapter):
        async def account_type(self) -> str | None:
            raise RuntimeError("trader account read failed")

    deployment = _deployment()
    adapter = _RaisingAccountType(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("WARNING"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.findings == ()
    # `ok` reports the net floor; the skip is the explicit flag.
    assert report.ok is True
    assert report.position_check_verified is False
    assert any(
        getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_account_type_unreadable"
        for record in caplog.records
    )


class _HedgedWithoutResolverAdapter(FakeAdapter):
    """A proven-hedging account whose adapter declares no exit-target resolver.

    The per-position check is per-symbol only: an adapter that cannot name a
    lot's position is not something the reconciler can fail closed on per lot,
    and the net-per-symbol floor still runs.
    """

    async def account_type(self) -> str | None:
        return "hedged"


@pytest.mark.parametrize(
    "account_type,alert",
    [
        ("spread_betting", None),
        ("hedging_typo", "broker_reconciliation_account_type_unknown"),
    ],
)
def test_unknown_account_type_is_logged_and_skips(
    isolated_db, tmp_path, caplog, account_type, alert
) -> None:
    """A type this build does not know means the hedged/netted contract
    drifted: the pass stops running and says so with the observed value, while
    the documented netted/spread_betting scope stays silent."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        account_type=account_type,
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("WARNING"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True
    fired = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_account_type_unknown"
    ]
    if alert is None:
        assert fired == []
    else:
        assert len(fired) == 1
        assert fired[0].data["account_type"] == account_type


def test_a_hung_resolver_read_never_makes_the_net_pass_unreadable(
    isolated_db, tmp_path
) -> None:
    """The report-only phase holds its in-flight reads in their own set, so a
    hung opener-resolver order-list read cannot make the NET pass unreadable
    and count a streak that halts entries on a book that reconciled clean. It
    still fails closed: every lot that needed the resolver stays unverified."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    async def run_with_an_in_flight_resolver_read():
        still_running: set[asyncio.Task] = {
            asyncio.ensure_future(asyncio.Event().wait())
        }
        manager._position_pending_reads[ACCOUNT_ID] = still_running
        try:
            return await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        finally:
            for task in still_running:
                task.cancel()

    reports = asyncio.run(run_with_an_in_flight_resolver_read())
    report = reports[ACCOUNT_ID]

    assert report.unreadable is False
    assert report.findings == ()
    assert report.consecutive_mismatches == 0
    # The in-flight read now stops the pass at the ledger read, before any lot
    # is verified, so the phase reports one unreadable finding and no
    # unclaimed-position noise.
    assert {f.kind for f in report.position_findings} == {
        "position_attribution_unreadable"
    }
    assert report.position_findings[0].detail["reason"] == "read_in_flight"


def test_a_stalled_read_does_not_brick_the_phase(
    isolated_db, tmp_path
) -> None:
    """A read whose worker thread never returns skips the phase a bounded number
    of passes, then the stale task set is dropped and the book is re-verified:
    a permanently unverified account is a silent failure, not an acceptable
    steady state."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
        # Attributed to a position that is no longer open.
        position_targets={signal_id: 999},
    )
    manager = _manager(tmp_path, [])

    async def run_with_a_stalled_read():
        still_running: set[asyncio.Task] = {
            asyncio.ensure_future(asyncio.Event().wait())
        }
        manager._position_pending_reads[ACCOUNT_ID] = still_running
        try:
            return await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        finally:
            for task in still_running:
                task.cancel()

    for _ in range(POSITION_READ_IN_FLIGHT_MAX_PASSES):
        skipped = asyncio.run(run_with_a_stalled_read())[ACCOUNT_ID]
        assert [f.detail.get("reason") for f in skipped.position_findings] == [
            "read_in_flight"
        ]

    # The bound is reached: the phase drops the dead read and runs again - the
    # book is verified (and this lot legitimately has no position), no longer
    # skipped for a read that will never return.
    recovered = asyncio.run(run_with_a_stalled_read())[ACCOUNT_ID]
    assert recovered.position_check_verified is True
    assert "read_in_flight" not in {
        f.detail.get("reason") for f in recovered.position_findings
    }
    assert recovered.position_findings


def test_a_failed_ledger_read_serves_verified_false(isolated_db, tmp_path) -> None:
    """A ledger read that failed mapped no lot, so the pass verified nothing:
    the flag must not live off the previous pass's True, or a ledger wedge
    would serve a green verification while nothing was checked."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    healthy = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    assert (
        _reconcile(manager, [deployment], {ACCOUNT_ID: healthy})[ACCOUNT_ID]
        .position_check_verified
        is True
    )

    from live_runner import broker_reconciliation as broker_reconciliation_module

    def unreadable_ledger(account_id: str):
        raise RuntimeError("database is down")

    import unittest.mock

    with unittest.mock.patch.object(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        unreadable_ledger,
    ):
        failed = _reconcile(manager, [deployment], {ACCOUNT_ID: healthy})[ACCOUNT_ID]

    assert [f.kind for f in failed.position_findings] == [
        "position_attribution_unreadable"
    ]
    assert failed.position_check_verified is False


def test_finding_signature_values_are_stable_across_processes() -> None:
    """Nothing in a finding detail may be hash-ordered: a set, a dict keyed by a
    UUID or any value whose ``str`` depends on PYTHONHASHSEED would make the
    signature differ between processes (or passes) for the same finding set, so
    the digest's contract is pinned here."""
    from live_runner.broker_reconciliation import _finding_signature

    findings = [
        _finding("position_lot_missing", account_id="a", signal_id="s1"),
        _finding(
            "position_lot_qty_mismatch",
            account_id="a",
            deployment_id="d1",
            symbol="AAPL",
            signal_id="s1",
            broker_qty=10.0,
            ledger_qty=10.0,
            qty_tolerance=1e-9,
        ),
        _finding(
            "position_cross_attribution",
            account_id="a",
            deployment_ids=["d1", "d2"],
            signal_ids=["s1", "s2"],
            reasons=["multiple_lots", "persisted_multiple_deployments"],
        ),
        _finding(
            "position_attribution_unreadable",
            account_id="a",
            error="ledger read failed: took 0.812s",
            reason="resolver_budget_exhausted",
            budget_cause="lookup_cap",
        ),
    ]
    for finding in findings:
        for value in finding.detail.values():
            assert not isinstance(value, (set, frozenset)), value
            assert not isinstance(value, dict), value

    first = _finding_signature(findings)
    assert first == _finding_signature(list(findings))
    # The JSON round trip the sink and the report perform is stable too.
    assert json.loads(first) == json.loads(json.dumps(json.loads(first)))


def test_unreadable_position_rows_are_reported(isolated_db, tmp_path) -> None:
    """A broker position row this build cannot read (an adapter edit returning
    objects instead of dicts) is reported, not silently dropped: dropping it
    would serve a verified-clean pass on a book the pass never examined. The
    account path reaches `compare_account_state` first and screams there (the
    net view cannot read such a row either), so the pass's own branch is driven
    directly."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])
    snapshot = BrokerStateSnapshot(
        positions=(
            _position_row(101, 10.0),
            object(),
            {"symbol": "AAPL", "qty": 10.0},
        )
    )

    findings, *_ = asyncio.run(
        manager._position_findings(
            account_id=ACCOUNT_ID,
            adapter=adapter,
            snapshot=snapshot,
            config=BrokerReconciliationConfig(),
            pending=set(),
        )
    )

    unreadable = [
        f for f in findings if f.kind == "position_attribution_unreadable"
    ]
    assert len(unreadable) == 1
    assert unreadable[0].detail["reason"] == "position_row_unreadable"
    assert "1 broker position row(s) could not be read" in unreadable[0].detail["error"]


def test_an_unparseable_attribution_row_bounds_the_damage(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The ledger read is a contract seam: the pass parses what the DB helper
    hands it instead of assuming its ``broker_position_id`` is always an int.
    A helper that ever returns a row this loop cannot parse is a ledger
    disagreeing with itself, and the guard trades that for a counted skip -
    which keeps every other lot verified. Letting the parse raise instead
    would fail the account's whole per-position phase (its outer handler
    reports one unreadable finding and verifies nothing), so the counted skip
    is the smaller failure. The shape line carries the count."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
        position_targets={signal_id: 101},
    )
    manager = _manager(tmp_path, [])

    from live_runner import broker_reconciliation as broker_reconciliation_module

    def seam_drift(account_id: str):
        return [
            {
                "signal_id": signal_id,
                "deployment_id": DEPLOYMENT_ID,
                # A row the current helper contract cannot produce: what
                # reaches the loop if that contract is ever relaxed.
                "broker_position_id": "not-a-position-id",
            }
        ]

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_broker_position_attributions",
        seam_drift,
    )
    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    dropped = [
        f
        for f in report.position_findings
        if "attribution" in f.detail.get("error", "")
    ]
    assert len(dropped) == 1
    assert "could not be parsed and were dropped" in dropped[0].detail["error"]
    # The lot lost no verification: with no usable persisted answer it took the
    # resolver, which answered, so it is not reported as drift.
    assert adapter.resolve_calls == [("AAPL", signal_id)]
    assert report.position_check_verified is True
    assert [f.kind for f in report.position_findings] == [
        "position_attribution_unreadable"
    ]


def test_a_hung_account_type_read_cannot_stall_the_loop(
    isolated_db, tmp_path, caplog, monkeypatch
) -> None:
    """``account_type()`` is a broker read: bounded by its own timeout and
    tracked, so a hang there skips the per-position check (fail closed) instead
    of never returning from ``reconcile_account`` and stalling every later
    account's pass behind it."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    class _HangingAccountType(FakeHedgedAdapter):
        async def account_type(self) -> str | None:
            await asyncio.sleep(1.0)
            return "hedged"

    deployment = _deployment()
    adapter = _HangingAccountType(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    manager = _manager(tmp_path, [])

    import live_runner.broker_reconciliation as broker_reconciliation_module

    monkeypatch.setattr(
        broker_reconciliation_module, "BROKER_READ_TIMEOUT_SECONDS", 0.05
    )

    with caplog.at_level("WARNING"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    # The pass completed: the account type read as unreadable, the
    # per-position check is skipped with the account_type alert, and the
    # net-per-symbol check ran as usual.
    assert report.findings == ()
    assert report.position_findings == ()
    # The net floor reconciled, which is what `ok` reports; the skip is served
    # through the explicit flag, not folded into `ok` (the PR's own semantics).
    assert report.ok is True
    assert report.position_check_verified is False
    assert any(
        getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_account_type_unreadable"
        for record in caplog.records
    )


def test_unchanged_position_findings_never_page(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The finding-set change alert pages once and re-pages on a bounded
    wall-clock cadence; between those pages the unchanged path must not reach
    the ops channel at all. It carries no ``alert`` marker because a marker
    bypasses the alert sink's level floor."""
    import live_runner.broker_reconciliation as reconciliation_module
    from shared import alerts

    class _CountingBackend:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        def send(self, alert) -> None:
            self.sent.append(dict(alert))

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    backend = _CountingBackend()
    monkeypatch.setattr(
        reconciliation_module, "POSITION_MISMATCH_MIN_PAGE_SECONDS", 0.0
    )
    # A short but real dedup window: the re-page must reach the sink AFTER that
    # window, which is the production shape (the cadence is an hour, the sink's
    # window is minutes) shrunk to test scale.
    sink = alerts.AlertSink(backend, dedup_seconds=0.2)
    installed = alerts.install_alert_sink(
        sink=sink,
        env={"OPS_ALERT_WEBHOOK_URL": "https://example.invalid/hook"},
    )
    try:
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        deadline = time.monotonic() + 5.0
        while not backend.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(backend.sent) == 1
        assert backend.sent[0]["alert"] == "broker_reconciliation_position_mismatch"

        # Unchanged passes log a marker-less INFO: the sink's level floor drops
        # it, so nothing new was delivered - and the same digest inside the
        # sink's dedup window would be suppressed even if it were carried.
        for _ in range(3):
            _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        time.sleep(0.25)
        assert backend.sent == [backend.sent[0]]

        # A set nobody acts on still re-pages once the wall-clock cadence
        # passes: one page and then silence would let the drift that motivated
        # the pass vanish. The cadence is seconds, so a fast interval cannot
        # turn it into a flood and a 24 h interval still re-pages hourly.
        monkeypatch.setattr(
            reconciliation_module, "POSITION_FINDING_REPAGE_SECONDS", 0.0
        )
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        deadline = time.monotonic() + 5.0
        while len(backend.sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(backend.sent) == 2
        assert backend.sent[1]["alert"] == "broker_reconciliation_position_mismatch"
        assert backend.sent[1]["data"]["findings_changed"] is False
        assert backend.sent[1]["data"]["unchanged_passes"] >= 4
    finally:
        alerts._reset_for_tests()
        sink.close()
    assert installed is sink


def test_a_changed_finding_set_survives_the_dedup_window(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The sink folds only top-level scope keys into an alert's dedup key, so
    the changed-finding-set alert carries a stable digest of the set: a SECOND
    deployment's drift on the same account inside the 300 s dedup window must
    page rather than be suppressed as a repeat of the first. The per-account
    page window is neutralised so this test exercises the digest, not the page
    limiter (covered by ``test_a_changed_set_inside_the_page_window_logs_info``)."""
    import live_runner.broker_reconciliation as reconciliation_module
    from shared import alerts

    class _CountingBackend:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        def send(self, alert) -> None:
            self.sent.append(dict(alert))

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment_b = _second_deployment(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )
    _entry_signal(
        deployment_b, qty=10.0, broker_order_id="ord-b", position_id=998
    )

    deployments = [_deployment(), _deployment(deployment_id=deployment_b)]
    manager = _manager(tmp_path, [])

    backend = _CountingBackend()
    # Production defaults: a 300 s dedup window that is longer than the
    # shortest reconciliation interval.
    sink = alerts.AlertSink(
        backend, dedup_seconds=alerts.DEFAULT_DEDUP_SECONDS
    )
    alerts.install_alert_sink(
        sink=sink,
        env={"OPS_ALERT_WEBHOOK_URL": "https://example.invalid/hook"},
    )
    monkeypatch.setattr(
        reconciliation_module, "POSITION_MISMATCH_MIN_PAGE_SECONDS", 0.0
    )
    try:
        # First set: deployment B's lot has no open position while deployment
        # A's does (101 stays unclaimed); the symbol still nets clean.
        first_adapter = FakeHedgedAdapter(
            positions=[_position_row(999, 10.0), _position_row(101, 10.0)],
            orders=[],
            stops_supported=False,
        )
        _reconcile(manager, deployments, {ACCOUNT_ID: first_adapter})
        deadline = time.monotonic() + 5.0
        while not backend.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(backend.sent) == 1

        # A different set inside the window (now deployment A's lot is the one
        # missing its position) is a different digest, so it still pages.
        second_adapter = FakeHedgedAdapter(
            positions=[_position_row(998, 10.0), _position_row(101, 10.0)],
            orders=[],
            stops_supported=False,
        )
        _reconcile(manager, deployments, {ACCOUNT_ID: second_adapter})
        deadline = time.monotonic() + 5.0
        while len(backend.sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(backend.sent) == 2
        assert backend.sent[0]["data"][alerts.FINDINGS_DIGEST_KEY] != (
            backend.sent[1]["data"][alerts.FINDINGS_DIGEST_KEY]
        )
    finally:
        alerts._reset_for_tests()
        sink.close()


def test_net_drift_excludes_position_findings(isolated_db, tmp_path) -> None:
    """ONE value drives the halt machine and per-position findings never enter
    it: report-only drift neither starts a streak nor releases/keeps a halt.
    Whoever folds ``position_findings`` into ``net_drift`` must first filter the
    budget/unreadable findings out, or a healthy legacy book halts entries."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    report = None
    for _ in range(3):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings
    assert report.findings == ()
    assert report.consecutive_mismatches == 0
    assert report.entries_halted_deployment_ids == ()
    assert halted == []
    assert report.ok is False
    assert report.mismatches is True


def test_finding_signature_is_stable_across_identical_findings() -> None:
    """The signature hashes identity fields: identical findings hash the same,
    an exception text that varies (an elapsed time, a timestamp) does not move
    it, and a NEW finding kind does. Any future detail key that can vary between
    identical passes belongs in the exclusion set, or every unchanged set reads
    as changed and pages at every interval."""
    from live_runner.broker_reconciliation import _finding_signature

    base = _finding(
        "position_lot_missing",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        broker_position_id=101,
        error="ledger read failed: took 0.812s",
    )
    same = _finding(
        "position_lot_missing",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        broker_position_id=101,
        error="ledger read failed: took 1.234s",
    )
    other = _finding(
        "position_lot_missing",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        broker_position_id=102,
        error="ledger read failed: took 1.234s",
    )

    assert _finding_signature([base]) == _finding_signature([same])
    assert _finding_signature([base]) != _finding_signature([other])
    assert _finding_signature([base]) != _finding_signature([base, same])

    # A dust quantity drift (a partial fill) is a value change, not a new
    # finding set: the same structural finding with a different broker_qty has
    # the same signature, so it does not re-page or bypass the sink's dedup.
    drifted = _finding(
        "position_lot_qty_mismatch",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        broker_position_id=101,
        broker_qty=9.9999,
        ledger_qty=10.0,
        qty_tolerance=1e-9,
    )
    dusted = _finding(
        "position_lot_qty_mismatch",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        broker_position_id=101,
        broker_qty=9.9998,
        ledger_qty=10.0,
        qty_tolerance=1e-9,
    )
    assert _finding_signature([drifted]) == _finding_signature([dusted])
    # The drifted values are still IN the finding detail (the report carries
    # them); only the signature ignores them.
    assert drifted.detail["broker_qty"] == 9.9999


def test_budget_cause_does_not_move_the_finding_signature() -> None:
    """``budget_cause`` names WHICH resolver bound tripped, and which one trips
    first is a per-pass accident: with the same lots unresolved, one pass runs
    out of lookups, the next hits the phase deadline, and a third waits on a read
    that has not landed. Hashing that diagnostic would flip "changed" for an
    unchanged set - an immediate re-page every pass (rate-limited to the page
    window) plus a fresh digest that bypasses the sink's dedup - which is the
    bounded-cadence fatigue the signature exists to avoid. The operator still
    sees the cause in the finding detail; only the identity ignores it."""
    from live_runner.broker_reconciliation import _finding_signature

    capped = _finding(
        "position_attribution_unreadable",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        lot_qty=10.0,
        error=(
            "resolver budget exhausted for AAPL lot sig-1: at most 10 opener "
            "resolver lookups or 60s per pass; this lot stays unverified"
        ),
        reason="resolver_budget_exhausted",
        budget_cause="lookup_cap",
    )
    deadlined = _finding(
        "position_attribution_unreadable",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        lot_qty=10.0,
        error=(
            "resolver budget exhausted for AAPL lot sig-1: at most 10 opener "
            "resolver lookups or 60s per pass; this lot stays unverified"
        ),
        reason="resolver_budget_exhausted",
        budget_cause="phase_deadline",
    )
    waiting = _finding(
        "position_attribution_unreadable",
        account_id="acct-1",
        deployment_id="dep-1",
        symbol="AAPL",
        signal_id="sig-1",
        lot_qty=10.0,
        error=(
            "resolver budget exhausted for AAPL lot sig-1: at most 10 opener "
            "resolver lookups or 60s per pass; this lot stays unverified"
        ),
        reason="resolver_budget_exhausted",
        budget_cause="read_in_flight",
    )

    assert _finding_signature([capped]) == _finding_signature([deadlined])
    assert _finding_signature([capped]) == _finding_signature([waiting])
    # Every cause is still in the detail the report serves, so an operator can
    # tell a lookup cap from a wedged read from the served finding set.
    assert {f.detail["budget_cause"] for f in (capped, deadlined, waiting)} == {
        "lookup_cap",
        "phase_deadline",
        "read_in_flight",
    }


@pytest.mark.parametrize(
    "action,expected",
    [
        ("buy", 10.0),
        ("sell", -10.0),
        ("buy", 10.0),
        ("sell", -10.0),
        ("hold", None),
        ("", None),
        ("short", None),
    ],
)
def test_lot_side_sign(action, expected) -> None:
    """The lot's signed ledger quantity, with an underivable side (an unknown
    action, an unparseable quantity) failing closed to ``None`` so the
    comparison cannot be made and the lot is reported, never silently matched."""
    from live_runner.broker_reconciliation import _lot_side_sign

    # The caller normalises the stored action (lower/strip) before deriving the
    # sign; the derivation itself is exact-case.
    assert _lot_side_sign(10.0, action.strip().lower()) == expected
    assert _lot_side_sign(None, action) is None


def test_resolver_budget_cause_names_the_bound_that_tripped() -> None:
    """The three resolver bounds have different lifetimes and an operator must
    be able to tell them apart from a budget-exhausted finding, so the
    reported cause is decided in one place: a read of this pass's own phase
    still running first (a wedged read keeps tripping the budget until it
    lands, so it is the one with a lifetime an operator can act on), then the
    phase deadline, and the lookup cap last."""
    from live_runner.broker_reconciliation import _resolver_budget_cause

    # A wedged read of this pass owns the answer: reported first, so it is
    # named even when the deadline also ran out while the read was pending.
    assert (
        _resolver_budget_cause(seconds_left=59.0, reads_pending=True)
        == "read_in_flight"
    )
    assert (
        _resolver_budget_cause(seconds_left=0.0, reads_pending=True)
        == "read_in_flight"
    )
    # The deadline outranks the cap: an empty budget reports the deadline even
    # when no lookup was spent.
    assert (
        _resolver_budget_cause(seconds_left=0.0, reads_pending=False)
        == "phase_deadline"
    )
    assert (
        _resolver_budget_cause(seconds_left=-1.0, reads_pending=False)
        == "phase_deadline"
    )
    # Neither dynamic bound tripped, so the cap did.
    assert (
        _resolver_budget_cause(seconds_left=59.0, reads_pending=False)
        == "lookup_cap"
    )


def test_known_non_hedged_account_types_match_the_adapter_contract() -> None:
    """The reconciler's account-type sets are pinned to the adapter's own map:
    a broker variant mapped outside this set would silently stop the
    per-position check on an account the pass should cover, and this test fails
    then instead."""
    from live_runner import broker_reconciliation
    from live_runner.ctrader_adapter import _CTRADER_ACCOUNT_TYPES

    adapter_values = set(_CTRADER_ACCOUNT_TYPES.values())
    assert broker_reconciliation.HEDGED_ACCOUNT_TYPE in adapter_values
    assert broker_reconciliation.KNOWN_NON_HEDGED_ACCOUNT_TYPES == (
        adapter_values - {broker_reconciliation.HEDGED_ACCOUNT_TYPE}
    )


def test_confirmed_position_drift_filters_the_degraded_classes() -> None:
    """The advertised drift-policy change has a filtered, tested entry point:
    the ambiguity, budget and unreadable classes never count as drift, so a
    healthy legacy book past the resolver cap - or a wedged read - cannot refuse
    entries while the net floor is clean."""
    from live_runner.broker_reconciliation import (
        _confirmed_position_drift,
        _net_drift,
    )

    drift = _finding("position_lot_missing", account_id="a", symbol="AAPL")
    budget = _finding(
        "position_attribution_unreadable",
        account_id="a",
        reason="resolver_budget_exhausted",
    )
    in_flight = _finding(
        "position_attribution_unreadable",
        account_id="a",
        reason="read_in_flight",
    )
    # A resolver ``None`` on a symbol that still shows open positions (the
    # fallback population - a legacy lot is the oldest on the book).
    resolver_refusal = _finding(
        "position_attribution_unreadable",
        account_id="a",
        reason="resolver_no_match",
    )
    ambiguous = _finding("position_attribution_ambiguous", account_id="a")
    # An orphan whose possible owners carry MIXED degraded reasons reports
    # ``unverified_attribution`` - still a degraded mode, not drift.
    mixed_owners = _finding(
        "position_without_ledger_lot",
        account_id="a",
        reason="unverified_attribution",
    )
    resolver_unreadable = _finding(
        "position_attribution_unreadable",
        account_id="a",
        reason="resolver_unreadable",
    )

    # Net drift alone still counts.
    assert _net_drift([drift]) is True
    assert _confirmed_position_drift([drift], []) is True
    # Degraded per-position classes alone never do.
    assert _net_drift([]) is False
    assert _confirmed_position_drift([], [budget]) is False
    assert _confirmed_position_drift([], [in_flight]) is False
    assert _confirmed_position_drift([], [resolver_refusal]) is False
    assert _confirmed_position_drift([], [resolver_unreadable]) is False
    assert _confirmed_position_drift([], [mixed_owners]) is False
    assert _confirmed_position_drift([], [ambiguous]) is False
    # A confirmed drift class does, and a mixed set confirms.
    assert _confirmed_position_drift([], [drift]) is True
    assert _confirmed_position_drift([], [budget, drift]) is True
    assert _confirmed_position_drift([], [budget, ambiguous, in_flight]) is False
    # A descriptive `reason` on a genuinely drifted lot (a persisted id naming
    # another symbol's position) must NOT exclude it: only the named degraded
    # classes are dropped, and "has a reason" is not the filter.
    symbol_mismatch = _finding(
        "position_lot_missing",
        account_id="a",
        reason="recorded position 101 is open on MSFT, not AAPL",
    )
    assert _confirmed_position_drift([], [symbol_mismatch]) is True
    assert _confirmed_position_drift([], [drift, symbol_mismatch]) is True


def test_a_stalled_pass_reports_whether_the_book_was_verified(
    isolated_db, tmp_path, caplog
) -> None:
    """A pass that could not verify the book says so in the shape line, and a
    pass that did says that: the flag is read somewhere, not just written."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("INFO"):
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    assert manager._reports[ACCOUNT_ID].position_check_verified is True
    shapes = [
        record
        for record in caplog.records
        if record.getMessage()
        == "Broker reconciliation per-position pass complete"
    ]
    assert shapes
    assert shapes[-1].data["verified"] is True

    # A wedged read: the flag flips and the reason is logged.
    manager._position_pending_reads[ACCOUNT_ID] = set()

    async def run_with_a_wedged_read() -> None:
        still_running: set[asyncio.Task] = {
            asyncio.ensure_future(asyncio.Event().wait())
        }
        manager._position_pending_reads[ACCOUNT_ID] = still_running
        try:
            adapter.positions = [_position_row(101, 10.0)]
            await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        finally:
            for task in still_running:
                task.cancel()

    with caplog.at_level("INFO"):
        caplog.clear()
        asyncio.run(run_with_a_wedged_read())

    assert manager._reports[ACCOUNT_ID].position_check_verified is False
    stalled = [
        record
        for record in caplog.records
        if record.getMessage()
        == "Broker reconciliation per-position pass could not verify"
    ]
    assert stalled
    assert stalled[-1].data["verified"] is False
    assert stalled[-1].data["reason"] == "read_in_flight"


def test_budget_only_position_findings_stay_out_of_the_streak(
    isolated_db, tmp_path
) -> None:
    """A healthy legacy book whose ONLY position findings are the resolver
    budget skipping lots (more open lots than ``MAX_POSITION_RESOLVER_LOOKUPS``)
    is net-clean: the streak and the entry halt stay where they are, so
    folding position findings into the drift term without first filtering the
    budget and unreadable classes is what this pins against."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    lots = MAX_POSITION_RESOLVER_LOOKUPS + 1
    for index in range(lots):
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(100 + index, 10.0) for index in range(lots)],
        orders=[],
        stops_supported=False,
    )
    halted: list[str] = []
    manager = _manager(tmp_path, halted)

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert "resolver_budget_exhausted" in {
        f.detail.get("reason") for f in report.position_findings
    }
    assert report.position_findings
    assert report.findings == ()
    assert report.consecutive_mismatches == 0
    assert report.entries_halted_deployment_ids == ()
    assert halted == []


def test_the_net_floor_recovery_is_logged_beside_a_position_finding(
    isolated_db, tmp_path, caplog
) -> None:
    """The net floor's recovery signal is its OWN: a book whose net streak
    returns to 0 still logs "recovered" while an uncleared per-position
    finding stands. Per-position findings are report-only, so they must not
    silence the net floor's recovery line - which is what happens while the
    line sits inside the clean-pass branch of the position-finding alert."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101)

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 5.0)], orders=[], stops_supported=False
    )
    manager = _manager(tmp_path, [])

    # First pass: the ledger's lot and the broker's book disagree, so the net
    # floor drifts and the streak starts.
    with caplog.at_level("INFO"):
        drifted = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]
        caplog.clear()
        # Second pass: net clean (+10 vs +10), but the lot's position is gone
        # and a position no lot claims stands in its place - a per-position
        # finding on a book whose net streak is back to 0.
        adapter.positions = [_position_row(102, 10.0)]
        recovered = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[
            ACCOUNT_ID
        ]
        lines = [record.getMessage() for record in caplog.records]

    assert drifted.consecutive_mismatches == 1
    assert recovered.consecutive_mismatches == 0
    assert recovered.position_findings
    assert "Broker reconciliation recovered" in lines


@pytest.mark.parametrize("last_lookup_hangs", [False, True])
def test_a_slow_terminal_order_sweep_leaves_the_position_phase_its_full_budget(
    isolated_db, tmp_path, monkeypatch, last_lookup_hangs
) -> None:
    """The per-position phase does not pay for the terminal-order sweep (#631).

    The sweep uses up its whole 60 s, either on slow answers or on a lookup that
    hangs. The account type then needs 50 s of the per-position phase's own 60 s,
    so it is readable only if that window starts after the sweep. The seconds
    pass on the loop's clock, not in real time.
    """
    import live_runner.broker_reconciliation as recon

    monkeypatch.setattr(recon, "ORDER_STATE_LOOKUP_PHASE_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(recon, "POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(recon, "BROKER_READ_TIMEOUT_SECONDS", 60.0)

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    for index in range(3):
        _unfilled_signal(DEPLOYMENT_ID, broker_order_id=f"ord-{index}")

    calls: list[str] = []
    skipped_seconds = 0.0

    class SlowSweepAdapter(FakeHedgedAdapter):
        async def get_order_state(self, order_id: str, *, client_order_id: str = ""):
            nonlocal skipped_seconds
            calls.append(order_id)
            skipped_seconds += 40.0
            if last_lookup_hangs and len(calls) == 2:
                await asyncio.Event().wait()
            return "terminal"

        async def account_type(self) -> str | None:
            nonlocal skipped_seconds
            calls.append("account_type")
            skipped_seconds += 50.0
            await asyncio.sleep(0)
            return "hedged"

    manager = _manager(tmp_path, [])

    async def run_pass() -> AccountReconciliationReport:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: real_time() + skipped_seconds)
        reports = await manager.reconcile_once(
            [_deployment()], {ACCOUNT_ID: SlowSweepAdapter()}
        )
        return reports[ACCOUNT_ID]

    report = asyncio.run(run_pass())

    # Two of the three lookups used the sweep up; the account type came after.
    assert len(calls) == 3
    assert calls[-1] == "account_type"
    assert report.position_check_verified is True
    assert report.position_findings == ()


def test_the_phase_deadline_stops_the_resolver_lookups(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The resolver budget has THREE bounds and the phase deadline is the one a
    lookup-cap test can never reach: each lot also spends the phase's own
    window on its tolerance read, so the window runs out before the cap does
    and the skipped lots must name ``budget_cause=phase_deadline``.

    The loop's clock is moved forward instead of sleeping: a short real window
    also covers the ledger read before the lookups, which can use it up on a
    loaded machine."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    legacy_lots = 8
    skipped_seconds = 0.0
    signals = [
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )
        for index in range(legacy_lots)
    ]

    class SlowToleranceAdapter(FakeHedgedAdapter):
        # The tolerance read is the phase's per-lot cost and it is NOT a
        # tracked broker read, so burning the window here leaves no in-flight
        # read behind: the cause a later lot reports is the deadline itself,
        # which is exactly the bound the cap test cannot reach.
        def position_qty_tolerance(self, symbol: str) -> float:
            nonlocal skipped_seconds
            skipped_seconds += POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS / 5
            return 0.01

    deployment = _deployment()
    adapter = SlowToleranceAdapter(
        positions=[_position_row(100 + index, 10.0) for index in range(legacy_lots)],
        orders=[],
        stops_supported=False,
        position_targets={
            signal_id: 100 + index for index, signal_id in enumerate(signals)
        },
    )
    manager = _manager(tmp_path, [])

    async def run_pass() -> AccountReconciliationReport:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: real_time() + skipped_seconds)
        reports = await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        return reports[ACCOUNT_ID]

    report = asyncio.run(run_pass())

    budgeted = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_attribution_unreadable"
        and finding.detail.get("reason") == "resolver_budget_exhausted"
    ]
    assert budgeted
    # The deadline, not the cap and not an in-flight read, is what tripped.
    assert {
        finding.detail["budget_cause"] for finding in budgeted
    } == {"phase_deadline"}
    # The lookups that did run are bounded by the window, not by the cap.
    assert len(adapter.resolve_calls) < MAX_POSITION_RESOLVER_LOOKUPS
    # Fail closed: the budget-skipped lots stay unverified.
    assert report.ok is False


def test_a_budget_exhausted_book_reports_every_skipped_lot(
    isolated_db, tmp_path
) -> None:
    """A proven-hedging book whose lots all predate ``broker_position_id``
    and exceed the resolver cap is the degraded mode the runbook names, and
    it is LOUD rather than silent: every lot the budget could not reach is
    reported by symbol and signal id, every unclaimed position names its
    possible owners, the account is ``ok: false`` and the net floor stays clean.

    The pass could attribute none of the lots, so ``position_check_verified``
    is ``False`` although it ran (maintainer decision, #631).
    """
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    lots = MAX_POSITION_RESOLVER_LOOKUPS + 2
    signals = [
        _entry_signal(
            DEPLOYMENT_ID,
            qty=10.0,
            broker_order_id=f"ord-{index}",
            position_id=None,
        )
        for index in range(lots)
    ]

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(100 + index, 10.0) for index in range(lots)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    unreadable = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_attribution_unreadable"
    ]
    # Every lot the cap could not reach is named, not just the first.
    assert {finding.detail["signal_id"] for finding in unreadable} == set(signals)
    assert all(
        finding.detail["reason"]
        in {"resolver_budget_exhausted", "resolver_no_match"}
        for finding in unreadable
    )
    # Every unclaimed position names its possible owners, so no orphan reads
    # as a position the platform does not track at all.
    orphans = [
        finding
        for finding in report.position_findings
        if finding.kind == "position_without_ledger_lot"
    ]
    assert len(orphans) == lots
    for orphan in orphans:
        assert orphan.detail["possible_owner_signal_ids"]
        assert orphan.detail["reason"] in {"unverified_attribution", "resolver_no_match"}
    assert report.position_check_verified is False
    assert report.ok is False
    assert report.consecutive_mismatches == 0
    assert report.entries_halted_deployment_ids == ()


def test_one_attributed_lot_keeps_the_book_verified(isolated_db, tmp_path) -> None:
    """Only a book without a single attributed lot reads as unverified (#631):
    the lots the pass could not attribute are named in the findings."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-b", position_id=None)
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0), _position_row(102, 10.0)],
        orders=[],
        stops_supported=False,
    )

    report = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})[
        ACCOUNT_ID
    ]

    assert [finding.kind for finding in report.position_findings] == [
        "position_attribution_unreadable",
        "position_without_ledger_lot",
    ]
    assert report.position_check_verified is True


def test_a_lot_whose_position_is_gone_is_a_verified_result(isolated_db, tmp_path) -> None:
    """A missing position is an answer, not a lot the pass could not attribute."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101)
    adapter = FakeHedgedAdapter(positions=[], orders=[], stops_supported=False)

    report = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})[
        ACCOUNT_ID
    ]

    assert [finding.kind for finding in report.position_findings] == ["position_lot_missing"]
    assert report.position_check_verified is True


def test_a_timestamp_bearing_error_text_does_not_re_page(
    isolated_db, tmp_path, caplog, monkeypatch
) -> None:
    """The finding-set signature hashes identity fields, not exception text:
    a failing read whose message carries an elapsed time or timestamp varies
    every pass, and hashing it would page the alert at every interval instead
    of on change and on the bounded cadence."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    from live_runner import broker_reconciliation as broker_reconciliation_module

    def unreadable_ledger(account_id: str):
        raise RuntimeError(f"database is down for {time.monotonic()}s of waiting")

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        unreadable_ledger,
    )

    with caplog.at_level("INFO"):
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})

    unreadable = {
        f.detail["error"] for f in manager._reports[ACCOUNT_ID].position_findings
    }
    assert len(unreadable) == 1
    paged = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_position_mismatch"
    ]
    # One page for the new set; the identical set re-reads as unchanged even
    # though its error text carries a fresh "elapsed" value every pass.
    assert len(paged) == 1


def test_zero_volume_position_rows_are_skipped_and_counted(
    isolated_db, tmp_path, caplog
) -> None:
    """A broker row with a real position id and no volume has nothing to
    reconcile (the net view drops it the same way), so it is skipped rather than
    reported as a permanent unclaimed position - and counted, so the skip is
    visible. A row whose quantity cannot be read at all is NOT "no volume": it
    stays in the map and fails its claim loudly."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(101, 10.0),
            _position_row(102, 0.0),
        ],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("INFO"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True
    shape = [
        record
        for record in caplog.records
        if record.getMessage()
        == "Broker reconciliation per-position pass complete"
    ]
    assert shape
    assert shape[-1].data["zero_volume_position_rows"] == 1


def test_a_wedged_ledger_read_fails_closed_instead_of_hanging(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The two ledger reads are bounded like the broker ones: a blocked
    database call must not hang ``reconcile_account`` - the loop catches
    exceptions, not a hang, and every later account's pass would stall behind
    this one with no log naming the account."""
    from live_runner import broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    release = threading.Event()

    def wedged(account_id: str):
        release.wait(_WEDGE_BACKSTOP_SECONDS)
        return []

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        wedged,
    )
    monkeypatch.setattr(
        broker_reconciliation_module, "POSITION_DB_READ_TIMEOUT_SECONDS", 0.05
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _run_then_release(
        manager.reconcile_once([deployment], {ACCOUNT_ID: adapter}), release
    )[ACCOUNT_ID]

    # The pass completed: the read failed closed as an unreadable attribution,
    # the net floor still ran, and the account is readable.
    assert report.findings == ()
    assert report.unreadable is False
    assert report.ok is False
    assert [f.kind for f in report.position_findings] == [
        "position_attribution_unreadable"
    ]
    # ``str(TimeoutError())`` is the empty string, so the served error must
    # carry the exception's repr: an operator reading "ledger read failed: "
    # cannot tell a timed-out read from a blank message, which is the whole
    # point of reporting the failure at all.
    assert report.position_findings[0].detail["error"] == (
        "ledger read failed: TimeoutError()"
    )


def test_a_timed_out_prefetched_read_blocks_the_next_pass(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The ledger reads are issued AFTER the broker snapshot, so a read that
    outlives its timeout is still THIS pass's own task - tracked in the
    report-only phase's in-flight set, which is what the next pass reads before
    it issues anything. Untracked, a timed-out read would let every pass pile
    another thread onto the shared executor behind a worker thread nothing can
    reclaim: the book is read as unverified instead (fail closed), and it is
    re-verified only once the straggler has finished."""
    from live_runner import broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    release = threading.Event()

    def wedged(account_id: str):
        release.wait(_WEDGE_BACKSTOP_SECONDS)
        return []

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        wedged,
    )
    monkeypatch.setattr(
        broker_reconciliation_module, "POSITION_DB_READ_TIMEOUT_SECONDS", 0.05
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    async def two_passes() -> list:
        first = await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        second = await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
        return [
            report.position_findings
            for report in (first[ACCOUNT_ID], second[ACCOUNT_ID])
        ]

    first_findings, second_findings = _run_then_release(two_passes(), release)

    # The first pass's read timed out and failed closed.
    assert [f.kind for f in first_findings] == ["position_attribution_unreadable"]
    assert "ledger read failed" in first_findings[0].detail["error"]
    # The straggler is still alive, so the SECOND pass refuses to stack another
    # read on the same executor pool and says the book is unverified instead.
    assert [f.kind for f in second_findings] == ["position_attribution_unreadable"]
    assert second_findings[0].detail["reason"] == "read_in_flight"


def test_a_wedged_ledger_read_is_not_reissued_while_in_flight(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The prefetch must not stack a fresh pair of ledger reads on every pass
    while an earlier one is still wedged: the pass that finds a not-done read
    in the phase's in-flight set issues nothing and lets the phase's own guard
    report ``read_in_flight``. One hung read costs one worker thread, not one
    per pass."""
    import threading

    from live_runner import broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    lots_calls = 0
    release = threading.Event()

    def wedged(account_id: str):
        nonlocal lots_calls
        lots_calls += 1
        release.wait(_WEDGE_BACKSTOP_SECONDS)
        return []

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        wedged,
    )
    monkeypatch.setattr(
        broker_reconciliation_module, "POSITION_DB_READ_TIMEOUT_SECONDS", 0.05
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    async def three_passes() -> list:
        reports = [
            await manager.reconcile_once([deployment], {ACCOUNT_ID: adapter})
            for _ in range(3)
        ]
        return [
            [
                (finding.kind, finding.detail.get("reason"))
                for finding in report[ACCOUNT_ID].position_findings
            ]
            for report in reports
        ]

    kinds = _run_then_release(three_passes(), release)

    # The first pass's read timed out and failed closed; passes two and three
    # found it still in flight and issued NOTHING - before the prefetch was
    # gated, every pass started a fresh wedged read behind the straggler.
    assert lots_calls == 1
    assert kinds[0] == [("position_attribution_unreadable", None)]
    assert kinds[1] == [("position_attribution_unreadable", "read_in_flight")]
    assert kinds[2] == [("position_attribution_unreadable", "read_in_flight")]


def test_a_netted_account_never_reads_the_position_ledger(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """A proven-netted account is per-symbol only: the per-position phase
    returns before the ledger reads, so they are never issued - not prefetched
    ahead of the slow phases and not inside the phase - and a stale in-flight
    read cannot make it serve a per-position finding."""
    import threading

    from live_runner import broker_reconciliation as broker_reconciliation_module

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999
    )

    ledger_calls: list[str] = []

    def wedged(name: str):
        def read(account_id: str):
            ledger_calls.append(name)
            threading.Event().wait(2)
            return []

        return read

    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_account_open_position_lots",
        wedged("lots"),
    )
    monkeypatch.setattr(
        broker_reconciliation_module,
        "list_live_broker_position_attributions",
        wedged("attributions"),
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        account_type="netted",
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    async def passes() -> list:
        reports = []
        for _ in range(3):
            reports.append(
                (
                    await manager.reconcile_once(
                        [deployment], {ACCOUNT_ID: adapter}
                    )
                )[ACCOUNT_ID]
            )
            # A still-running read from an earlier pass (a wedged account-type
            # or ledger read) sits in the phase's in-flight set; a netted
            # account must not let it turn into a per-position finding.
            manager._position_pending_reads.setdefault(ACCOUNT_ID, set()).add(
                asyncio.ensure_future(asyncio.sleep(30))
            )
        return reports

    reports = asyncio.run(asyncio.wait_for(passes(), timeout=15))

    assert ledger_calls == []
    for report in reports:
        assert report.position_findings == ()
        assert report.ok is True
        assert report.position_check_verified is True


def test_a_failed_first_ledger_read_leaves_no_unawaited_coroutine(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """``asyncio.to_thread`` builds a coroutine object, and one nobody awaits
    is not simply dropped: a garbage collection reports it as "coroutine
    'to_thread' was never awaited" - a read object the pass created and lost.
    One pass reads TWO ledger reads, so the second must be built only once the
    first has answered, or a failed or timed-out first read leaks one."""
    import gc
    import warnings

    from live_runner import broker_reconciliation
    from live_runner.broker_reconciliation import BrokerStateSnapshot

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    manager = _manager(tmp_path, [])

    def boom(account_id: str):
        raise RuntimeError("database is down")

    # The module imported the helper directly, so its own binding is what the
    # pass reads.
    monkeypatch.setattr(
        broker_reconciliation, "list_live_account_open_position_lots", boom
    )

    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    snapshot = BrokerStateSnapshot(positions=(_position_row(101, 10.0),))

    async def per_position() -> list:
        findings, *_ = await manager._position_findings(
            account_id=ACCOUNT_ID,
            adapter=adapter,
            snapshot=snapshot,
            config=BrokerReconciliationConfig(),
            pending=set(),
        )
        return findings

    findings = asyncio.run(per_position())
    # The read failed closed, which is the loud path this test rides on.
    assert [f.kind for f in findings] == ["position_attribution_unreadable"]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gc.collect()
        gc.collect()
    assert [
        str(w.message) for w in caught if "never awaited" in str(w.message)
    ] == []


def test_the_net_mismatch_log_precedes_the_per_position_phase(
    isolated_db, tmp_path, caplog, monkeypatch
) -> None:
    """The net floor's own mismatch alert is emitted BEFORE the per-position
    phase runs: the phase is report-only and may spend its whole minute on a
    legacy book, and that latency must not sit in front of the alert that
    carries the drift the entry halt is built from. The halt and its audit are
    still earlier than both."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    manager = _manager(tmp_path, [])

    phase_started_at: list[float] = []
    real_phase = BrokerReconciliationManager._position_findings

    async def recording_phase(self, **kwargs):
        phase_started_at.append(time.time())
        return await real_phase(self, **kwargs)

    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 9.0)], orders=[], stops_supported=False
    )
    monkeypatch.setattr(
        BrokerReconciliationManager, "_position_findings", recording_phase
    )

    with caplog.at_level("WARNING"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    net_alerts = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_mismatch"
    ]
    # The pass really drifts on the net floor, and the per-position phase
    # really ran (on a hedged adapter).
    assert report.mismatches is True
    assert phase_started_at
    assert net_alerts
    # The net floor's alert was EMITTED before the per-position phase started.
    assert net_alerts[0].created < phase_started_at[0]


def test_a_skipped_pass_serves_position_check_verified_false(
    isolated_db, tmp_path
) -> None:
    """A proven-hedged account whose per-position pass was skipped serves
    `position_check_verified: false`, so a skipped pass cannot read identical
    to a verified-clean one at `/api/live/reconciliation`. An unproven netted
    account has nothing to verify and stays True."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    hedged_without_resolver = _HedgedWithoutResolverAdapter(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    netted = FakeHedgedAdapter(
        account_type="netted",
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    skipped = _reconcile(
        manager, [deployment], {ACCOUNT_ID: hedged_without_resolver}
    )[ACCOUNT_ID]
    assert skipped.position_findings == ()
    # `ok` is a deliberate choice too: the net floor reconciled, which is what
    # `ok` reports. PINNED so the skipped-pass green cannot change implicitly.
    assert skipped.ok is True
    assert skipped.position_check_verified is False
    assert skipped.to_dict()["position_check_verified"] is False

    clean_scope = _reconcile(manager, [deployment], {ACCOUNT_ID: netted})[ACCOUNT_ID]
    assert clean_scope.position_findings == ()
    assert clean_scope.position_check_verified is True

    verified = _reconcile(
        manager,
        [deployment],
        {ACCOUNT_ID: FakeHedgedAdapter(
            positions=[_position_row(101, 10.0)],
            orders=[],
            stops_supported=False,
            position_targets={signal_id: 101},
        )},
    )[ACCOUNT_ID]
    assert verified.position_check_verified is True


def test_an_unreadable_broker_pass_serves_position_check_verified_false(
    isolated_db, tmp_path
) -> None:
    """The whole account being unreadable means nothing was verified: the
    verification flag must not live off a previous pass's True, or a broker
    outage would serve a green verification while per-position drift stays
    invisible."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    healthy = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    verified = _reconcile(manager, [deployment], {ACCOUNT_ID: healthy})[ACCOUNT_ID]
    assert verified.position_check_verified is True

    broken = FakeHedgedAdapter(
        positions=None,
        orders=[],
        stops_supported=False,
        positions_error=RuntimeError("broker unreachable"),
    )
    unreadable = _reconcile(manager, [deployment], {ACCOUNT_ID: broken})[ACCOUNT_ID]
    assert unreadable.findings
    assert unreadable.position_findings == ()
    assert unreadable.unreadable is True
    assert unreadable.position_check_verified is False


def test_an_unreadable_position_row_fails_the_account_not_just_the_pass(
    isolated_db, tmp_path, caplog
) -> None:
    """One broker row this build cannot read (an adapter edit returning objects
    instead of dicts) never leaves the account reading verified-clean. The
    NET view cannot read such a row either, so ``compare_account_state`` fails
    closed first and the account serves ``ok: false`` and
    ``position_check_verified: false`` - the per-position phase never runs on a
    snapshot the net pass already refused. The row branch inside the per-position
    pass is the second guard, reached only by driving the pass directly (see
    ``test_unreadable_position_rows_are_reported``): an account-level pass can
    never serve a green verification while a position row went unexamined."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    broken_row = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0), object()],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("INFO"):
        report = _reconcile(manager, [deployment], {ACCOUNT_ID: broken_row})[
            ACCOUNT_ID
        ]

    # The account is unreadable, not green: the net pass refused the snapshot,
    # so no pass - per-symbol or per-position - verified this book.
    assert report.unreadable is True
    assert report.ok is False
    assert report.mismatches is True
    assert report.position_findings == ()
    assert report.position_check_verified is False
    assert any(
        f.kind == "broker_state_unreadable" for f in report.findings
    )
    assert any(
        getattr(record, "data", {}).get("alert")
        == "broker_reconciliation_compare_failed"
        for record in caplog.records
    )


def test_the_written_report_survives_a_non_json_detail(isolated_db, tmp_path) -> None:
    """The report writer hardens its dump the way the signature does: a finding
    detail a future ledger read cannot serialise (a Decimal, a UUID) must not
    raise after the alerts and freeze the served report behind a WARNING."""
    from decimal import Decimal

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    manager = _manager(tmp_path, [])
    manager._reports[ACCOUNT_ID] = AccountReconciliationReport(
        account_id=ACCOUNT_ID,
        generated_at=datetime.now(timezone.utc),
        ok=False,
        unreadable=False,
        position_findings=(
            _finding(
                "position_lot_qty_mismatch",
                account_id=ACCOUNT_ID,
                broker_qty=Decimal("10.5"),
            ),
        ),
    )

    manager.write_report()

    payload = json.loads(manager.report_path.read_text(encoding="utf-8"))
    assert payload["accounts"][ACCOUNT_ID]["ok"] is False


def test_a_second_skip_page_is_gated_per_window(isolated_db, tmp_path, caplog) -> None:
    """Each marker-bearing skip warning is gated to one page per account per
    window: an adapter reporting an unknown account type on every pass pages
    once, not once per pass, and the runbook's cadence claim holds."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        account_type="hedging_typo",
        positions=[_position_row(101, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    with caplog.at_level("WARNING"):
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        first = [
            record
            for record in caplog.records
            if getattr(record, "data", {}).get("alert")
            == "broker_reconciliation_account_type_unknown"
        ]
        caplog.clear()
        _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})
        second = [
            record
            for record in caplog.records
            if getattr(record, "data", {}).get("alert")
            == "broker_reconciliation_account_type_unknown"
        ]

    assert len(first) == 1
    assert second == []


def test_hedged_adapter_without_the_resolver_stays_per_symbol_only(
    isolated_db, tmp_path
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = _HedgedWithoutResolverAdapter(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    assert report.position_findings == ()
    assert report.ok is True


def test_position_attribution_ambiguous_is_reported(isolated_db, tmp_path) -> None:
    """One entry recorded under two broker position ids cannot be attributed:
    the lot stays unverified instead of the first id winning silently."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    _fill_position(signal_id, broker_order_id="ord-a2", qty=10.0, position_id=102)

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0), _position_row(102, 10.0)],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    ambiguous = [
        f
        for f in report.position_findings
        if f.kind == "position_attribution_ambiguous"
    ]
    assert len(ambiguous) == 1
    assert ambiguous[0].detail["signal_id"] == signal_id
    assert ambiguous[0].detail["broker_position_ids"] == [101, 102]
    assert report.ok is False
    # The account's only lot is not attributed, so the book is not verified (#631).
    assert report.position_check_verified is False


def test_ambiguous_and_unreadable_lots_together_leave_the_book_unverified(
    isolated_db, tmp_path
) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    _fill_position(signal_id, broker_order_id="ord-a2", qty=10.0, position_id=102)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-b", position_id=None)
    adapter = FakeHedgedAdapter(
        positions=[_position_row(position_id, 10.0) for position_id in (101, 102, 103)],
        orders=[],
        stops_supported=False,
    )

    report = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})[
        ACCOUNT_ID
    ]

    assert {finding.kind for finding in report.position_findings} == {
        "position_attribution_ambiguous",
        "position_attribution_unreadable",
        "position_without_ledger_lot",
    }
    assert report.position_check_verified is False


def test_persisted_fills_naming_another_deployment_is_cross_attribution(
    isolated_db, tmp_path
) -> None:
    """Position 201 is claimed by deployment A's lot (through the opener
    resolver) while deployment B's recorded fills name it: one position, two
    deployments' evidence - the reason is what tells an operator which."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment_b = _second_deployment(database)
    lot_signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )
    _entry_signal(deployment_b, qty=10.0, broker_order_id="ord-b", position_id=201)
    exit_signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=deployment_b,
            symbol="AAPL",
            action="sell",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-x", "qty": 10.0, "exit_only": True},
        )
    )
    _fill_position(exit_signal_id, broker_order_id="ord-x", qty=10.0, position_id=None)

    deployments = [_deployment(), _deployment(deployment_id=deployment_b)]
    adapter = FakeHedgedAdapter(
        positions=[_position_row(201, 10.0)],
        orders=[],
        stops_supported=False,
        position_targets={lot_signal_id: 201},
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, deployments, {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    cross = [
        f for f in report.position_findings if f.kind == "position_cross_attribution"
    ]
    assert len(cross) == 1
    detail = cross[0].detail
    assert detail["broker_position_id"] == 201
    assert detail["reasons"] == ["persisted_other_deployment"]
    assert detail["deployment_ids"] == sorted([DEPLOYMENT_ID, deployment_b])
    assert detail["signal_ids"] == [lot_signal_id]
    assert report.ok is False


def test_anonymous_position_rows_are_findings(isolated_db, tmp_path) -> None:
    """A broker position row without a usable ``position_id`` can be claimed
    by no lot: it is reported as an unclaimed position with
    ``broker_position_id: None`` instead of being dropped."""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[
            _position_row(101, 10.0),
            {"symbol": "AAPL", "qty": 0.0},
            {"symbol": "AAPL", "qty": 0.0, "position_id": "not-an-id"},
        ],
        orders=[],
        stops_supported=False,
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    extra = [
        f for f in report.position_findings if f.kind == "position_without_ledger_lot"
    ]
    assert len(extra) == 2
    assert {f.detail["broker_position_id"] for f in extra} == {None}
    assert {f.detail["broker_qty"] for f in extra} == {0.0}
    assert {f.kind for f in report.position_findings} == {
        "position_without_ledger_lot"
    }


def test_non_positive_resolver_answer_leaves_the_lot_missing(
    isolated_db, tmp_path
) -> None:
    """The resolver answering 0 (or a negative id) names no position: on a
    symbol with no open positions the lot is missing one rather than claiming
    a position id that cannot exist. (On a symbol that still shows open
    positions the same unusable answer degrades to ``resolver_no_match`` -
    see ``test_a_resolver_none_on_a_symbol_with_open_positions_is_degraded``.)"""
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=None
    )

    deployment = _deployment()
    adapter = FakeHedgedAdapter(
        positions=[],
        orders=[],
        stops_supported=False,
        position_targets={signal_id: 0},
    )
    manager = _manager(tmp_path, [])

    report = _reconcile(manager, [deployment], {ACCOUNT_ID: adapter})[ACCOUNT_ID]

    missing = [
        f for f in report.position_findings if f.kind == "position_lot_missing"
    ]
    assert len(missing) == 1
    assert missing[0].detail["broker_position_id"] is None
    assert missing[0].detail["resolved_via"] == "resolver"


def test_open_lots_stop_at_the_fill_tolerance_floor(isolated_db) -> None:
    """A residual of exactly ``_EXIT_FILL_TOLERANCE`` is a closed lot: the
    boundary is strict, so a dust remainder never reads as an open position."""
    from live_runner.ledger.store import (
        _EXIT_FILL_TOLERANCE,
        list_live_account_open_position_lots,
    )

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={"broker_order_id": "ord-a"},
        )
    )
    # A residual of exactly the floor: a dust remainder, not an open lot.
    _fill(signal_id, broker_order_id="ord-a", qty=2 * _EXIT_FILL_TOLERANCE)
    exit_signal_id, _ = save_live_signal(
        make_live_signal(
            id=uuid4(),
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="sell",
            theoretical_price=100.0,
            timestamp=datetime.now(timezone.utc),
            metadata={
                "broker_order_id": "ord-x",
                "exit_only": True,
                "exit_target_signal_id": signal_id,
            },
        )
    )
    _fill(exit_signal_id, broker_order_id="ord-x", qty=_EXIT_FILL_TOLERANCE)

    lots = list_live_account_open_position_lots(ACCOUNT_ID)

    assert lots == []


def test_open_position_lots_require_an_account_id(isolated_db) -> None:
    from live_runner.ledger.store import list_live_account_open_position_lots

    for account_id in ("", None):
        with pytest.raises(ValueError):
            list_live_account_open_position_lots(account_id)


def test_position_row_helpers_reject_unparseable_values() -> None:
    """A position row whose qty or position id cannot be parsed is unreadable,
    not zero: the parse failures surface as findings, not as a match."""
    from live_runner.broker_reconciliation import BrokerReconciliationManager

    assert BrokerReconciliationManager._position_row_qty({"qty": "abc"}) is None
    assert BrokerReconciliationManager._position_row_qty({"qty": True}) is None
    assert BrokerReconciliationManager._position_row_qty({"qty": float("nan")}) is None
    assert BrokerReconciliationManager._position_row_qty({"qty": None}) is None
    assert BrokerReconciliationManager._position_row_qty({"qty": 2.0}) == 2.0
    assert BrokerReconciliationManager._position_row_id({"position_id": "abc"}) is None
    assert BrokerReconciliationManager._position_row_id({"position_id": 0}) is None
    assert BrokerReconciliationManager._position_row_id({"position_id": -1}) is None
    assert BrokerReconciliationManager._position_row_id({"position_id": 7}) == 7


def test_per_position_defensive_branches_fail_closed(isolated_db, tmp_path, monkeypatch) -> None:
    """The account path fails closed BEFORE these branches - an unreadable
    broker snapshot, an invalid ledger action or a ledger read error each stop
    the whole per-position check there - so they are exercised directly: the
    per-position pass must still fail closed per lot instead of passing."""
    from live_runner import broker_reconciliation
    from live_runner.broker_reconciliation import (
        BrokerReconciliationConfig,
        BrokerStateSnapshot,
    )

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    config = BrokerReconciliationConfig()
    manager = _manager(tmp_path, [])

    async def per_position(adapter, snapshot, *, pending=None):
        findings, *_ = await manager._position_findings(
            account_id=ACCOUNT_ID,
            adapter=adapter,
            snapshot=snapshot,
            config=config,
            pending=set() if pending is None else pending,
        )
        return findings

    hedged = FakeHedgedAdapter(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )

    # An unreadable snapshot returns no position findings at all: the pass
    # itself is the unreadable one.
    unreadable = BrokerStateSnapshot(error="positions unreadable: boom")
    assert asyncio.run(per_position(hedged, unreadable)) == []

    # A lot whose stored action is neither buy nor sell cannot be signed
    # against the broker volume: a mismatch, not a silent pass.
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )
    original_open_lots = broker_reconciliation.list_live_account_open_position_lots
    # The module imported the helper directly, so its own binding is what the
    # pass reads.
    monkeypatch.setattr(
        broker_reconciliation,
        "list_live_account_open_position_lots",
        lambda account_id: [
            {
                "deployment_id": DEPLOYMENT_ID,
                "symbol": "AAPL",
                "signal_id": signal_id,
                "action": "hold",
                "qty": 10.0,
            }
        ],
    )
    snapshot = BrokerStateSnapshot(positions=(_position_row(101, 10.0),))
    findings = asyncio.run(per_position(hedged, snapshot))
    mismatch = [f for f in findings if f.kind == "position_lot_qty_mismatch"]
    assert len(mismatch) == 1
    assert mismatch[0].detail["ledger_qty"] is None
    assert mismatch[0].detail["broker_qty"] == 10.0
    assert mismatch[0].detail["resolved_via"] == "persisted"

    # A broker qty that cannot be parsed is the same failure from the other
    # side.
    monkeypatch.setattr(
        broker_reconciliation,
        "list_live_account_open_position_lots",
        lambda account_id: [
            {
                "deployment_id": DEPLOYMENT_ID,
                "symbol": "AAPL",
                "signal_id": signal_id,
                "action": "buy",
                "qty": 10.0,
            }
        ],
    )
    unparseable = BrokerStateSnapshot(
        positions=({"symbol": "AAPL", "qty": "abc", "position_id": 101},)
    )
    findings = asyncio.run(per_position(hedged, unparseable))
    mismatch = [f for f in findings if f.kind == "position_lot_qty_mismatch"]
    assert len(mismatch) == 1
    assert mismatch[0].detail["broker_qty"] is None
    assert mismatch[0].detail["ledger_qty"] == 10.0

    # A non-finite lot quantity (corrupt fill row) must fail the comparison
    # instead of slipping through it: every NaN comparison is False, so an
    # Inf/NaN residual would otherwise "match" the broker volume and keep the
    # report JSON-unparseable with a NaN in the detail.
    monkeypatch.setattr(
        broker_reconciliation,
        "list_live_account_open_position_lots",
        lambda account_id: [
            {
                "deployment_id": DEPLOYMENT_ID,
                "symbol": "AAPL",
                "signal_id": signal_id,
                "action": "buy",
                "qty": float("inf"),
            }
        ],
    )
    findings = asyncio.run(per_position(hedged, snapshot))
    non_finite = [f for f in findings if f.kind == "position_lot_qty_mismatch"]
    assert len(non_finite) == 1
    assert non_finite[0].detail["lot_qty"] is None
    assert non_finite[0].detail["ledger_qty"] is None
    json.dumps([f.to_dict() for f in findings])

    # A position row whose adapter renamed its quantity key reads as an
    # unparseable qty: loud findings on the first pass, never a silent
    # mis-attribution.
    monkeypatch.setattr(
        broker_reconciliation,
        "list_live_account_open_position_lots",
        lambda account_id: [
            {
                "deployment_id": DEPLOYMENT_ID,
                "symbol": "AAPL",
                "signal_id": signal_id,
                "action": "buy",
                "qty": 10.0,
            }
        ],
    )
    renamed = BrokerStateSnapshot(
        positions=({"symbol": "AAPL", "volume": 10.0, "position_id": 101},)
    )
    findings = asyncio.run(per_position(hedged, renamed))
    mismatch = [f for f in findings if f.kind == "position_lot_qty_mismatch"]
    assert len(mismatch) == 1
    assert mismatch[0].detail["broker_qty"] is None

    # A ledger read failure is an unreadable attribution, not a skipped pass.
    def boom(account_id: str):
        raise RuntimeError("database is down")

    monkeypatch.setattr(broker_reconciliation, "list_live_account_open_position_lots", boom)
    findings = asyncio.run(per_position(hedged, snapshot))
    assert [f.kind for f in findings] == ["position_attribution_unreadable"]
    assert "ledger read failed" in findings[0].detail["error"]

    # A read of this phase still in flight (a hung resolver read or ledger
    # read): the phase stops before it verifies any lot and reports one
    # unreadable finding, so a wedged broker or database cannot pile a thread
    # per pass onto the executor.
    monkeypatch.setattr(
        broker_reconciliation, "list_live_account_open_position_lots", original_open_lots
    )

    async def with_in_flight_read() -> list:
        still_running: set[asyncio.Task] = {
            asyncio.ensure_future(asyncio.Event().wait())
        }
        try:
            findings, *_ = await manager._position_findings(
                account_id=ACCOUNT_ID,
                adapter=hedged,
                snapshot=snapshot,
                config=config,
                pending=still_running,
            )
            return findings
        finally:
            for task in still_running:
                task.cancel()

    findings = asyncio.run(with_in_flight_read())
    assert [f.kind for f in findings] == ["position_attribution_unreadable"]
    assert findings[0].detail["reason"] == "read_in_flight"
    assert "still in flight" in findings[0].detail["error"]
    assert findings[0].detail["account_id"] == ACCOUNT_ID


def test_a_position_qty_at_the_tolerance_is_not_a_mismatch(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """The tolerance comparison is strict: a drift EQUAL to the configured
    tolerance is inside it, only a drift beyond it is a finding. ``>`` versus
    ``>=`` is the difference between a book that pages and one that does not,
    and it is the same reading the net-per-symbol check uses."""
    from live_runner import broker_reconciliation
    from live_runner.broker_reconciliation import (
        BrokerReconciliationConfig,
        BrokerStateSnapshot,
    )

    class PrecisionAdapter(FakeHedgedAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            # A tolerance and a drift both exactly representable in binary
            # floating point, so the boundary is a REAL equality and not a
            # 0.010000000000000009 accident of the encoding.
            return 0.5

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    config = BrokerReconciliationConfig()
    manager = _manager(tmp_path, [])
    signal_id = _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101
    )

    async def per_position(adapter, snapshot):
        findings, *_ = await manager._position_findings(
            account_id=ACCOUNT_ID,
            adapter=adapter,
            snapshot=snapshot,
            config=config,
            pending=set(),
        )
        return findings

    adapter = PrecisionAdapter(
        positions=[_position_row(101, 10.0)], orders=[], stops_supported=False
    )
    one_lot = {
        "deployment_id": DEPLOYMENT_ID,
        "symbol": "AAPL",
        "signal_id": signal_id,
        "action": "buy",
        "qty": 10.0,
    }
    # The module imported the helper directly, so its own binding is what the
    # pass reads.
    monkeypatch.setattr(
        broker_reconciliation,
        "list_live_account_open_position_lots",
        lambda account_id: [dict(one_lot)],
    )

    # Exactly at the tolerance: within it, so not a finding.
    findings = asyncio.run(
        per_position(adapter, BrokerStateSnapshot(positions=(_position_row(101, 10.5),)))
    )
    assert [f.kind for f in findings] == []

    # A hair beyond it: a finding.
    findings = asyncio.run(
        per_position(
            adapter, BrokerStateSnapshot(positions=(_position_row(101, 10.75),))
        )
    )
    mismatch = [f for f in findings if f.kind == "position_lot_qty_mismatch"]
    assert len(mismatch) == 1
    assert mismatch[0].detail["ledger_qty"] == pytest.approx(10.0)
    assert mismatch[0].detail["broker_qty"] == pytest.approx(10.75)
    assert mismatch[0].detail["qty_tolerance"] == pytest.approx(0.5)


def test_list_live_broker_position_attributions_requires_an_account_id(
    isolated_db,
) -> None:
    """The attribution query is scoped by account: an empty id must raise
    rather than broaden the filter, which would return EVERY account's
    recorded positions and cross-attribute one account's lots onto another's
    fills."""
    from live_runner.ledger.store import list_live_broker_position_attributions

    for account_id in ("", "   ", None):
        with pytest.raises(ValueError, match="account id"):
            list_live_broker_position_attributions(account_id)


def test_list_live_broker_position_attributions(isolated_db) -> None:
    """The batch query returns each recorded (signal, deployment, position)
    triple once, across deployments and fill types on the account."""
    from live_runner.ledger.store import list_live_broker_position_attributions

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    deployment_b = _second_deployment(database)
    signal_a = _entry_signal(
        DEPLOYMENT_ID, qty=5.0, broker_order_id="ord-a", position_id=101
    )
    signal_b = _entry_signal(
        deployment_b, qty=5.0, broker_order_id="ord-b", position_id=102
    )

    rows = list_live_broker_position_attributions(ACCOUNT_ID)
    triples = {
        (row["signal_id"], row["deployment_id"], row["broker_position_id"])
        for row in rows
    }
    assert (signal_a, DEPLOYMENT_ID, 101) in triples
    assert (signal_b, deployment_b, 102) in triples

    # A signal whose fills recorded the same position twice still answers with
    # one triple, and a row with no position id (or a non-positive one) is not
    # an attribution at all.
    _fill_position(signal_a, broker_order_id="ord-a", qty=5.0, position_id=101)
    _fill_position(signal_b, broker_order_id="ord-b2", qty=5.0, position_id=0)
    _fill_position(signal_b, broker_order_id="ord-b3", qty=5.0, position_id=None)

    rows = list_live_broker_position_attributions(ACCOUNT_ID)
    triples = [
        (row["signal_id"], row["deployment_id"], row["broker_position_id"])
        for row in rows
    ]
    assert len(triples) == len(set(triples))
    assert sorted(triples) == sorted(
        {(signal_a, DEPLOYMENT_ID, 101), (signal_b, deployment_b, 102)}
    )
    assert all(triple[2] > 0 for triple in triples)


def test_the_skip_page_gate_matches_the_adapters_negative_cache() -> None:
    """Two constants, one cadence, pinned to each other.

    ``POSITION_SKIP_RELOG_SECONDS`` bounds how often the reconciler re-pages a
    skipped per-position pass, and ``_ACCOUNT_TYPE_RETRY_SECONDS`` bounds how
    long the cTrader adapter negatively caches an unreadable account type. They
    are calibrated against each other in the comments, but a comment cannot
    hold two numbers together: retuning one alone either floods the ops channel
    (the gate shorter than the adapter's retry window, so every retry pages
    again) or silences a skip early (the gate longer, so an unreadable account
    type goes quiet before the adapter asks again). Neither is a wrong trade,
    but an operator's only signal that the per-position check has stopped
    running arrives through exactly this page.
    """
    from live_runner.broker_reconciliation import POSITION_SKIP_RELOG_SECONDS
    from live_runner.ctrader_adapter import _ACCOUNT_TYPE_RETRY_SECONDS

    assert POSITION_SKIP_RELOG_SECONDS == _ACCOUNT_TYPE_RETRY_SECONDS


def test_the_lot_claim_pass_is_wired_to_the_phase_deadline_pending_set_and_order(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """#708 verify: the wiring of ``_resolve_lot_claims`` into
    ``_position_findings`` is a contract of its own. The helper must spend the
    SAME phase deadline the ledger reads already spent from, not a fresh
    window. It must register its shielded reads in the caller's ``pending``
    set itself, not a copy, so a hung read stays visible to the next pass.
    And its findings must land between the snapshot findings and the
    orphan findings."""
    import time

    from live_runner import broker_reconciliation
    from live_runner.broker_reconciliation import BrokerStateSnapshot

    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=101)
    manager = _manager(tmp_path, [])

    original_open_lots = broker_reconciliation.list_live_account_open_position_lots

    def slow_open_lots(account_id: str):
        # A ledger read that costs the phase time: a fresh resolver window
        # would start after it, the shared one does not.
        time.sleep(0.3)
        return original_open_lots(account_id)

    monkeypatch.setattr(
        broker_reconciliation, "list_live_account_open_position_lots", slow_open_lots
    )

    seen: dict[str, Any] = {}
    real_helper = manager._resolve_lot_claims

    async def spy(**kwargs: Any):
        seen.update(kwargs)
        result = await real_helper(**kwargs)
        seen["lot_findings"] = list(result.findings)
        return result

    monkeypatch.setattr(manager, "_resolve_lot_claims", spy)

    # 101 holds 7 against the lot's 10: a lot finding. 202 twice: a snapshot
    # (duplicate-row) finding before the loop. 303 claimed by nobody: an
    # orphan after it.
    rows = (
        _position_row(101, 7.0),
        _position_row(202, 5.0),
        _position_row(202, 5.0),
        _position_row(303, 3.0),
    )
    adapter = FakeHedgedAdapter(positions=list(rows), orders=[], stops_supported=False)
    pending: set[asyncio.Task[Any]] = set()

    async def run() -> tuple[list, float]:
        started = asyncio.get_running_loop().time()
        findings, *_ = await manager._position_findings(
            account_id=ACCOUNT_ID,
            adapter=adapter,
            snapshot=BrokerStateSnapshot(positions=rows),
            config=BrokerReconciliationConfig(),
            pending=pending,
        )
        return findings, started

    findings, started = asyncio.run(run())

    assert seen["pending"] is pending
    assert seen["resolver_deadline"] <= (
        started
        + broker_reconciliation.POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS
        + 0.15
    ), "the resolver got a fresh window instead of the shared phase deadline"

    lot_findings = seen["lot_findings"]
    assert lot_findings, [f.kind for f in findings]
    start = findings.index(lot_findings[0])
    assert findings[start : start + len(lot_findings)] == lot_findings
    before = findings[:start]
    after = findings[start + len(lot_findings) :]
    assert before and after, [f.kind for f in findings]
    assert all("202" in repr(f.detail) for f in before), [f.kind for f in before]
    assert any("303" in repr(f.detail) for f in after), [f.kind for f in after]
