from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import shared.backtest_store as _backtest_store
import viewer.core
import viewer.http_helpers
import viewer.live_stats
import viewer.routers.live
import viewer.routers.services
import viewer.routers.verification
import viewer.routers.ws
from live_runner.accounts_store import ensure_live_account
from live_runner.broker_order_conflicts import CONFLICT_SCAN_LIMIT
from shared.db import core as _db_core
from shared.db import models as _db_models
from shared.db.live_models import LiveAccountModel
from shared.models import (
    LiveAccount,
    LiveAccountConfig,
    LiveBalanceRecord,
    LiveDeploymentConfig,
    Service,
    ServiceStatus,
    ServiceType,
)

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))


def test_live_endpoints_return_expected_payloads(monkeypatch, isolated_db):
    # Isolated: without a database fixture this reached the configured database.
    import viewer.main as viewer_main_module

    account_id = "PA3T0MQAGQ51"
    deployment_id = "33333333-3333-3333-3333-333333333333"
    signal_id = "11111111-1111-1111-1111-111111111111"

    accounts = [LiveAccountConfig(id=account_id, broker="alpaca", name="Alpaca Paper")]
    deployments = [
        LiveDeploymentConfig(
            id=deployment_id,
            strategy_name="us_equities_momentum",
            account_id=account_id,
            symbols=["AAPL", "MSFT"],
            timeframe="1h",
            status="ACTIVE",
            signal_source="internal",
            signal_config={},
        )
    ]
    balance = LiveBalanceRecord(
        id=uuid4(),
        account_id=account_id,
        timestamp=datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc),
        balance=10_000.0,
        equity=10_010.0,
    )
    execution_row = {
        "signal_id": signal_id,
        "execution_id": "22222222-2222-2222-2222-222222222222",
        "deployment_id": deployment_id,
        "symbol": "AAPL",
        "action": "buy",
        "theoretical_price": 100.0,
        "actual_price": 100.25,
        "slippage": 0.25,
        "slippage_bps": 25.0,
        "filled_qty": 1.0,
        "commission": 0.01,
        "signal_timestamp": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        "execution_timestamp": datetime(2026, 1, 1, 12, 0, 2, tzinfo=timezone.utc),
        "broker_order_id": "broker-123",
        "signal_metadata": {"qty": 1},
    }

    # Creating a deployment now requires a KNOWN account: the endpoint refuses an
    # unknown one rather than binding a deployment to an arbitrary id. Register
    # the account the test uses so the create call exercises that gate honestly
    # instead of tripping over it.
    monkeypatch.setattr(
        viewer.http_helpers,
        "get_live_account",
        lambda requested: next(
            (account for account in accounts if str(account.id) == str(requested)), None
        ),
    )
    async def _discover_accounts_stub():
        return [
            LiveAccount(
                id=account_id,
                name="Alpaca Paper",
                broker="alpaca",
                balance=10_000.0,
                is_demo=True,
                broker_login=account_id,
            )
        ]

    monkeypatch.setattr(
        viewer.http_helpers, "discover_configured_accounts", _discover_accounts_stub
    )
    monkeypatch.setattr(viewer.http_helpers, "list_live_accounts", lambda: accounts)
    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: deployments)
    monkeypatch.setattr(
        viewer.live_stats,
        "load_live_account_stats_inputs",
        lambda _account_id: (
            [balance] if _account_id == account_id else [],
            [execution_row] if _account_id == account_id else [],
        ),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments_for_account",
        lambda _account_id: deployments if _account_id == account_id else [],
    )
    monkeypatch.setattr(viewer.routers.live, "list_live_balances", lambda _account_id: [balance])
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_signal_executions_for_deployments",
        lambda _deployment_ids: [execution_row],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_deployment_ids_for_account",
        lambda _account_id, _deployments: [_account_id, deployment_id],
    )
    monkeypatch.setattr(
        viewer.live_stats,
        "load_live_account_stats_inputs",
        lambda _account_id: (
            [balance],
            [
                {
                    "signal_id": signal_id,
                    "execution_id": "22222222-2222-2222-2222-222222222222",
                    "deployment_id": deployment_id,
                    "symbol": "AAPL",
                    "action": "buy",
                    "theoretical_price": 100.0,
                    "actual_price": 100.25,
                    "filled_qty": 1.0,
                    "commission": 0.01,
                    "signal_timestamp": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
                    "execution_timestamp": datetime(2026, 1, 1, 12, 0, 2, tzinfo=timezone.utc),
                    "broker_order_id": "broker-123",
                    "signal_metadata": {"qty": 1},
                }
            ],
        ),
    )

    client = TestClient(viewer_main_module.app)

    accounts_resp = client.get("/api/live/accounts")
    assert accounts_resp.status_code == 200
    accounts_payload = accounts_resp.json()
    assert len(accounts_payload) == 1
    assert accounts_payload[0]["id"] == account_id
    assert accounts_payload[0]["is_demo"] is True
    assert accounts_payload[0]["balance"] == 10_000.0
    assert accounts_payload[0]["broker_login"] == account_id
    assert accounts_payload[0]["ctid"] is None

    deployments_resp = client.get("/api/live/deployments")
    assert deployments_resp.status_code == 200
    deployments_payload = deployments_resp.json()
    assert len(deployments_payload) == 1
    assert deployments_payload[0]["status"] == "ACTIVE"
    assert deployments_payload[0]["signal_source"] == "internal"
    assert deployments_payload[0]["signal_config"] == {}

    balances_resp = client.get(f"/api/live/balances/{account_id}")
    assert balances_resp.status_code == 200
    balances_payload = balances_resp.json()
    assert balances_payload["account_id"] == account_id
    assert len(balances_payload["series"]) >= 1
    first_balance = balances_payload["series"][-1]
    assert first_balance["balance"] == 10_000.0
    assert first_balance["equity"] == 10_010.0

    trades_resp = client.get(f"/api/live/trades/{account_id}")
    assert trades_resp.status_code == 200
    trades_payload = trades_resp.json()
    assert trades_payload["account_id"] == account_id
    assert deployment_id in trades_payload["deployment_ids"]
    assert len(trades_payload["trades"]) >= 1
    first_trade = trades_payload["trades"][0]
    assert first_trade["signal_id"] == signal_id
    assert first_trade["actual_price"] == 100.25
    assert first_trade["theoretical_price"] == 100.0
    assert first_trade["slippage"] == 0.25

    stats_resp = client.get(f"/api/live/stats/{account_id}")
    assert stats_resp.status_code == 200
    stats_payload = stats_resp.json()
    assert stats_payload["account_id"] == account_id
    # The single buy execution never closes a round trip, so no trade counts.
    assert stats_payload["total_trades"] == 0
    assert stats_payload["winning_trades"] == 0
    assert stats_payload["losing_trades"] == 0
    assert stats_payload["win_rate"] is None
    assert stats_payload["missing_reasons"]["win_rate"]
    assert stats_payload["total_pnl"] == 0.0
    assert stats_payload["max_drawdown"] == 0.0
    assert stats_payload["max_drawdown_pct"] == 0.0
    assert stats_payload["current_balance"] == 10_000.0
    assert stats_payload["current_equity"] == 10_010.0


def test_live_deployments_crud_endpoints(monkeypatch, isolated_db):
    # Isolated: without a database fixture this reached the configured database.
    import viewer.main as viewer_main_module

    # Local account id is a UUID; the Alpaca account number is broker identity.
    account_id = "59d94c55-f6d3-4c38-ba4d-ec1e22abdbcf"
    ramjet_account_number = "PA3T0MQAGQ51"
    deployment_id = "44444444-4444-4444-4444-444444444444"
    created_deployment = {
        "id": deployment_id,
        "strategy_name": "my_live_strategy",
        "account_id": account_id,
        "symbols": ["AAPL", "MSFT"],
        "symbol_filter": ["AAPL", "MSFT"],
        "timeframe": "1h",
        "status": "ACTIVE",
        "signal_source_type": "internal",
        "signal_source_id": "RAMJET",
        "signal_source": "internal",
        "signal_config": {"wait_candle_close": True},
    }

    # The promotion gate (#165) treats an account whose type discovery does not
    # report as real money. This test is about a demo/paper account, so
    # discovery says so.
    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_live_accounts_payload",
        lambda *args, **kwargs: [
            {"id": account_id, "broker": "alpaca", "is_demo": True, "is_demo_asserted": True}
        ],
    )
    monkeypatch.setattr(
        viewer.routers.services,
        "list_services",
        lambda *args, **kwargs: [
            Service(
                id="88888888-8888-8888-8888-888888888888",
                name="RAMJET",
                type=ServiceType.DISCORD_BOT,
                status=ServiceStatus.RUNNING,
                config={
                    "token_env_key": "DISCORD_BOT_RAMJET_TOKEN",
                    "channel_id": "1431465140905185452",
                },
                created_at=datetime.now(timezone.utc),
            )
        ],
    )
    monkeypatch.setattr(
        viewer.routers.live,
        "_ensure_live_account_for_deployment",
        lambda _account_id: {
            "id": _account_id,
            "broker": "alpaca",
            "name": "Alpaca Paper",
            # Broker-reported identity. Routing is validated against this, not
            # against the local account id, which is a different id space.
            "broker_login": ramjet_account_number,
        },
    )
    monkeypatch.setattr(
        viewer.routers.live,
        "create_live_deployment",
        lambda deployment: LiveDeploymentConfig(
            id=created_deployment["id"],
            strategy_name=deployment.strategy_name,
            account_id=deployment.account_id,
            symbols=deployment.symbols,
            timeframe=deployment.timeframe,
            status="ACTIVE",
            signal_source_type=deployment.signal_source_type,
            signal_source_id=deployment.signal_source_id,
            symbol_filter=deployment.symbol_filter,
            signal_source=deployment.signal_source,
            signal_config=deployment.signal_config,
            settings=deployment.settings,
        ),
    )
    monkeypatch.setattr(
        viewer.routers.live,
        "update_live_deployment_status",
        lambda _deployment_id, _status, *, expected=None: LiveDeploymentConfig(
            id=_deployment_id,
            strategy_name=created_deployment["strategy_name"],
            account_id=created_deployment["account_id"],
            symbols=created_deployment["symbols"],
            timeframe=created_deployment["timeframe"],
            status=_status,
            signal_source_type=created_deployment["signal_source_type"],
            signal_source_id=created_deployment["signal_source_id"],
            symbol_filter=created_deployment["symbol_filter"],
            signal_source=created_deployment["signal_source"],
            signal_config=created_deployment["signal_config"],
        ),
    )
    monkeypatch.setattr(viewer.routers.live, "delete_live_deployment", lambda _deployment_id: True)
    # DELETE reads the row before gating it, so a refused delete can put the
    # previous status back. Stubbed to the status the test pauses to.
    monkeypatch.setattr(
        viewer.routers.live,
        "get_live_deployment",
        lambda _deployment_id: LiveDeploymentConfig(
            id=_deployment_id,
            strategy_name=created_deployment["strategy_name"],
            account_id=created_deployment["account_id"],
            symbols=created_deployment["symbols"],
            timeframe=created_deployment["timeframe"],
            status="PAUSED",
            signal_source_type=created_deployment["signal_source_type"],
            signal_source_id=created_deployment["signal_source_id"],
            symbol_filter=created_deployment["symbol_filter"],
            signal_source=created_deployment["signal_source"],
            signal_config=created_deployment["signal_config"],
        ),
    )

    client = TestClient(viewer_main_module.app)

    create_resp = client.post(
        "/api/live/deployments",
        json={
            "strategy_name": "my_live_strategy",
            "account_id": account_id,
            "symbols": ["AAPL", "MSFT"],
            "timeframe": "1h",
            "signal_source_type": "internal",
            "signal_source_id": "RAMJET",
            "symbol_filter": ["AAPL", "MSFT"],
            "signal_source": "internal",
            "signal_config": {"wait_candle_close": True},
            "settings": {"risk_per_trade_pct": 0.01},
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    assert created["id"] == deployment_id
    assert created["status"] == "ACTIVE"
    assert created["signal_source_type"] == "internal"
    # symbol_filter was a Discord dispatch concept; internal deployments carry none.
    assert created["symbol_filter"] == []
    assert created["signal_source"] == "internal"
    assert created["settings"]["risk_per_trade_pct"] == 0.01

    update_resp = client.put(
        f"/api/live/deployments/{deployment_id}/status",
        # Confirmed as the real client does; the refusal path has its own tests.
        json={
            "status": "PAUSED",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )
    assert update_resp.status_code == 200
    updated = update_resp.json()
    assert updated["id"] == deployment_id
    assert updated["status"] == "PAUSED"

    delete_resp = client.delete(
        f"/api/live/deployments/{deployment_id}"
        f"?confirm_deployment_id={deployment_id}"
    )
    assert delete_resp.status_code == 200
    deleted = delete_resp.json()
    assert deleted["status"] == "deleted"
    assert deleted["id"] == deployment_id


def test_live_deployments_returns_empty_array(monkeypatch):
    import viewer.main as viewer_main_module

    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: [])

    client = TestClient(viewer_main_module.app)
    response = client.get("/api/live/deployments")
    assert response.status_code == 200
    assert response.json() == []


def test_live_deployments_expose_the_entries_halt_marker(monkeypatch):
    import viewer.main as viewer_main_module

    deployment = LiveDeploymentConfig(
        id="66666666-6666-6666-6666-666666666666",
        strategy_name="halted_strategy",
        account_id="acct-halt",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
        signal_source="internal",
        signal_config={},
        settings={
            "broker_reconciliation_entries_halted": {
                "by": "broker_reconciliation",
                "at": "2026-11-21T12:00:00+00:00",
                "account_id": "acct-halt",
            }
        },
    )
    monkeypatch.setattr(
        viewer.http_helpers, "list_live_deployments", lambda: [deployment]
    )

    response = TestClient(viewer_main_module.app).get("/api/live/deployments")

    assert response.status_code == 200
    payload = response.json()[0]
    assert payload["status"] == "ACTIVE"
    assert payload["entries_halted"] is True
    assert payload["entries_halted_by"] == "broker_reconciliation"
    assert payload["entries_halted_at"] == "2026-11-21T12:00:00+00:00"


def test_live_dashboard_endpoint_returns_telemetry(monkeypatch):
    import viewer.main as viewer_main_module

    account = LiveAccountConfig(id="acct-1", broker="alpaca", name="Account One")
    deployment = LiveDeploymentConfig(
        id="55555555-5555-5555-5555-555555555555",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
    )

    monkeypatch.setattr(viewer.http_helpers, "list_live_accounts", lambda: [account])
    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: [deployment])
    monkeypatch.setattr(
        viewer.live_stats,
        "live_account_stats_payload",
        lambda _account_id: {
            "account_id": _account_id,
            "current_equity": 10000.0,
            "current_balance": 9900.0,
            "total_trades": 1,
            "total_pnl": 25.0,
        },
    )

    async def _fake_trades(_account_id):
        return {"account_id": _account_id, "deployment_ids": [str(deployment.id)], "trades": []}

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _fake_trades)

    client = TestClient(viewer_main_module.app)
    response = client.get("/api/live/dashboard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["capital"]["total_equity"] == 10000.0
    assert payload["active_strategies"][0]["strategy_name"] == "live_strategy"
    assert payload["active_strategies"][0]["capital_allocation"] == 1.0


def test_live_dashboard_passes_account_id_to_stats(monkeypatch):
    import viewer.main as viewer_main_module

    account = LiveAccountConfig(id="acct-1", broker="alpaca", name="Account One")
    deployment = LiveDeploymentConfig(
        id="55555555-5555-5555-5555-555555555555",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
    )
    seen_account_ids: list[object] = []

    def _stats(account_id):
        seen_account_ids.append(account_id)
        return {
            "account_id": account_id,
            "current_equity": 10000.0,
            "current_balance": 9900.0,
            "total_trades": 0,
            "total_pnl": 0.0,
        }

    monkeypatch.setattr(viewer.http_helpers, "list_live_accounts", lambda: [account])
    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: [deployment])
    monkeypatch.setattr(
        viewer.live_stats, "live_account_stats_payload", _stats
    )

    async def _fake_trades(_account_id):
        return {"account_id": _account_id, "deployment_ids": [], "trades": []}

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _fake_trades)

    response = TestClient(viewer_main_module.app).get("/api/live/dashboard")

    assert response.status_code == 200
    assert seen_account_ids == ["acct-1"]


def _dashboard_fixture(monkeypatch, viewer_main_module, deployment) -> None:
    """The stubs `get_live_dashboard` needs, so a conflict read is the only variable."""
    account = LiveAccountConfig(id=str(deployment.account_id), broker="alpaca", name="acct")
    monkeypatch.setattr(viewer.http_helpers, "list_live_accounts", lambda: [account])
    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: [deployment])
    monkeypatch.setattr(
        viewer.live_stats,
        "live_account_stats_payload",
        lambda _account_id: {
            "account_id": _account_id,
            "current_equity": 10000.0,
            "current_balance": 9900.0,
            "total_trades": 1,
            "total_pnl": 25.0,
        },
    )

    async def _fake_trades(_account_id):
        return {"account_id": _account_id, "deployment_ids": [], "trades": []}

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _fake_trades)


def test_live_deployments_reports_a_conflict_that_halted_a_deployment(monkeypatch):
    """#126: the conflict is an API fact, not just a log line an operator has to find."""
    import viewer.main as viewer_main_module

    deployment = LiveDeploymentConfig(
        id="55555555-5555-5555-5555-555555555555",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="PAUSED",
    )
    conflict = {
        "signal_id": "11111111-1111-1111-1111-111111111111",
        "deployment_id": str(deployment.id),
        "symbol": "AAPL",
        "broker_order_id": "BRK-AAA",
        "conflicting_broker_order_ids": ["BRK-BBB"],
    }
    conflicted_but_active = LiveDeploymentConfig(
        id="77777777-7777-7777-7777-777777777777",
        strategy_name="about_to_halt",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments",
        lambda: [deployment, LiveDeploymentConfig(
            id="66666666-6666-6666-6666-666666666666",
            strategy_name="other",
            account_id="acct-1",
            symbols=["AAPL"],
            timeframe="1h",
            status="ACTIVE",
        ), conflicted_but_active],
    )
    scan_limits: list[int] = []

    def _conflicts(*args, **kwargs):
        # Record what the endpoint asked for: the fleet-wide read has to carry the
        # shared scan limit, or a conflict older than the database's 200-row default
        # would make this payload answer "no conflict" for a halted deployment.
        scan_limits.append(args[0] if args else kwargs.get("limit"))
        return {
            str(deployment.id): [conflict],
            str(conflicted_but_active.id): [conflict],
        }

    monkeypatch.setattr(
        viewer.routers.live, "deployments_with_broker_order_conflicts", _conflicts
    )

    client = TestClient(viewer_main_module.app)
    payload = client.get("/api/live/deployments").json()

    halted = payload[0]
    assert halted["broker_order_conflicts"] == [conflict]
    assert halted["halted_for_broker_order_conflict"] is True
    # A deployment with no conflict is not reported as halted for one (the ledger was
    # read for it, and it holds nothing)...
    assert payload[1]["broker_order_conflicts"] == []
    assert payload[1]["halted_for_broker_order_conflict"] is False
    # ...and a conflict alone does not imply a halt: a still-ACTIVE deployment carrying
    # one is a conflict the halt is about to land on, and saying otherwise would hide it.
    assert payload[2]["broker_order_conflicts"] == [conflict]
    assert payload[2]["halted_for_broker_order_conflict"] is False
    assert scan_limits and scan_limits[0] == CONFLICT_SCAN_LIMIT, (
        f"the deployments endpoint read the conflict ledger at {scan_limits[0]!r}, "
        "not the shared scan limit, so an older conflict is invisible to operators"
    )


def test_arming_a_deployment_with_an_unresolved_conflict_is_refused(
    monkeypatch, isolated_db_sandbox
) -> None:
    """#311 blocker 2a: the resume path must not be the way out of a conflict halt.

    The halt is re-asserted on the service-sync tick, but that tick is up to 60 s away
    and an ACTIVE write opens entries and the submission claim *now*: an entry inside
    that window is a live order on a deployment whose broker exposure the ledger cannot
    explain. The operator endpoint refuses while the conflict is recorded, names the
    conflicting ids and points at the resolve endpoint - the way out of the halt.
    """
    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-conflict", "alpaca", is_demo=True)
    deployment_id = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(deployment_id),
            account_id="acc-conflict",
            symbols=["EURUSD"],
            timeframe="M15",
            # A fresh deployment is created PAUSED, so this is the state a conflict
            # halt is imposed on. Internal + opted in + a resolvable strategy is
            # the only armable shape left now that Discord ingestion is retired.
            status="PAUSED",
            strategy_name="example_sma",
            settings={"internal_runner_enabled": True},
        )
    )

    # A duplicate delivery carrying a different broker order id: the conflict is
    # recorded on the signal and the deployment is halted by the same transaction.
    from live_runner.ledger.store import save_live_signal
    from shared.models import LiveSignal

    _signal = LiveSignal(
        deployment_id=deployment_id,
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2026, 11, 21, tzinfo=timezone.utc),
        metadata={"discord_message_id": "ord-1", "broker_order_id": "BRK-AAA"},
    )
    save_live_signal(_signal)
    save_live_signal(_signal.model_copy(update={"metadata": {
        "discord_message_id": "ord-1",
        "broker_order_id": "BRK-BBB",
    }}))
    assert database_module.get_live_deployment(deployment_id).status == "PAUSED"

    broker_round_trips: list[str] = []

    async def _must_not_reverify(account_id: str) -> bool:
        broker_round_trips.append(account_id)
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _must_not_reverify
    )

    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{deployment_id}/status",
        # Confirmed, so the 409 is the conflict refusal and not the precondition.
        json={
            "status": "ACTIVE",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "BRK-BBB" in detail
    assert "broker-order-conflicts/resolve" in detail
    # The row is untouched - no fail-open window at all.
    assert database_module.get_live_deployment(deployment_id).status == "PAUSED"
    # Refused before any broker round-trip: no account verification can lift a halt.
    assert broker_round_trips == []

    # The refusal is audited like every other refused live control.
    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == deployment_id and not entry.get("succeeded")
    ]
    assert entries, "the refused activation must be audited"
    assert "conflict" in (entries[0].get("detail") or {}).get("reason", "")

    # Resolve the conflict and the same call is no longer refused for it: the conflict
    # gate is the only thing that changed, so this keeps it from reading as "the
    # deployment can never be armed".
    from live_runner.broker_order_conflicts import resolve_broker_order_conflicts

    resolve_broker_order_conflicts(deployment_id)
    resumed = client.put(
        f"/api/live/deployments/{deployment_id}/status",
        json={
            "status": "ACTIVE",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )
    # The conflict gate is cleared, so the same write now arms this tradeable,
    # broker-confirmed internal deployment; the conflict check no longer fires.
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "ACTIVE"
    assert database_module.get_live_deployment(deployment_id).status == "ACTIVE"


def test_resolving_on_a_missing_deployment_is_a_404_and_is_audited(
    isolated_db_sandbox,
) -> None:
    """The audited control must fail loudly, not 500, for a deployment that is gone."""
    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    missing = str(_uuid.uuid4())
    client = TestClient(viewer_main_module.app)
    response = client.post(
        f"/api/live/deployments/{missing}/broker-order-conflicts/resolve",
        json={
            "confirmed_deployment_id": missing,
            "reason": "closed at the broker",
        },
    )

    assert response.status_code == 404, response.text
    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == missing and not entry.get("succeeded")
    ]
    assert entries, "a refused resolve has to name who tried and what they resolved"
    assert "not found" in (entries[0].get("detail") or {}).get("reason", "")


def test_resolving_reports_a_submission_lease_taken_before_the_call(
    monkeypatch,
) -> None:
    """A lease the endpoint's own snapshot saw is still accounted for.

    The endpoint inventories the submission leases *before* it clears anything, so a lease
    that expires and is reaped between that snapshot and the drain's first poll is still
    part of the ledger. Without the inventory the first poll finds nothing and reports a
    clean resolution for a submission nobody observed - the outcome the operator then
    resumes on.
    """
    from datetime import timedelta

    import viewer.main as viewer_main_module
    from live_runner.deployments_store import LiveDeploymentSubmissionClaim

    deployment_id = "55555555-5555-5555-5555-555555555555"
    monkeypatch.setattr(
        viewer.routers.live,
        "get_live_deployment",
        lambda _id: LiveDeploymentConfig(
            id=deployment_id,
            strategy_name="live_strategy",
            account_id="acct-1",
            symbols=["AAPL"],
            timeframe="1h",
            status="PAUSED",
        ),
    )
    monkeypatch.setattr(
        viewer.routers.live, "resolve_broker_order_conflicts", lambda _id: []
    )

    # A lease that is already past its TTL and was never released: its order's outcome
    # is unknown, so the drain cannot call it clean.
    expired = LiveDeploymentSubmissionClaim(
        token="tok-before-the-call",
        expires_at=viewer.live_control.utcnow_naive() - timedelta(seconds=1),
        expired=True,
    )
    reads: list[str] = []

    def _inventory(_deployment_id):
        reads.append("read")
        # The first read is the endpoint's own snapshot; by the drain's first poll the
        # lease has been reaped by a claim attempt.
        return [expired] if len(reads) == 1 else []

    monkeypatch.setattr(
        viewer.routers.live, "list_live_deployment_submission_claims", _inventory
    )

    client = TestClient(viewer_main_module.app)
    response = client.post(
        f"/api/live/deployments/{deployment_id}/broker-order-conflicts/resolve",
        json={
            "confirmed_deployment_id": deployment_id,
            "reason": "closed at the broker",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["submission_drain_complete"] is False
    assert payload["submission_drain_outcome"] == "INDETERMINATE"
    assert "Verify the broker" in payload["warning"]
    # The inventory was asked for before anything was cleared.
    assert len(reads) >= 2


def test_resolving_keeps_both_warnings_when_nothing_resolved_and_a_drain_did_not(
    monkeypatch,
) -> None:
    """Two different facts about one call; neither overwrites the other.

    The "verify the broker" warning is the one an operator must not lose, and it used to
    be replaced by "no recorded conflict" exactly when the drain was not clean.
    """
    import viewer.main as viewer_main_module

    deployment_id = "55555555-5555-5555-5555-555555555555"
    monkeypatch.setattr(
        viewer.routers.live,
        "get_live_deployment",
        lambda _id: LiveDeploymentConfig(
            id=deployment_id,
            strategy_name="live_strategy",
            account_id="acct-1",
            symbols=["AAPL"],
            timeframe="1h",
            status="PAUSED",
        ),
    )
    monkeypatch.setattr(
        viewer.routers.live, "list_live_deployment_submission_claims", lambda _id: []
    )

    async def _indeterminate_drain(_deployment_id, **_kwargs):
        from viewer.live_control import LiveSubmissionDrainOutcome, LiveSubmissionDrainResult

        return LiveSubmissionDrainResult(
            outcome=LiveSubmissionDrainOutcome.INDETERMINATE,
            in_flight=0,
            expired_unreleased=1,
        )

    monkeypatch.setattr(
        viewer.routers.live, "_drain_live_deployment_submissions", _indeterminate_drain
    )
    monkeypatch.setattr(
        viewer.routers.live, "resolve_broker_order_conflicts", lambda _id: []
    )

    client = TestClient(viewer_main_module.app)
    response = client.post(
        f"/api/live/deployments/{deployment_id}/broker-order-conflicts/resolve",
        json={
            "confirmed_deployment_id": deployment_id,
            "reason": "closed at the broker",
        },
    )

    assert response.status_code == 200, response.text
    warning = response.json()["warning"]
    assert "Verify the broker" in warning
    assert "no recorded broker order id conflict" in warning


def test_a_long_conflict_list_is_bounded_and_says_that_it_was_cut(monkeypatch) -> None:
    """#311 nit: a bounded payload has to say it is bounded.

    A deployment can carry more conflicts than one response should carry, and a silently
    shortened list reads as "these are all of them" to an operator deciding whether to
    resolve. The cut is reported, and the halt flag still answers from the whole list -
    it is the presence of a conflict that halts a deployment, never the count.
    """
    from viewer.live_control import serialize_live_deployment_payload
    from viewer.routers.live import MAX_BROKER_ORDER_CONFLICT_ROWS

    deployment = LiveDeploymentConfig(
        id="55555555-5555-5555-5555-555555555555",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="PAUSED",
    )
    every_conflict = [
        {
            "signal_id": f"{index}" * 8,
            "deployment_id": str(deployment.id),
            "symbol": "AAPL",
            "broker_order_id": "BRK-AAA",
            "conflicting_broker_order_ids": [f"BRK-{index}"],
        }
        for index in range(MAX_BROKER_ORDER_CONFLICT_ROWS + 5)
    ]

    payload = serialize_live_deployment_payload(deployment, every_conflict)

    assert len(payload["broker_order_conflicts"]) == MAX_BROKER_ORDER_CONFLICT_ROWS
    assert payload["broker_order_conflicts_truncated"] is True
    assert payload["halted_for_broker_order_conflict"] is True

    short = serialize_live_deployment_payload(deployment, every_conflict[:1])
    assert short["broker_order_conflicts_truncated"] is False
    # An unread ledger is still "unknown", not "none" - and not "a truncated none".
    unread = serialize_live_deployment_payload(deployment)
    assert unread["broker_order_conflicts"] is None
    assert unread["broker_order_conflicts_truncated"] is False


def test_an_unread_conflict_ledger_is_not_reported_as_confirmed_empty(monkeypatch) -> None:
    """A create response never reads the ledger, so it must not answer for it."""
    import viewer.live_control as live_control_module

    deployment = LiveDeploymentConfig(
        id="55555555-5555-5555-5555-555555555555",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
    )
    payload = live_control_module.serialize_live_deployment_payload(deployment)

    assert payload["broker_order_conflicts"] is None
    assert payload["halted_for_broker_order_conflict"] is False


def test_live_dashboard_reports_broker_order_conflicts(monkeypatch):
    """The dashboard lists ACTIVE rows only, so a halted conflict would be invisible."""
    import viewer.main as viewer_main_module

    deployment = LiveDeploymentConfig(
        id="55555555-5555-5555-5555-555555555555",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="PAUSED",
    )
    _dashboard_fixture(monkeypatch, viewer_main_module, deployment)
    scan_limits: list[int] = []

    def _conflicts(*args, **kwargs):
        scan_limits.append(args[0] if args else kwargs.get("limit"))
        return {
            str(deployment.id): [
                {
                    "signal_id": "11111111-1111-1111-1111-111111111111",
                    "deployment_id": str(deployment.id),
                    "symbol": "AAPL",
                    "broker_order_id": "BRK-AAA",
                    "conflicting_broker_order_ids": ["BRK-BBB"],
                }
            ]
        }

    monkeypatch.setattr(
        viewer.routers.live, "deployments_with_broker_order_conflicts", _conflicts
    )

    client = TestClient(viewer_main_module.app)
    payload = client.get("/api/live/dashboard").json()

    conflicts = payload["broker_order_conflicts"]
    assert conflicts["status"] == "error"
    assert conflicts["deployment_ids"] == [str(deployment.id)]
    assert conflicts["conflicts"][0]["conflicting_broker_order_ids"] == ["BRK-BBB"]
    assert conflicts["truncated"] is False
    # The halted deployment is not in `active_strategies` (it is not ACTIVE), which is
    # exactly why the conflict is reported on its own.
    assert payload["active_strategies"] == []
    # Read once for the whole response, at the shared scan limit: a conflict older
    # than the database's 200-row default would make the dashboard report a clean
    # fleet while a deployment is halted.
    assert scan_limits and scan_limits[0] == CONFLICT_SCAN_LIMIT, (
        f"the dashboard read the conflict ledger at {scan_limits[0]!r}, not the "
        "shared scan limit"
    )


def test_resolving_broker_order_conflicts_requires_confirmation_and_a_reason(
    monkeypatch,
):
    """#126: clearing a conflict asserts something about the broker, so it is gated."""
    import viewer.main as viewer_main_module

    deployment_id = "55555555-5555-5555-5555-555555555555"
    monkeypatch.setattr(
        viewer.routers.live,
        "get_live_deployment",
        lambda _id: LiveDeploymentConfig(
            id=deployment_id,
            strategy_name="live_strategy",
            account_id="acct-1",
            symbols=["AAPL"],
            timeframe="1h",
            status="PAUSED",
        ),
    )
    monkeypatch.setattr(
        viewer.routers.live, "list_live_deployment_submission_claims", lambda _id: []
    )
    cleared: list[str] = []

    def _clear(unused_id):
        cleared.append(str(unused_id))
        return []

    monkeypatch.setattr(viewer.routers.live, "resolve_broker_order_conflicts", _clear)
    client = TestClient(viewer_main_module.app)
    url = f"/api/live/deployments/{deployment_id}/broker-order-conflicts/resolve"

    # No body at all reaches the confirmation gate (428); a body that names no
    # deployment is malformed rather than unconfirmed (422).
    assert client.post(url).status_code == 428
    assert client.post(
        url,
        json={"confirmed_deployment_id": deployment_id, "reason": "closed at broker"},
    ).status_code == 200
    # A confirmation that names another deployment is refused before anything is
    # cleared, and so is one that does not say what was reconciled.
    assert client.post(
        url,
        json={"confirmed_deployment_id": "66666666-6666-6666-6666-666666666666", "reason": "x"},
    ).status_code == 409
    assert client.post(
        url,
        json={"confirmed_deployment_id": deployment_id, "reason": "   "},
    ).status_code == 400
    assert cleared == [deployment_id]


def test_ctrader_top5_endpoint_dry_run(monkeypatch):
    import viewer.main as viewer_main_module

    # The promotion gate (#165) treats an account whose type discovery does not
    # report as real money. This test is about a demo/paper account, so
    # discovery says so.
    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_live_accounts_payload",
        lambda *args, **kwargs: [
            {"id": "ct-1", "broker": "ctrader", "is_demo": True, "is_demo_asserted": True}
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_accounts",
        lambda: [LiveAccountConfig(id="ct-1", broker="ctrader", name="cTrader")],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "bt-1",
                "strategy_name": "fx_breakout",
                "symbols": ["EURUSD"],
                "timeframe": "15m",
                "sharpe_ratio": 1.4,
                "cagr": 0.2,
                "psr": 0.8,
                "max_drawdown": -5,
                "trade_count": 11,
                # C5: deployment shortlist requires OOS evidence.
                "oos_sharpe": 0.9,
            }
        ],
    )

    client = TestClient(viewer_main_module.app)
    response = client.post("/api/live/deployments/ctrader/top5", json={"dry_run": True})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "planned"
    assert payload["deployments"][0]["account_id"] == "ct-1"
    assert payload["deployments"][0]["signal_config"]["source_backtest_id"] == "bt-1"



def test_services_crud_and_logs_endpoints(monkeypatch):
    import viewer.main as viewer_main_module

    service_id = "77777777-7777-7777-7777-777777777777"
    services: dict[str, Service] = {}

    def _list_services(*, service_type=None):
        payload = list(services.values())
        if service_type is None:
            return payload
        return [service for service in payload if service.type == service_type]

    def _create_service(service: Service):
        services[str(service.id)] = service
        return service

    def _get_service(value: str):
        return services.get(value)

    # Mirrors the real signature, including `respect_operator_intent`: a double
    # that does not accept it fails loudly rather than hiding the new contract.
    def _update_service_status(
        value: str, status, *, last_activity=None, respect_operator_intent=True
    ):
        existing = services.get(value)
        if existing is None:
            return None
        updated = existing.model_copy(
            update={
                "status": ServiceStatus(status),
                "last_activity": last_activity or existing.last_activity,
            }
        )
        services[value] = updated
        return updated

    def _delete_service(value: str):
        return services.pop(value, None) is not None

    monkeypatch.setattr(viewer.routers.services, "list_services", _list_services)
    monkeypatch.setattr(viewer.routers.services, "create_service", _create_service)
    monkeypatch.setattr(viewer.routers.services, "get_service", _get_service)
    monkeypatch.setattr(viewer.routers.services, "update_service_status", _update_service_status)
    monkeypatch.setattr(viewer.routers.services, "delete_service", _delete_service)
    monkeypatch.setattr(viewer.core, "_available_log_files", lambda: [])
    monkeypatch.setattr(
        viewer.core,
        "_collect_log_entries",
        lambda _paths, **_kwargs: [
            {
                "line": "Started Discord bot RAMJET",
                "level": "info",
                "path": "live-runner.log",
                "line_number": 1,
                "timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc),
            },
            {
                "line": "Discovered 3 Discord bots: RAMJET, ROCKETFUEL, NITRO",
                "level": "info",
                "path": "live-runner.log",
                "line_number": 2,
                "timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc),
            },
        ],
    )

    client = TestClient(viewer_main_module.app)

    # discord_bot creation is refused (retired source), so the stored row the
    # rest of this test exercises is seeded directly, as a pre-removal row.
    retired_response = client.post(
        "/api/services",
        json={
            "name": "RAMJET",
            "type": "discord_bot",
            "status": "running",
            "config": {
                "token_env_key": "DISCORD_BOT_RAMJET_TOKEN",
                "channel_id": "1431465140905185452",
            },
        },
    )
    assert retired_response.status_code == 400
    assert "retired" in retired_response.json()["detail"]

    services[service_id] = Service(
        id=service_id,
        name="RAMJET",
        type=ServiceType.DISCORD_BOT,
        status=ServiceStatus.RUNNING,
        config={
            "token_env_key": "DISCORD_BOT_RAMJET_TOKEN",
            "channel_id": "1431465140905185452",
        },
        created_at=datetime.now(timezone.utc),
    )

    create_response = client.post(
        "/api/services",
        json={
            "name": "weekly-refresh",
            "type": "scheduled_job",
            "status": "running",
            "config": {"cron": "0 2 * * 1", "job_type": "refresh"},
        },
    )
    assert create_response.status_code == 201
    created = create_response.json()
    assert created["name"] == "weekly-refresh"
    assert created["type"] == "scheduled_job"
    assert created["status"] == "running"

    # The retired discord_bot row is still listed, marked retired.
    discord_list = client.get("/api/services", params={"type": "discord_bot"})
    assert discord_list.status_code == 200
    discord_rows = discord_list.json()
    assert len(discord_rows) == 1
    assert discord_rows[0]["retired"] is True

    list_response = client.get("/api/services")
    assert list_response.status_code == 200
    listed = list_response.json()
    assert {row["name"] for row in listed} == {"RAMJET", "weekly-refresh"}

    detail_response = client.get(f"/api/services/{service_id}")
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == service_id

    status_response = client.put(
        f"/api/services/{service_id}/status",
        json={"status": "paused"},
    )
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "paused"

    logs_response = client.get(f"/api/services/{service_id}/logs")
    assert logs_response.status_code == 200
    logs_payload = logs_response.json()
    assert logs_payload["name"] == "service:RAMJET"
    assert logs_payload["total_lines"] >= 1

    delete_response = client.delete(f"/api/services/{service_id}")
    assert delete_response.status_code == 200
    assert delete_response.json()["status"] == "deleted"


def test_verification_evidence_endpoints(monkeypatch):
    import viewer.main as viewer_main_module

    record = {
        "id": "evidence-1",
        "run_id": "task:abc",
        "component": "scheduler",
        "flow_name": "weekly refresh",
        "category": "service",
        "status": "success",
        "started_at": "2026-04-19T10:00:00+00:00",
        "finished_at": "2026-04-19T10:00:05+00:00",
        "duration_seconds": 5.0,
        "git_sha": "deadbeef",
        "environment": "local",
        "mode": "thread",
        "metadata": {"task_id": "abc"},
        "error_summary": None,
        "evidence_ref": "/tmp/task.log",
        "manual_validation_required": True,
        "source": "scheduler",
        "created_at": "2026-04-19T10:00:05+00:00",
        "updated_at": "2026-04-19T10:00:05+00:00",
    }
    summary = {
        "component": "scheduler",
        "flow_name": "weekly refresh",
        "category": "service",
        "run_count": 3,
        "success_count": 2,
        "failed_count": 1,
        "partial_count": 0,
        "skipped_count": 0,
        "last_status": "success",
        "last_run_at": "2026-04-19T10:00:05+00:00",
        "last_success_at": "2026-04-19T10:00:05+00:00",
        "last_error": "",
        "latest_git_sha": "deadbeef",
        "latest_environment": "local",
        "latest_mode": "thread",
        "manual_validation_required": True,
    }

    captured: dict[str, object] = {}

    def _list_records(**_kwargs):
        return [record]

    def _list_summary(**_kwargs):
        return [summary]

    def _upsert(**kwargs):
        captured.update(kwargs)
        created = dict(record)
        created.update(
            {
                "component": kwargs["component"],
                "flow_name": kwargs["flow_name"],
                "category": kwargs["category"],
                "status": kwargs["status"],
                "metadata": dict(kwargs.get("metadata") or {}),
                "source": kwargs.get("source", ""),
                "manual_validation_required": bool(kwargs.get("manual_validation_required")),
            }
        )
        return created

    monkeypatch.setattr(
        viewer.routers.verification,
        "list_verification_evidence_records",
        _list_records,
    )
    monkeypatch.setattr(
        viewer.routers.verification,
        "list_verification_evidence_summary",
        _list_summary,
    )
    monkeypatch.setattr(viewer.routers.verification, "upsert_verification_evidence", _upsert)

    client = TestClient(viewer_main_module.app)

    list_response = client.get("/api/verification/evidence?component=scheduler&limit=10")
    assert list_response.status_code == 200
    listed = list_response.json()
    assert len(listed) == 1
    assert listed[0]["component"] == "scheduler"
    assert listed[0]["status"] == "success"

    summary_response = client.get("/api/verification/evidence/summary?component=scheduler")
    assert summary_response.status_code == 200
    summaries = summary_response.json()
    assert len(summaries) == 1
    assert summaries[0]["run_count"] == 3
    assert summaries[0]["failed_count"] == 1

    create_response = client.post(
        "/api/verification/evidence",
        json={
            "component": "discord",
            "flow_name": "auth-check",
            "category": "discord",
            "status": "partial",
            "metadata": {"bot": "RAMJET"},
            "manual_validation_required": True,
            "source": "manual-validation",
            "run_id": "discord:auth-check:1",
        },
    )
    assert create_response.status_code == 201
    created = create_response.json()
    assert created["component"] == "discord"
    assert created["flow_name"] == "auth-check"
    assert created["status"] == "partial"
    assert created["metadata"]["bot"] == "RAMJET"
    assert captured["run_id"] == "discord:auth-check:1"


def test_live_stats_endpoint_returns_defaults_for_missing_data(monkeypatch):
    import viewer.main as viewer_main_module

    monkeypatch.setattr(
        viewer.live_stats,
        "load_live_account_stats_inputs",
        lambda _account_id: ([], []),
    )

    client = TestClient(viewer_main_module.app)
    response = client.get("/api/live/stats/unknown-account")

    assert response.status_code == 200
    payload = response.json()
    assert payload["account_id"] == "unknown-account"
    assert payload["total_trades"] == 0
    assert payload["winning_trades"] == 0
    assert payload["losing_trades"] == 0
    assert payload["win_rate"] is None
    assert payload["missing_reasons"]["win_rate"]
    assert payload["total_pnl"] == 0.0
    # No balance snapshots and no closed trades: unknown, not a measured 0 (G22).
    assert payload["current_balance"] is None
    assert payload["current_equity"] is None
    assert payload["max_drawdown"] is None
    assert payload["max_drawdown_pct"] is None


def test_live_stats_endpoint_uses_realized_pnl_and_balance_drawdown(monkeypatch):
    import viewer.main as viewer_main_module
    from live_runner import accounts_store

    # An account the registry cannot name needs stored pip values (#784).
    monkeypatch.setattr(
        accounts_store,
        "get_live_account",
        lambda _account_id: SimpleNamespace(broker="alpaca"),
    )

    account_id = "acc-1"
    balances = [
        LiveBalanceRecord(
            id=uuid4(),
            account_id=account_id,
            timestamp=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
            balance=1000.0,
            equity=1000.0,
        ),
        LiveBalanceRecord(
            id=uuid4(),
            account_id=account_id,
            timestamp=datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc),
            balance=1100.0,
            equity=1110.0,
        ),
        LiveBalanceRecord(
            id=uuid4(),
            account_id=account_id,
            timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
            balance=880.0,
            equity=900.0,
        ),
        LiveBalanceRecord(
            id=uuid4(),
            account_id=account_id,
            timestamp=datetime(2026, 1, 1, 13, 0, tzinfo=timezone.utc),
            balance=950.0,
            equity=960.0,
        ),
    ]

    execution_rows = [
        {
            "symbol": "AAPL",
            "action": "buy",
            "actual_price": 100.0,
            "filled_qty": 1.0,
            "execution_timestamp": datetime(2026, 1, 1, 10, 5, tzinfo=timezone.utc),
        },
        {
            "symbol": "AAPL",
            "action": "sell",
            "actual_price": 110.0,
            "filled_qty": 1.0,
            "execution_timestamp": datetime(2026, 1, 1, 10, 10, tzinfo=timezone.utc),
        },
        {
            "symbol": "AAPL",
            "action": "buy",
            "actual_price": 100.0,
            "filled_qty": 1.0,
            "execution_timestamp": datetime(2026, 1, 1, 10, 15, tzinfo=timezone.utc),
        },
        {
            "symbol": "AAPL",
            "action": "sell",
            "actual_price": 90.0,
            "filled_qty": 1.0,
            "execution_timestamp": datetime(2026, 1, 1, 10, 20, tzinfo=timezone.utc),
        },
        {
            "symbol": "AAPL",
            "action": "buy",
            "actual_price": 105.0,
            "filled_qty": 1.0,
            "execution_timestamp": datetime(2026, 1, 1, 10, 25, tzinfo=timezone.utc),
        },
    ]
    monkeypatch.setattr(
        viewer.live_stats,
        "load_live_account_stats_inputs",
        lambda _account_id: (balances, execution_rows),
    )

    client = TestClient(viewer_main_module.app)
    response = client.get(f"/api/live/stats/{account_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["account_id"] == account_id
    # Two closed round trips (one win, one loss); the trailing open buy does
    # not count, and win rate is 1/2 closed trades, not 1/5 executions.
    assert payload["total_trades"] == 2
    assert payload["winning_trades"] == 1
    assert payload["losing_trades"] == 1
    assert payload["win_rate"] == 50.0
    assert payload["total_pnl"] == 0.0
    assert payload["current_balance"] == 950.0
    assert payload["current_equity"] == 960.0
    assert payload["max_drawdown"] == 220.0
    assert payload["max_drawdown_pct"] == 20.0


def test_live_quote_and_positions_endpoints(monkeypatch):
    import viewer.main as viewer_main_module

    account_id = "alpaca-paper"
    monkeypatch.setattr(
        viewer.http_helpers,
        "get_live_account",
        lambda _account_id: (
            LiveAccountConfig(
                id=account_id,
                broker="alpaca",
                name="Alpaca Paper",
                broker_login="paper-login",
            )
            if _account_id == account_id
            else None
        ),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "resolve_alpaca_credentials",
        lambda **kwargs: ("api-key", "secret-key", True),
    )

    class _FakeAlpacaAdapter:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def get_positions(self):
            return [
                {
                    "symbol": "AAPL",
                    "qty": 2.0,
                    "entry_price": 100.0,
                    "current_price": 101.5,
                    "unrealized_pnl": 3.0,
                }
            ]

    class _FakeMarketDataService:
        async def get_quote_payload(self, symbol: str):
            return {
                "symbol": symbol.upper(),
                "latest": {
                    "symbol": symbol.upper(),
                    "timestamp": "2026-01-01T10:00:00+00:00",
                    "time": 1767261600.0,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.5,
                    "close": 100.8,
                    "volume": 1234.0,
                },
                "bars": [
                    {
                        "symbol": symbol.upper(),
                        "timestamp": "2026-01-01T10:00:00+00:00",
                        "time": 1767261600.0,
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.5,
                        "close": 100.8,
                        "volume": 1234.0,
                    }
                ],
            }

    monkeypatch.setattr(viewer.http_helpers, "AlpacaLiveAdapter", _FakeAlpacaAdapter)
    monkeypatch.setattr(viewer.http_helpers, "_live_market_data_service", _FakeMarketDataService())

    client = TestClient(viewer_main_module.app)

    quote_resp = client.get("/api/live/quotes/AAPL")
    assert quote_resp.status_code == 200
    quote_payload = quote_resp.json()
    assert quote_payload["symbol"] == "AAPL"
    assert quote_payload["latest"]["close"] == 100.8

    positions_resp = client.get(f"/api/live/positions/{account_id}")
    assert positions_resp.status_code == 200
    positions_payload = positions_resp.json()
    assert positions_payload["account_id"] == account_id
    assert positions_payload["positions"] == [
        {
            "symbol": "AAPL",
            "qty": 2.0,
            "entry_price": 100.0,
            "current_price": 101.5,
            "unrealized_pnl": 3.0,
        }
    ]


def test_live_positions_endpoint_keeps_unknown_unrealized_pnl_null(monkeypatch):
    """An absent or non-finite unrealized P&L is unknown, not a measured 0 (G22)."""
    import viewer.main as viewer_main_module

    account_id = "alpaca-paper"
    monkeypatch.setattr(
        viewer.http_helpers,
        "get_live_account",
        lambda _account_id: (
            LiveAccountConfig(
                id=account_id,
                broker="alpaca",
                name="Alpaca Paper",
                broker_login="paper-login",
            )
            if _account_id == account_id
            else None
        ),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "resolve_alpaca_credentials",
        lambda **kwargs: ("api-key", "secret-key", True),
    )

    class _FakeAlpacaAdapter:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def get_positions(self):
            return [
                {
                    "symbol": "AAPL",
                    "qty": 2.0,
                    "entry_price": 100.0,
                    "current_price": 101.5,
                    # The broker did not state it: absent, not zero.
                },
                {
                    "symbol": "MSFT",
                    "qty": -1.0,
                    "entry_price": 200.0,
                    "current_price": 199.0,
                    "unrealized_pnl": float("nan"),
                },
                {
                    "symbol": "TSLA",
                    "qty": 1.0,
                    "entry_price": 300.0,
                    "current_price": 310.0,
                    # A bool is corrupt data, not a measured 1.0/0.0.
                    "unrealized_pnl": True,
                },
            ]

    monkeypatch.setattr(viewer.http_helpers, "AlpacaLiveAdapter", _FakeAlpacaAdapter)

    client = TestClient(viewer_main_module.app)
    response = client.get(f"/api/live/positions/{account_id}")
    assert response.status_code == 200
    positions = response.json()["positions"]
    assert positions[0]["unrealized_pnl"] is None
    assert positions[1]["unrealized_pnl"] is None
    assert positions[2]["unrealized_pnl"] is None


def test_optional_float_rejects_bool_and_non_finite():
    """Corrupt stored values stay unknown, never a measured 1.0/0.0 (G22)."""
    import viewer.http_helpers

    assert viewer.http_helpers._optional_float(True) is None
    assert viewer.http_helpers._optional_float(False) is None
    assert viewer.http_helpers._optional_float(float("nan")) is None
    assert viewer.http_helpers._optional_float(float("inf")) is None
    assert viewer.http_helpers._optional_float("garbage") is None
    assert viewer.http_helpers._optional_float(None) is None
    assert viewer.http_helpers._optional_float(1.5) == 1.5
    # An int outside float64 range raises OverflowError in float(), not
    # ValueError: it must degrade to unknown, not crash the endpoint.
    assert viewer.http_helpers._optional_float(10**5000) is None


def test_live_quote_endpoint_returns_404_when_no_data(monkeypatch):
    import viewer.main as viewer_main_module

    class _FakeMarketDataService:
        async def get_quote_payload(self, symbol: str):
            return {"symbol": symbol.upper(), "latest": None, "bars": []}

    monkeypatch.setattr(viewer.http_helpers, "_live_market_data_service", _FakeMarketDataService())

    client = TestClient(viewer_main_module.app)
    response = client.get("/api/live/quotes/TSLA")
    assert response.status_code == 404


def test_live_signals_endpoint_returns_signal_log(monkeypatch):
    import viewer.main as viewer_main_module

    account_id = "alpaca-paper"
    deployment_id = "55555555-5555-5555-5555-555555555555"
    now = datetime.now(timezone.utc)

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments_for_account",
        lambda _account_id: (
            [
                LiveDeploymentConfig.model_validate(
                    {
                        "id": deployment_id,
                        "strategy_name": "discord_scalper",
                        "account_id": account_id,
                        "symbols": ["AAPL"],
                        "timeframe": "1m",
                        "status": "ACTIVE",
                        "signal_source": "discord",
                        "signal_config": {"wait_candle_close": True},
                        "settings": {},
                    },
                    context={"stored_row": True},
                )
            ]
            if _account_id == account_id
            else []
        ),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_deployment_ids_for_account",
        lambda _account_id, _deployments: [_account_id, deployment_id],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_signals_for_deployments",
        lambda _deployment_ids, limit=200: [
            {
                "signal_id": "sig-1",
                "deployment_id": deployment_id,
                "symbol": "AAPL",
                "action": "buy",
                "source": "discord",
                "theoretical_price": 150.25,
                "signal_timestamp": now,
                "signal_metadata": {
                    "source": "discord",
                    "timeframe": "1m",
                    "wait_for_candle_close": True,
                    "discord_content": "BUY AAPL @ 150.25",
                },
                "execution_id": None,
                "execution_timestamp": None,
                "actual_price": None,
                "filled_qty": None,
                "commission": None,
                "broker_order_id": None,
            }
        ],
    )

    client = TestClient(viewer_main_module.app)
    response = client.get(f"/api/live/signals/{account_id}?limit=50")
    assert response.status_code == 200

    payload = response.json()
    assert payload["account_id"] == account_id
    assert deployment_id in payload["deployment_ids"]
    assert len(payload["signals"]) == 1

    signal = payload["signals"][0]
    assert signal["signal_id"] == "sig-1"
    assert signal["symbol"] == "AAPL"
    assert signal["source"] == "discord"
    assert signal["status"] in {"Waiting", "Pending"}
    assert signal["waiting_for_candle_close"] is True
    assert signal["raw_message"] == "BUY AAPL @ 150.25"
    assert signal["execution_id"] is None


def test_live_signals_endpoint_keeps_unknown_commission_unknown(monkeypatch):
    """A corrupt stored commission is null on the signals payload too (G22)."""
    import viewer.main as viewer_main_module

    account_id = "alpaca-paper"
    deployment_id = "55555555-5555-5555-5555-555555555555"
    now = datetime.now(timezone.utc)

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments_for_account",
        lambda _account_id: [],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_deployment_ids_for_account",
        lambda _account_id, _deployments: [deployment_id],
    )
    bad_commissions = [None, float("nan"), "garbage", True, -1.0]
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_signals_for_deployments",
        lambda _deployment_ids, limit=200: [
            {
                "signal_id": f"sig-{index}",
                "deployment_id": deployment_id,
                "symbol": "AAPL",
                "action": "buy",
                "source": "internal",
                "theoretical_price": 150.25,
                "signal_timestamp": now,
                "signal_metadata": {},
                "execution_id": None,
                "execution_timestamp": None,
                "actual_price": None,
                "filled_qty": None,
                "commission": commission,
                "broker_order_id": None,
            }
            for index, commission in enumerate(bad_commissions)
        ],
    )

    client = TestClient(viewer_main_module.app)
    response = client.get(f"/api/live/signals/{account_id}?limit=50")
    assert response.status_code == 200

    commissions = [signal["commission"] for signal in response.json()["signals"]]
    assert commissions == [None] * len(bad_commissions)


def test_live_accounts_websocket_streams_snapshot_and_update(monkeypatch):
    import viewer.main as viewer_main_module

    snapshots = iter(
        [
            {
                "accounts": [
                    {
                        "id": "acc-1",
                        "broker": "alpaca",
                        "name": "Primary",
                        "balance": 10_000.0,
                        "equity": 10_000.0,
                        "is_demo": True,
                    }
                ]
            },
            {
                "accounts": [
                    {
                        "id": "acc-1",
                        "broker": "alpaca",
                        "name": "Primary",
                        "balance": 10_015.5,
                        "equity": 10_020.0,
                        "is_demo": True,
                    }
                ]
            },
        ]
    )
    latest_payload = {
        "accounts": [
            {
                "id": "acc-1",
                "broker": "alpaca",
                "name": "Primary",
                "balance": 10_015.5,
                "equity": 10_020.0,
                "is_demo": True,
            }
        ]
    }

    def _next_payload() -> dict[str, object]:
        nonlocal latest_payload
        try:
            latest_payload = next(snapshots)
        except StopIteration:
            pass
        return latest_payload

    monkeypatch.setattr(viewer.routers.ws, "_live_accounts_stream_payload", _next_payload)
    monkeypatch.setattr(viewer.routers.ws, "_LIVE_WS_ACCOUNTS_POLL_SECONDS", 0.05)
    monkeypatch.setattr(viewer.routers.ws, "_LIVE_WS_HEARTBEAT_SECONDS", 5.0)

    client = TestClient(viewer_main_module.app)
    with client.websocket_connect("/ws/live/accounts") as websocket:
        first = websocket.receive_json()
        second = websocket.receive_json()

    assert first["type"] == "snapshot"
    assert first["topic"] == "live.accounts"
    assert first["data"]["accounts"][0]["balance"] == 10_000.0

    assert second["type"] == "update"
    assert second["topic"] == "live.accounts"
    assert second["data"]["accounts"][0]["equity"] == 10_020.0


def test_live_signals_websocket_streams_account_payload(monkeypatch):
    import viewer.main as viewer_main_module

    calls: list[tuple[str, int]] = []

    async def _signals_payload(account_id: str, *, limit: int = 200) -> dict[str, object]:
        calls.append((account_id, limit))
        return {
            "account_id": account_id,
            "deployment_ids": ["dep-1"],
            "signals": [
                {
                    "signal_id": "sig-1",
                    "deployment_id": "dep-1",
                    "symbol": "AAPL",
                    "action": "buy",
                    "status": "Pending",
                    "source": "discord",
                    "execution_id": None,
                    "signal_timestamp": "2026-01-01T10:00:00+00:00",
                    "signal_time": 1767261600.0,
                    "execution_timestamp": "",
                    "execution_time": 0.0,
                    "theoretical_price": 100.0,
                    "actual_price": None,
                    "filled_qty": None,
                    "commission": None,
                    "broker_order_id": None,
                    "signal_metadata": {},
                    "raw_message": None,
                    "waiting_for_candle_close": False,
                    "waiting_countdown_seconds": None,
                }
            ],
        }

    monkeypatch.setattr(viewer.http_helpers, "_live_signals_payload", _signals_payload)

    client = TestClient(viewer_main_module.app)
    with client.websocket_connect("/ws/live/test-account/signals") as websocket:
        snapshot = websocket.receive_json()

    assert snapshot["type"] == "snapshot"
    assert snapshot["topic"] == "live.signals.test-account"
    assert snapshot["data"]["account_id"] == "test-account"
    assert calls[0] == ("test-account", 200)


def test_live_positions_websocket_streams_account_payload(monkeypatch):
    import viewer.main as viewer_main_module

    calls: list[str] = []

    async def _positions_payload(account_id: str) -> dict[str, object]:
        calls.append(account_id)
        return {
            "account_id": account_id,
            "positions": [
                {
                    "symbol": "AAPL",
                    "qty": 1.0,
                    "entry_price": 100.0,
                    "current_price": 101.0,
                    "unrealized_pnl": 1.0,
                }
            ],
        }

    monkeypatch.setattr(viewer.http_helpers, "_live_positions_payload", _positions_payload)

    client = TestClient(viewer_main_module.app)
    with client.websocket_connect("/ws/live/test-account/positions") as websocket:
        snapshot = websocket.receive_json()

    assert snapshot["type"] == "snapshot"
    assert snapshot["topic"] == "live.positions.test-account"
    assert snapshot["data"]["account_id"] == "test-account"
    assert calls[0] == "test-account"


def test_live_executions_websocket_streams_account_payload(monkeypatch):
    import viewer.main as viewer_main_module

    calls: list[str] = []

    async def _executions_payload(account_id: str) -> dict[str, object]:
        calls.append(account_id)
        return {
            "account_id": account_id,
            "deployment_ids": ["dep-1"],
            "trades": [
                {
                    "signal_id": "sig-1",
                    "execution_id": "exe-1",
                    "deployment_id": "dep-1",
                    "account_id": account_id,
                    "symbol": "AAPL",
                    "action": "buy",
                    "theoretical_price": 100.0,
                    "actual_price": 100.1,
                    "slippage": 0.1,
                    "slippage_bps": 10.0,
                    "filled_qty": 1.0,
                    "commission": 0.01,
                    "signal_timestamp": "2026-01-01T10:00:00+00:00",
                    "signal_time": 1767261600.0,
                    "execution_timestamp": "2026-01-01T10:00:01+00:00",
                    "execution_time": 1767261601.0,
                    "broker_order_id": "order-1",
                    "signal_metadata": {},
                }
            ],
        }

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _executions_payload)

    client = TestClient(viewer_main_module.app)
    with client.websocket_connect("/ws/live/test-account/executions") as websocket:
        snapshot = websocket.receive_json()

    assert snapshot["type"] == "snapshot"
    assert snapshot["topic"] == "live.executions.test-account"
    assert snapshot["data"]["account_id"] == "test-account"
    assert calls[0] == "test-account"


def test_live_executions_websocket_streams_snapshot_and_update(monkeypatch):
    import viewer.main as viewer_main_module

    snapshots = iter(
        [
            {
                "account_id": "test-account",
                "deployment_ids": ["dep-1"],
                "trades": [
                    {
                        "signal_id": "sig-1",
                        "execution_id": "exe-1",
                        "deployment_id": "dep-1",
                        "account_id": "test-account",
                        "symbol": "AAPL",
                        "action": "buy",
                        "theoretical_price": 100.0,
                        "actual_price": 100.0,
                        "slippage": 0.0,
                        "slippage_bps": 0.0,
                        "filled_qty": 1.0,
                        "commission": 0.01,
                        "signal_timestamp": "2026-01-01T10:00:00+00:00",
                        "signal_time": 1767261600.0,
                        "execution_timestamp": "2026-01-01T10:00:01+00:00",
                        "execution_time": 1767261601.0,
                        "broker_order_id": "order-1",
                        "signal_metadata": {},
                    }
                ],
            },
            {
                "account_id": "test-account",
                "deployment_ids": ["dep-1"],
                "trades": [
                    {
                        "signal_id": "sig-1",
                        "execution_id": "exe-2",
                        "deployment_id": "dep-1",
                        "account_id": "test-account",
                        "symbol": "AAPL",
                        "action": "buy",
                        "theoretical_price": 100.0,
                        "actual_price": 100.2,
                        "slippage": 0.2,
                        "slippage_bps": 20.0,
                        "filled_qty": 1.0,
                        "commission": 0.01,
                        "signal_timestamp": "2026-01-01T10:00:00+00:00",
                        "signal_time": 1767261600.0,
                        "execution_timestamp": "2026-01-01T10:00:02+00:00",
                        "execution_time": 1767261602.0,
                        "broker_order_id": "order-2",
                        "signal_metadata": {},
                    }
                ],
            },
        ]
    )
    latest_payload = {
        "account_id": "test-account",
        "deployment_ids": ["dep-1"],
        "trades": [],
    }

    async def _next_payload(account_id: str) -> dict[str, object]:
        nonlocal latest_payload
        assert account_id == "test-account"
        try:
            latest_payload = next(snapshots)
        except StopIteration:
            pass
        return latest_payload

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _next_payload)
    monkeypatch.setattr(viewer.routers.ws, "_LIVE_WS_EXECUTIONS_POLL_SECONDS", 0.05)
    monkeypatch.setattr(viewer.routers.ws, "_LIVE_WS_HEARTBEAT_SECONDS", 5.0)

    client = TestClient(viewer_main_module.app)
    with client.websocket_connect("/ws/live/test-account/executions") as websocket:
        first = websocket.receive_json()
        second = websocket.receive_json()

    assert first["type"] == "snapshot"
    assert first["topic"] == "live.executions.test-account"
    assert first["data"]["trades"][0]["execution_id"] == "exe-1"

    assert second["type"] == "update"
    assert second["topic"] == "live.executions.test-account"
    assert second["data"]["trades"][0]["execution_id"] == "exe-2"


def test_live_accounts_websocket_ping_pong(monkeypatch):
    import viewer.main as viewer_main_module

    monkeypatch.setattr(
        viewer.routers.ws,
        "_live_accounts_stream_payload",
        lambda: {
            "accounts": [
                {
                    "id": "acc-1",
                    "broker": "alpaca",
                    "name": "Primary",
                    "balance": 10_000.0,
                    "equity": 10_000.0,
                    "is_demo": True,
                }
            ]
        },
    )
    monkeypatch.setattr(viewer.routers.ws, "_LIVE_WS_ACCOUNTS_POLL_SECONDS", 5.0)
    monkeypatch.setattr(viewer.routers.ws, "_LIVE_WS_HEARTBEAT_SECONDS", 10.0)

    client = TestClient(viewer_main_module.app)
    with client.websocket_connect("/ws/live/accounts") as websocket:
        snapshot = websocket.receive_json()
        assert snapshot["type"] == "snapshot"
        websocket.send_text('{"type":"ping"}')
        pong = websocket.receive_json()

    assert pong["type"] == "pong"
    assert pong["topic"] == "live.accounts"


# ─── A read must not disarm an account ─────────────────────────────────────────
#
# GET /api/live/accounts persists what discovery learned. It used to derive
# `is_demo` with `bool(item.get("is_demo", False))`, so a discovery response
# that simply did not mention the flag overwrote a broker-verified True with
# False while leaving `demo_verified_at` fresh. The account was then unfixably
# non-demo: no adapter is ever built for it, so its open positions were never
# flattened and no later read could put the flag back.


def _call_get_live_accounts(monkeypatch, discovered: list[dict]) -> list[dict]:
    import asyncio


    monkeypatch.setattr(
        viewer.http_helpers, "_cached_live_accounts_payload", lambda *a, **k: discovered
    )
    return asyncio.run(viewer.routers.live.get_live_accounts())


def test_get_live_accounts_still_creates_unknown_accounts(isolated_db, monkeypatch) -> None:
    """The control for the other direction: new accounts still get a row.

    Persistence exists so an account seen in discovery can be picked as a
    deployment target, and the guarded re-point only accepts a stored account.
    """
    _database = isolated_db[0]

    _call_get_live_accounts(
        monkeypatch,
        [{"id": "acc-new", "broker": "alpaca", "name": "new", "is_demo": True}],
    )

    with _db_core.get_session() as session:
        row = session.get(LiveAccountModel, "acc-new")
        assert row is not None
        assert row.broker == "alpaca"
        assert row.name == "new"


def test_discovery_does_not_erase_a_stored_identity(isolated_db, monkeypatch) -> None:
    """A read must not forget the broker identity it cannot re-derive.

    Discovery reports what the broker answered. An account whose ``broker_login``
    or ``ctid`` is missing from that answer was not observed *this time* - writing
    ``None`` over the stored value would unarm a deployment that is still trading,
    and no later read could put the identity back.
    """
    _database = isolated_db[0]
    ensure_live_account(
        "acc-keep",
        "ctrader",
        name="keep",
        ctid="ctid-keep",
        broker_login="login-keep",
        is_demo=True,
    )

    _call_get_live_accounts(
        monkeypatch,
        [{"id": "acc-keep", "broker": "ctrader", "name": "renamed"}],
    )

    with _db_core.get_session() as session:
        row = session.get(LiveAccountModel, "acc-keep")
        assert row.name == "renamed", "the observed field should still be updated"
        assert row.ctid == "ctid-keep"
        assert row.broker_login == "login-keep"
        assert row.is_demo is True


def test_a_failed_persist_does_not_fail_the_read(isolated_db, monkeypatch) -> None:
    """The read already succeeded; a write failure must not turn it into a 500.

    Persisting is a side effect of discovery, not its purpose. Losing it costs the
    account a deployment-target row until the next call, which is strictly better
    than an accounts page that cannot load because a write failed.
    """

    def _explode(_accounts) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(viewer.routers.live, "upsert_live_accounts", _explode)

    payload = _call_get_live_accounts(
        monkeypatch,
        [{"id": "acc-1", "broker": "alpaca", "name": "One", "is_demo": True}],
    )

    assert [item["id"] for item in payload] == ["acc-1"]


def test_discovered_payload_without_is_demo_reports_it_as_unasserted(
    isolated_db, monkeypatch
) -> None:
    """Discovery that does not report the flag must not invent a False.

    The payload says "the source did not assert this", so a client can tell a
    broker's "not a demo" apart from "nobody asked". Coercing the missing field
    to False would report a demotion that never happened.
    """

    unasserted_source = [{"id": "acc-1", "broker": "ctrader", "name": "One"}]
    monkeypatch.setattr(
        viewer.http_helpers, "_run_coroutine_sync", lambda _coro: list(unasserted_source)
    )

    payload = viewer.http_helpers._discover_live_accounts_payload()

    assert payload[0]["is_demo"] is False
    assert payload[0]["is_demo_asserted"] is False


def test_arming_an_internal_source_deployment_is_refused_by_the_api(
    viewer_client, monkeypatch, isolated_db_sandbox
):
    """End-to-end, through the real endpoint.

    An internal deployment the daemon would never trade (here: no
    ``settings.internal_runner_enabled`` opt-in) is refused with the internal
    strategy runner's own reason, audited like every other refused live
    control, and without a pointless broker round-trip.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-int", "ctrader", is_demo=True)

    import viewer.main as viewer_main_module

    broker_calls: list[str] = []

    async def _must_not_reverify(account_id: str) -> bool:
        broker_calls.append(account_id)
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _must_not_reverify
    )

    import uuid as _uuid

    deployment_id = str(_uuid.uuid4())
    created = database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(deployment_id),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-int",
            symbols=["EURUSD"],
            timeframe="M15",
            status="PAUSED",
            signal_source_type="internal",
        )
    )
    assert created.status == "PAUSED"

    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{deployment_id}/status",
        # Confirmed, so the 409 below is the internal-source refusal and not the
        # confirmation precondition.
        json={
            "status": "ACTIVE",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "internal_runner_enabled" in detail
    # The broker was never contacted: the refusal is not a broker problem.
    assert broker_calls == []
    # And the row is untouched.
    assert database_module.get_live_deployment(deployment_id).status == "PAUSED"

    # The refusal is on the audit record, so "who tried to arm this" is
    # answerable after the fact.
    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == deployment_id and not entry.get("succeeded")
    ]
    assert entries, "the refused arming must be audited"
    assert "internal" in (entries[0].get("detail") or {}).get("reason", "")


def test_a_submission_claim_expires_while_the_first_submit_is_still_running(
    isolated_db_sandbox,
    monkeypatch,
):
    """A 30s TTL is shorter than a slow broker submit, and expiry deletes the row.

    `claim_live_deployment_submission` deletes claims whose `expires_at` has
    passed before checking for a conflict, so a second dispatcher gets a clean
    claim while the first is still inside its submission. The `finally` that
    releases the claim does not help, because the two orders are placed before
    either returns.

    Nothing enforces the relationship in the other direction: the claimed region
    in `daemon.py` spans three or four sequential broker round trips, so it is
    not bounded by anything but luck. This is not a claim that the current TTL is
    too short - it may be right for a market order - it is a pin on the shape, so
    that shortening the TTL or adding a reaper grace period cannot quietly turn
    into a double-order.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-ttl", "ctrader", is_demo=True)
    # The claim reads the live deployment row, so it must exist and be ACTIVE.
    # A nonexistent id would be refused for an unrelated reason and the test
    # would pass for the wrong one.
    import uuid as _uuid

    deployment_id = str(_uuid.uuid4())
    created = database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(deployment_id),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-ttl",
            symbols=["EURUSD"],
            timeframe="M15",
            status="ACTIVE",
        )
    )
    assert created.status == "ACTIVE", (
        f"precondition failed: the claim is refused unless the deployment is "
        f"ACTIVE, and this one is {created.status}"
    )

    # The TTL is set by the *first* claim. A later caller's ttl_seconds only sizes
    # the lease it would take, so it cannot shorten the wait - which is why the
    # first claim here uses a short TTL and the second a long one. A fake clock
    # moves the lease past its TTL without a real sleep.
    now = [_db_core._utcnow_naive()]
    import live_runner.deployments_store as _deployments_store

    monkeypatch.setattr(_deployments_store, "_utcnow_naive", lambda: now[0])
    first = database_module.claim_live_deployment_submission(
        deployment_id, "token-first", ttl_seconds=0.3
    )
    assert first is True, "the first claim should succeed"

    # Still inside the TTL: a second dispatcher must be refused.
    assert (
        database_module.claim_live_deployment_submission(
            deployment_id, "token-second", ttl_seconds=30.0
        )
        is False
    ), "a live claim was not honoured, so the atomicity guarantee is already gone"

    # Past the TTL the row is deleted, so the second claim succeeds. That is what
    # makes the TTL load-bearing: whatever it is set to is the real upper bound on
    # a submission, and nothing else in the code enforces one.
    now[0] += timedelta(seconds=0.31)
    assert database_module.claim_live_deployment_submission(
        deployment_id, "token-second", ttl_seconds=30.0
    ) is True, (
        "an expired claim is not reclaimable, so a dispatcher that died "
        "mid-submission would block the deployment forever"
    )


def test_a_paused_service_cannot_be_moved_by_the_process(isolated_db_sandbox):
    """PAUSED is a floor, enforced where no caller can bypass it.

    There were six unguarded `update_service_status` call sites in the daemon and
    one guarded copy in the signal source. A rule enforced by eight call sites is
    not a rule: it had been applied to one of them, and the rest kept the hole.

    The failure was invisible. A FAILED write landed on a PAUSED row, and
    `_recover_failed_services` then reads FAILED rather than PAUSED and resets the
    service to RUNNING on the next daemon start - so the process undid a decision
    the operator had just made, silently, across a restart.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    service = database_module.create_service(
        database_module.Service(
            name="TEST_BOT",
            type=database_module.ServiceType.DISCORD_BOT,
            status=database_module.ServiceStatus.RUNNING,
            config={},
        )
    )

    paused = database_module.update_service_status(
        str(service.id), database_module.ServiceStatus.PAUSED
    )
    assert paused.status == database_module.ServiceStatus.PAUSED

    # Nothing the process observes afterwards may move it off PAUSED.
    for status in (
        database_module.ServiceStatus.RUNNING,
        database_module.ServiceStatus.FAILED,
        database_module.ServiceStatus.STOPPED,
    ):
        after = database_module.update_service_status(str(service.id), status)
        assert after.status == database_module.ServiceStatus.PAUSED, (
            f"the process moved a PAUSED service to {status}; an operator pause "
            "must survive anything the process observes"
        )

    # And the recovery path must therefore never pick it up.
    assert not any(
        item.id == service.id
        for item in database_module.list_services(
            service_type=database_module.ServiceType.DISCORD_BOT
        )
        if item.status == database_module.ServiceStatus.FAILED
    ), "a PAUSED service became FAILED, so startup recovery would resurrect it"


def test_the_api_is_the_one_caller_allowed_to_clear_a_pause(isolated_db_sandbox):
    """`respect_operator_intent=False` exists so a person can clear their pause.

    Without it the guard would be unfalsifiable in the other direction: an
    operator could never resume a service they had paused. The endpoint opts out
    explicitly, so the exemption is visible at the call site rather than implied.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    service = database_module.create_service(
        database_module.Service(
            name="TEST_BOT",
            type=database_module.ServiceType.DISCORD_BOT,
            status=database_module.ServiceStatus.RUNNING,
            config={},
        )
    )
    database_module.update_service_status(
        str(service.id), database_module.ServiceStatus.PAUSED
    )

    resumed = database_module.update_service_status(
        str(service.id),
        database_module.ServiceStatus.RUNNING,
        respect_operator_intent=False,
    )

    assert resumed.status == database_module.ServiceStatus.RUNNING, (
        "an operator cannot resume a service they paused, so the guard is a "
        "trap rather than a safety"
    )


def test_every_stockkit_route_call_site_resolves_configured_accounts():
    """Four call sites, one rule, and the arguments were not shared.

    `a182e50` moved expected-account resolution out of a hardcoded table into
    configuration and wired it into three of four callers. The viewer API - the
    path an operator walks to create a Discord deployment - kept resolving
    `STOCKKIT_ACCOUNT_ROUTES`, the table the same commit describes as matching
    none of the configured paper accounts. A correctly routed deployment was
    refused, and the refusal named a broker account the deployment was not on.

    Asserted by inspecting the source rather than by driving the endpoint: the
    defect is an *argument* that one call site omitted, and an HTTP-level test
    has to satisfy every other precondition of that endpoint before it reaches
    the line in question. That is the "unreachable code" trap again, one level up
    from the fixtures - the assertion has to be about the thing that is wrong.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        if {"tests", ".venv", "node_modules"} & set(path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "validate_stockkit_deployment_route" not in text:
            continue
        tree = ast.parse(text)
        # Skip the *definition*, not the file.
        #
        # The previous guard did `if "def validate_stockkit_deployment_route" in
        # text: continue`, which exempts every line of stockkit_routing.py - the
        # module that defines it. That is the natural home for a shared helper, and
        # the one file whose authors would not think of it as containing a "call
        # site", so a call added there would be skipped in silence. A whole-file
        # exemption standing in for a node filter is the same structural mistake as a
        # substring search standing in for a loop check.
        definitions = {
            id(node)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "validate_stockkit_deployment_route"
        }
        skipped: set[int] = set()
        for node in ast.walk(tree):
            if id(node) in definitions:
                skipped.update(id(n) for n in ast.walk(node))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or id(node) in skipped:
                continue
            # Match a qualified call as well as a bare one.
            #
            # `getattr(func, "id", "")` only matches a bare Name, so
            # `stockkit_routing.validate_stockkit_deployment_route(...)` - which is
            # how the definition's own module would call it - parsed as an
            # ast.Attribute and was skipped entirely. Verified against a real parse.
            callee = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if callee != "validate_stockkit_deployment_route":
                continue
            names = {kw.arg for kw in node.keywords}
            if "accounts_env_values" not in names:
                offenders.append(
                    f"{path.relative_to(root)}:{node.lineno} "
                    "(validated routing without the configured accounts)"
                )

    assert not offenders, (
        "call sites that resolve the stale static account table instead of the "
        "configured one:\n  " + "\n  ".join(offenders)
    )


def test_a_confirmation_naming_a_different_deployment_is_refused(
    isolated_db_sandbox,
):
    """The echo check stops an operator confirming the wrong row.

    Every existing test passes the *correct* deployment id, so the mismatch branch
    was never reached - confirmed by mutation: replacing the echoed value with the
    requested one left all 8 confirmation tests green. The guard exists so that
    arming or stopping a deployment cannot be aimed at the wrong one by a stale
    tab, a mis-read id, or a UI that dropped the field.

    The refusal is a 409, is audited like every other refused live control, and
    leaves the row untouched.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-echo", "alpaca", is_demo=True)

    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    ids = []
    for _ in range(2):
        did = str(_uuid.uuid4())
        database_module.create_live_deployment(
            database_module.LiveDeploymentConfig(
                id=_uuid.UUID(did),
                strategy_name="trend_following/trend_following.py",
                account_id="acc-echo",
                symbols=["EURUSD"],
                timeframe="M15",
                status="PAUSED",
                signal_source_type="internal",
            )
        )
        ids.append(did)

    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{ids[0]}/status",
        json={
            "status": "ACTIVE",
            # Names the OTHER deployment: exactly the stale-tab mistake.
            "confirmation": {"confirmed_deployment_id": ids[1]},
        },
    )

    assert response.status_code == 409, (
        "a confirmation naming a different deployment was accepted, so an "
        "operator can arm the wrong row from a stale tab"
    )
    detail = response.json()["detail"]
    assert "does not match" in detail or "different deployment" in detail
    assert database_module.get_live_deployment(ids[0]).status == "PAUSED", (
        "the deployment was armed despite a mismatched confirmation"
    )


def test_an_absent_confirmation_is_refused(isolated_db_sandbox):
    """Omitting the field entirely must not arm anything.

    A missing `confirmed_deployment_id` stringifies to "", which is not the
    deployment id, so the same branch refuses it. Worth pinning because "" is the
    value that makes an `if not confirmed` shortcut look reasonable, and that
    shortcut would be a different behaviour from this one.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-noecho", "alpaca", is_demo=True)

    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    did = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(did),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-noecho",
            symbols=["EURUSD"],
            timeframe="M15",
            status="PAUSED",
            signal_source_type="internal",
        )
    )

    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{did}/status",
        json={"status": "ACTIVE", "confirmation": {}},
    )

    # An empty object fails the schema (`confirmed_deployment_id` is required),
    # so FastAPI rejects it with 422 before the guard ever runs. It must NOT be
    # 428: 428 is reserved for a confirmation that is absent altogether, and the
    # two codes have to stay distinguishable for a scripted caller.
    assert response.status_code in (409, 422), (
        f"a missing confirmation was accepted (status {response.status_code})"
    )
    assert response.status_code != 428, (
        "an empty confirmation object is a malformed payload (422) or a "
        "mismatched confirmation (409), not an absent confirmation (428)"
    )
    assert database_module.get_live_deployment(did).status == "PAUSED"


def test_an_omitted_confirmation_reports_428_precondition_required(
    isolated_db_sandbox,
):
    """The *documented* contract for "you did not confirm this" is 428.

    ``_require_live_control_confirmation`` distinguishes two refusals on purpose:
    a confirmation that is *absent* is a deliberate step the caller skipped and
    is reported as 428 Precondition Required, while a confirmation that names the
    *wrong* deployment is a contradictory request and is reported as 409. That
    split is the whole point of the docstring on the guard - a script can tell
    "you did not confirm this" apart from "your payload was malformed".

    It was untested until mutation testing caught it: the sibling test above sent
    ``confirmation: {}`` and accepted ``(409, 422)``, so changing this branch's
    428 to 409 (or 422) left every test green. The two branches must stay
    distinguishable, so pin 428 exactly and send no ``confirmation`` key at all
    - that is the only input that reaches the ``is None`` path.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-none", "alpaca", is_demo=True)

    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    did = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(did),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-none",
            symbols=["EURUSD"],
            timeframe="M15",
            status="PAUSED",
            signal_source_type="internal",
        )
    )

    client = TestClient(viewer_main_module.app)
    # No "confirmation" key at all: the field is Optional and defaults to None,
    # which is exactly the branch that raises 428.
    response = client.put(
        f"/api/live/deployments/{did}/status",
        json={"status": "ACTIVE"},
    )

    assert response.status_code == 428, (
        "an omitted confirmation must be reported as 428 Precondition Required "
        "so a caller can tell 'you did not confirm this' apart from 'your "
        f"payload was malformed' (got {response.status_code})"
    )
    detail = response.json()["detail"]
    assert "must be confirmed" in detail, detail
    assert did in detail, "the refusal must name the deployment to confirm"
    assert database_module.get_live_deployment(did).status == "PAUSED", (
        "the deployment was armed by a request that never confirmed it"
    )

    # A skipped confirmation is a live-control attempt like any other and must
    # land on the audit trail: this is how "something tried to arm this" is
    # answerable after the fact.
    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did and not entry.get("succeeded")
    ]
    assert entries, "the refusal must be audited"
    assert entries[0]["action"] == "deployment.status"
    assert entries[0]["detail"].get("reason") == "no confirmation supplied"


def test_a_refused_repoint_is_audited(isolated_db_sandbox):
    """A re-point that was refused is a live control that did not happen.

    It changes which broker account real orders reach, so an attempt to move a
    deployment has to be answerable after the fact even when it was refused. The
    endpoint used to raise the 400 straight out of the DB guard, leaving the only
    trace in the caller's own logs.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-src", "alpaca", is_demo=True)

    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    did = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(did),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-src",
            symbols=["EURUSD"],
            timeframe="M15",
            status="PAUSED",
            signal_source_type="internal",
        )
    )

    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{did}/account",
        json={
            "account_id": "acc-does-not-exist",
            "confirmation": {"confirmed_deployment_id": did},
        },
    )

    assert response.status_code == 400, response.text

    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did and not entry.get("succeeded")
    ]
    assert entries, "the refused re-point must be audited"
    assert entries[0]["action"] == "deployment.account"
    assert "unknown account" in entries[0]["detail"].get("reason", "")


def test_a_failed_service_records_that_it_was_actually_tried(isolated_db_sandbox):
    """`last_activity` only advances on success, so it cannot answer this.

    Found by restarting the daemon rather than reasoning about it: all three
    Discord bots were re-discovered, restarted and re-authenticated, and
    `last_activity` did not move by a second while `updated_at` did. A service
    failing for days therefore shows the last time it *worked*, and reads as "the
    process is not trying" when it is.

    Two questions, two columns: `last_activity` is when this last worked,
    `last_attempt_at` is when anyone last tried.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    service = database_module.create_service(
        database_module.Service(
            name="TEST_BOT",
            type=database_module.ServiceType.DISCORD_BOT,
            status=database_module.ServiceStatus.RUNNING,
            config={},
        )
    )
    assert service.last_attempt_at is None

    database_module.update_service_status(
        str(service.id), database_module.ServiceStatus.FAILED
    )
    after = database_module.get_service(str(service.id))

    assert after.status == database_module.ServiceStatus.FAILED
    assert after.last_attempt_at is not None, (
        "a failed attempt left no record that it was tried, so the service is "
        "indistinguishable from one nobody is attempting"
    )
    # And last_activity is deliberately untouched: it means "last success".
    assert after.last_activity is None


def test_a_legacy_services_table_gains_the_column(isolated_db_sandbox):
    """The migration has to reach an existing install, not just a fresh schema.

    Every operator running this has a database created before the column existed,
    and a model field with no ALTER leaves the column absent in production while
    the tests - which build from the model - all pass.
    """
    import sqlite3 as _sqlite3
    from pathlib import Path

    _database_module, engine, _data_dir = isolated_db_sandbox
    db_path = Path(str(engine.url).replace("sqlite:///", ""))

    # Rebuild `services` in the pre-column shape, then re-run the migration.
    with _sqlite3.connect(str(db_path)) as con:
        cols = {r[1] for r in con.execute("PRAGMA table_info('services')")}
        assert "last_attempt_at" in cols, "precondition: the fresh schema has it"
        con.execute("ALTER TABLE services RENAME TO services_new")
        con.execute(
            "CREATE TABLE services (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
            " status TEXT, config TEXT, last_activity DATETIME,"
            " created_at DATETIME, updated_at DATETIME)"
        )
        con.execute("DROP TABLE services_new")

    _db_core._migrate_schema()

    with _sqlite3.connect(str(db_path)) as con:
        cols = {r[1] for r in con.execute("PRAGMA table_info('services')")}
    assert "last_attempt_at" in cols, (
        "the migration did not add the column to a legacy services table, so it "
        "would be missing in every existing install"
    )


def test_the_migrations_apply_to_a_population_shaped_like_production(isolated_db_sandbox):
    """A fresh schema proves nothing. Production is a populated, pre-column table.

    Both columns this branch adds were only ever exercised against a database
    built from the current model, which is the shape a *new* install has. Every
    operator running this has a populated table without them, and the failure that
    matters is silent: the column is missing, reads return `None`, and the
    enforcement ledger is empty on every restart - the defect the column was added
    to fix, reappearing.

    So this rebuilds both tables in their pre-column shape with rows in them, and
    asserts the migration brings them up and the rows survive.
    """
    import sqlite3 as _sqlite3
    from pathlib import Path

    database_module, engine, _data_dir = isolated_db_sandbox
    db_path = Path(str(engine.url).replace("sqlite:///", ""))

    database_module.ensure_live_account("acc-mig", "alpaca", is_demo=True)
    import uuid as _uuid

    did = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(did),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-mig",
            symbols=["EURUSD"],
            timeframe="M15",
            status="STOPPED",
        )
    )

    # The pre-column shape is derived from the models minus the columns this
    # branch adds, rather than hand-written. The hand-written version used
    # `symbols_json`, `symbol_filter_json` and `signal_config_json`, and the
    # production table has `symbols`, `symbol_filter` and `signal_config` - so
    # the fixture described a schema that has never existed, while claiming to
    # be production-shaped. Deriving it keeps the fixture honest and keeps it
    # correct when the next column is added.
    from sqlmodel import SQLModel

    added_by_this_branch = {"last_attempt_at", "stopped_enforced_at"}

    with _sqlite3.connect(str(db_path)) as con:
        for table in ("services", "live_deployments"):
            declared = [
                c.name
                for c in SQLModel.metadata.tables[table].columns
                if c.name not in added_by_this_branch
            ]
            present = [r[1] for r in con.execute(f"PRAGMA table_info('{table}')")]
            keep = [c for c in declared if c in present]
            assert keep, f"{table} fixture would have no columns to carry over"
            con.execute(f"ALTER TABLE {table} RENAME TO {table}_pre_column")
            cols = ", ".join(
                f"{c} TEXT PRIMARY KEY" if c == "id" else f"{c} TEXT" for c in declared
            )
            con.execute(f"CREATE TABLE {table} ({cols})")
            # Copy the rows across. The previous version dropped the populated
            # table and started empty, so the rows it claimed to protect were
            # gone before the migration ran and nothing could have detected it.
            con.execute(
                f"INSERT INTO {table} ({', '.join(keep)}) "
                f"SELECT {', '.join(keep)} FROM {table}_pre_column"
            )
            con.execute(f"DROP TABLE {table}_pre_column")

    _db_core._migrate_schema()

    with _sqlite3.connect(str(db_path)) as con:
        svc = {r[1] for r in con.execute("PRAGMA table_info('services')")}
        dep = {r[1] for r in con.execute("PRAGMA table_info('live_deployments')")}
    assert "last_attempt_at" in svc, (
        "services.last_attempt_at missing after migration: a failed attempt would "
        "again leave no trace that anything tried"
    )
    assert "stopped_enforced_at" in dep, (
        "live_deployments.stopped_enforced_at missing after migration: the "
        "enforcement ledger would be empty on every restart"
    )

    # And the general form of the same check, so this test does not become a
    # monument to the two columns someone remembered. Asserting a hand-listed
    # pair certifies the schema only as far as the list goes: add a third column,
    # forget its migration, and this test still passes while production reads
    # None from it - the exact silent failure it exists to prevent.
    with _sqlite3.connect(str(db_path)) as con:
        absent: dict[str, list[str]] = {}
        for table in SQLModel.metadata.sorted_tables:
            actual = {r[1] for r in con.execute(f"PRAGMA table_info('{table.name}')")}
            if not actual:
                absent[table.name] = sorted(c.name for c in table.columns)
                continue
            for col in table.columns:
                if col.name not in actual:
                    absent.setdefault(table.name, []).append(col.name)
    assert not absent, (
        "declared columns absent from the migrated schema, so their migration "
        f"is missing or incomplete: {absent}"
    )

    # The half the docstring promised and never checked: a migration that
    # rebuilds a table must not take the operator's rows with it. These rows
    # carry the PAUSED/STOPPED state that stops a deployment trading, so losing
    # them is not a cosmetic failure - it is the migration silently re-arming
    # something the operator deliberately turned off.
    with _sqlite3.connect(str(db_path)) as con:
        survived = con.execute(
            "SELECT id, status FROM live_deployments WHERE id = ?", (did,)
        ).fetchone()
        total = con.execute("SELECT count(*) FROM live_deployments").fetchone()[0]
    assert survived is not None, (
        "the deployment row did not survive the migration; a migration that "
        "rebuilds a table and drops its rows would silently re-arm whatever "
        "the operator had PAUSED"
    )
    assert survived[1] == "STOPPED", (
        f"the row survived but its status changed to {survived[1]!r}; the "
        "operator's stop state must not be rewritten by a migration"
    )
    assert total == 1, f"expected exactly the one seeded deployment, found {total}"


def test_a_refused_status_change_is_still_recorded_as_an_attempt(isolated_db_sandbox):
    """Refusing to un-pause is an attempt, and the attempt has to survive.

    `last_attempt_at` was added to answer "when did anything last try to change
    this service?", which is how an operator discovers something repeatedly
    fighting a pause they set. But the refusal path returned from inside
    `get_session` without committing, so the pending write was rolled back: the
    column was empty for exactly the attempts worth noticing, while the returned
    object still carried the timestamp - so a caller serialising the return value
    would report a time that is not in the database.

    Asserted against a re-read from the database, not against the return value.
    The return value passing is what let this look correct in the first place.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    service = database_module.create_service(
        database_module.Service(
            name="TEST_BOT",
            type=database_module.ServiceType.DISCORD_BOT,
            status=database_module.ServiceStatus.RUNNING,
            config={},
        )
    )
    database_module.update_service_status(
        str(service.id), database_module.ServiceStatus.PAUSED
    )

    def _persisted_attempt() -> object:
        # A second, independent session, because the one under test still holds
        # the write in its own open transaction - a read there sees the
        # uncommitted row and cannot see this bug at all.
        with _db_core.get_session() as verify:
            return verify.execute(
                database_module.text(
                    "SELECT last_attempt_at FROM services WHERE id = :sid"
                ),
                {"sid": str(service.id)},
            ).scalar_one_or_none()

    after_pause = _persisted_attempt()
    assert after_pause is not None

    refused = database_module.update_service_status(
        str(service.id), database_module.ServiceStatus.RUNNING
    )

    assert refused.status == database_module.ServiceStatus.PAUSED, (
        "the pause was cleared; the guard is the safety and must not weaken"
    )

    # The value must ADVANCE, not merely exist. Asserting "is not None" passed
    # with the fix reverted, because the earlier pause had already set the
    # column - the test was satisfied by the wrong write. Verified by mutation.
    after_refusal = _persisted_attempt()
    assert after_refusal is not None and after_refusal > after_pause, (
        f"the refused attempt was rolled back: last_attempt_at stayed at "
        f"{after_pause} instead of advancing, so the column is empty for exactly "
        f"the attempts an operator needs to see"
    )


def test_a_live_control_audit_row_records_who_asked(monkeypatch, isolated_db):
    # Isolated: without a database fixture this reached the configured database.
    """`X-Operator` has to reach the audit row, not just the helper.

    `_live_control_actor` reads the header and has always been tested - with a
    fake request object, directly. But all three live-control endpoints passed
    `request=None` and none of them declared a `Request` parameter, so the header
    could never arrive: every row in `live_control_audit` said
    `actor = "local-operator"`, including the refused attempts, which are the
    more interesting half. The audit trail was an action log with no attribution,
    which is the one thing it exists to provide.

    Driven through the real HTTP route, because the gap was in the wiring between
    the endpoint and the helper, and a helper-only test cannot see wiring.
    """
    import viewer.live_control as live_control_module
    import viewer.main as viewer_main_module

    recorded: list[dict] = []

    async def _capture_audit(
        *,
        action: str,
        target_type: str,
        target_id: str,
        request=None,
        succeeded: bool = True,
        detail: dict | None = None,
    ) -> None:
        # Mirrors the real signature exactly. A first attempt guessed
        # `deployment_id` positionally and missed `target_type`/`target_id`, so
        # the stub raised TypeError instead of recording anything - a test that
        # fails on its own harness, not on the wiring it exists to check.
        recorded.append(
            {
                "action": action,
                "target_id": target_id,
                "succeeded": succeeded,
                "actor": live_control_module.live_control_actor(request),
            }
        )

    monkeypatch.setattr(viewer.routers.live, "_audit_live_control", _capture_audit)
    monkeypatch.setattr(
        viewer.routers.live,
        "_ensure_live_account_for_deployment",
        lambda _account_id: {
            "id": _account_id,
            "broker": "alpaca",
            "name": "Alpaca Paper",
            "broker_login": "PAPER",
        },
    )
    # A real UUID: LiveDeploymentConfig validates the id, and a non-UUID 400s
    # before the audit path is reached, which is a confusing way to fail a test
    # about attribution.
    deployment_id = "77777777-7777-7777-7777-777777777777"
    monkeypatch.setattr(
        viewer.routers.live,
        "update_live_deployment_status",
        lambda _deployment_id, _status, *, expected=None: _deployment_config(_deployment_id, "PAUSED"),
    )

    client = TestClient(viewer_main_module.app)
    resp = client.put(
        f"/api/live/deployments/{deployment_id}/status",
        headers={"X-Operator": "fred-from-the-console"},
        json={
            "status": "PAUSED",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )
    assert resp.status_code == 200, resp.text

    assert recorded, "the audit helper was never called, so this proves nothing"
    assert recorded[0]["actor"] == "fred-from-the-console", (
        f"the declared operator was dropped: {recorded[0]['actor']!r}. The header "
        "never reached the helper, so every audit row claimed 'local-operator'."
    )

    # And the default still holds when nobody declares themselves.
    recorded.clear()
    client.put(
        f"/api/live/deployments/{deployment_id}/status",
        json={
            "status": "PAUSED",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )
    assert recorded[0]["actor"] == "local-operator", (
        "an undeclared operator must stay 'local-operator', not become empty"
    )


def _deployment_config(deployment_id: str, status: str):
    return LiveDeploymentConfig(
        id=deployment_id,
        strategy_name="s",
        account_id="acc",
        symbols=["AAPL"],
        timeframe="1h",
        status=status,
        signal_source_id="RAMJET",
    )




def test_deleting_a_deployment_with_history_is_a_conflict_and_restores_the_status(
    viewer_client, isolated_db_sandbox
):
    """Blocker 5: a refused delete is a 409 with counts, and changes nothing.

    The delete gates the deployment to PAUSED before it drains, and the delete
    itself is refused while signals reference the row. Without a handler the
    typed refusal escaped as a 500 *after* the PAUSED write, so the operator got
    an error and a deployment silently disarmed - which is the one outcome worse
    than either alone.
    """
    import uuid as _uuid

    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-del", "alpaca")
    deployment_id = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(deployment_id),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-del",
            symbols=["EURUSD"],
            timeframe="1h",
            status="ACTIVE",
        )
    )
    with _db_core.get_session() as session:
        session.add(
            database_module.LiveSignalModel(
                id=str(_uuid.uuid4()),
                deployment_id=deployment_id,
                symbol="EURUSD",
                action="buy",
                theoretical_price=1.1,
                timestamp=datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc),
                source="internal",
                broker_order_id="",
            )
        )
        session.commit()

    response = viewer_client.delete(
        f"/api/live/deployments/{deployment_id}"
        f"?confirm_deployment_id={deployment_id}"
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "deployment_in_use"
    assert detail["signal_count"] == 1
    assert detail["execution_count"] == 0
    assert detail["status_restored"] == "ACTIVE"

    row = database_module.get_live_deployment(deployment_id)
    assert row is not None, "the deployment was deleted despite having history"
    assert row.status == "ACTIVE", (
        "a refused delete left the deployment PAUSED, so the request had a side "
        "effect it did not report"
    )


def test_a_refused_delete_keeps_the_stop_enforcement_stamp(
    viewer_client, isolated_db_sandbox
):
    """Only an ACTIVE row needs the transient PAUSED gate, and the rest must not get it.

    The gate exists to close the submission claim window before the drain, and
    that window is only open for an ACTIVE row. Writing PAUSED to a STOPPED row
    is not a no-op: the status transition clears ``stopped_enforced_at`` in the
    same transaction (P3), so a delete that is then refused for having history
    would silently downgrade a stop whose cancel-and-flatten sweep had completed
    to one that never ran. The dashboard reads that stamp to decide whether
    exposure may still be open, so the visible result is a deployment that starts
    reporting open exposure again after a request that changed nothing.
    """
    import uuid as _uuid

    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-stop", "alpaca")
    deployment_id = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(deployment_id),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-stop",
            symbols=["EURUSD"],
            timeframe="1h",
            status="STOPPED",
        )
    )
    with _db_core.get_session() as session:
        session.add(
            database_module.LiveSignalModel(
                id=str(_uuid.uuid4()),
                deployment_id=deployment_id,
                symbol="EURUSD",
                action="buy",
                theoretical_price=1.1,
                timestamp=datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc),
                source="internal",
                broker_order_id="",
            )
        )
        session.commit()
    assert database_module.mark_live_deployment_stopped_enforced(deployment_id)

    response = viewer_client.delete(
        f"/api/live/deployments/{deployment_id}"
        f"?confirm_deployment_id={deployment_id}"
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "deployment_in_use"
    assert detail["signal_count"] == 1
    assert detail["status_restored"] is None, (
        "the refused delete claims to have restored a status, so it rewrote one"
    )

    row = database_module.get_live_deployment(deployment_id)
    assert row is not None
    assert row.status == "STOPPED"
    assert row.stopped_enforced_at is not None, (
        "a refused delete cleared the enforcement stamp, so a completed stop now "
        "reads as unenforced"
    )


def test_a_stopped_deployment_reports_open_exposure_until_enforcement_completes():
    """Blocker 4: STOPPED is a request until the daemon confirms a full sweep.

    `stopped_enforced_at` is written only when cancel *and* flatten both
    completed. A STOPPED row without it still has exposure at the broker, so the
    payload must say so instead of letting the dashboard render a stop that
    partially happened.
    """
    import viewer.live_control as live_control_module

    def _deployment(status: str, enforced_at: datetime | None):
        return LiveDeploymentConfig(
            id="55555555-5555-5555-5555-555555555555",
            strategy_name="live_strategy",
            account_id="acct-1",
            symbols=["AAPL"],
            timeframe="1h",
            status=status,
            stopped_enforced_at=enforced_at,
        )

    pending = live_control_module.serialize_live_deployment_payload(
        _deployment("STOPPED", None)
    )
    assert pending["status"] == "STOPPED"
    assert pending["stopped_enforced_at"] is None
    assert pending["exposure_may_be_open"] is True, (
        "a STOPPED deployment with no completed sweep was reported as stopped"
    )

    enforced = live_control_module.serialize_live_deployment_payload(
        _deployment("STOPPED", datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc))
    )
    assert enforced["exposure_may_be_open"] is False
    assert enforced["stopped_enforced_at"].startswith("2026-10-01T10:00")

    active = live_control_module.serialize_live_deployment_payload(
        _deployment("ACTIVE", None)
    )
    assert active["exposure_may_be_open"] is False


def _repoint_fixture(database_module, *, status: str = "PAUSED"):
    """A deployment on ``acc-old`` plus the viewer client, for re-point tests."""
    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    database_module.ensure_live_account("acc-old", "ctrader", is_demo=True)
    database_module.ensure_live_account("acc-new", "ctrader", is_demo=True)
    deployment_id = str(_uuid.uuid4())
    database_module.create_live_deployment(
        database_module.LiveDeploymentConfig(
            id=_uuid.UUID(deployment_id),
            strategy_name="trend_following/trend_following.py",
            account_id="acc-old",
            symbols=["EURUSD"],
            timeframe="M15",
            status=status,
        )
    )
    return deployment_id, TestClient(viewer_main_module.app), viewer_main_module


def test_a_repoint_of_an_active_deployment_is_refused(isolated_db_sandbox, monkeypatch):
    """The running listener still holds the old account until the next sync.

    Re-pointing underneath it would report the new account while real orders
    keep reaching the previous one, so pausing is a precondition - not an
    opt-in escape hatch.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    did, client, _viewer_main_module = _repoint_fixture(database_module, status="ACTIVE")

    broker_calls: list[str] = []

    async def _verified(account_id: str) -> bool:
        broker_calls.append(account_id)
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )

    response = client.put(
        f"/api/live/deployments/{did}/account",
        json={
            "account_id": "acc-new",
            "confirmation": {"confirmed_deployment_id": did},
        },
    )

    assert response.status_code == 409, response.text
    assert database_module.get_live_deployment(did).account_id == "acc-old"
    assert broker_calls == [], (
        "an ACTIVE re-point must be refused before spending a broker round-trip"
    )

    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did and not entry.get("succeeded")
    ]
    assert entries, "the refusal must be audited"
    assert "ACTIVE" in entries[0]["detail"].get("reason", "")


def test_a_repoint_is_refused_when_the_broker_cannot_confirm_the_target(
    isolated_db_sandbox, monkeypatch
):
    """A stored row is not evidence that the broker still reports the account."""
    database_module, _engine, _data_dir = isolated_db_sandbox
    did, client, _viewer_main_module = _repoint_fixture(database_module)

    async def _refuse(_account_id: str) -> bool:
        return False

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _refuse
    )

    response = client.put(
        f"/api/live/deployments/{did}/account",
        json={
            "account_id": "acc-new",
            "confirmation": {"confirmed_deployment_id": did},
        },
    )

    assert response.status_code == 409, response.text
    assert "demo account" in response.json()["detail"]
    assert database_module.get_live_deployment(did).account_id == "acc-old"

    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did and not entry.get("succeeded")
    ]
    assert entries, "the refusal must be audited"
    assert entries[0]["detail"].get("reason") == "broker could not confirm a demo account"


def _expire_a_submission_lease(database_module, deployment_id: str) -> None:
    """Leave one lease behind whose TTL elapsed without a release."""
    assert database_module.claim_live_deployment_submission(
        deployment_id, "token-expired", ttl_seconds=0.01
    ), "precondition: the lease must be taken while the deployment is ACTIVE"
    with _db_core.get_session() as session:
        claim = session.get(database_module.LiveDeploymentSubmissionClaimModel, "token-expired")
        assert claim is not None, "precondition: the submission lease must exist"
        claim.expires_at = _db_core._utcnow_naive() - timedelta(seconds=1)
        session.add(claim)
        session.commit()
    database_module.update_live_deployment_status(deployment_id, "PAUSED")


def test_a_repoint_is_refused_while_an_expired_lease_leaves_the_outcome_unknown(
    isolated_db_sandbox, monkeypatch
):
    """An expired, unreleased lease means the broker outcome was never observed.

    That is not "nothing was in flight": the order may have reached the old
    account. The re-point must not silently drop that evidence.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    did, client, _viewer_main_module = _repoint_fixture(database_module, status="ACTIVE")
    _expire_a_submission_lease(database_module, did)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )

    response = client.put(
        f"/api/live/deployments/{did}/account",
        json={
            "account_id": "acc-new",
            "confirmation": {"confirmed_deployment_id": did},
        },
    )

    assert response.status_code == 400, response.text
    assert "expired" in response.json()["detail"]
    assert database_module.get_live_deployment(did).account_id == "acc-old"


def test_an_acknowledged_expired_lease_allows_the_repoint_and_is_audited(
    isolated_db_sandbox, monkeypatch
):
    """The operator can resolve the unknown outcome and then move the deployment.

    The acknowledgement is the audit record: without it the re-point would be a
    silent acceptance of an order whose fate was never observed.
    """
    database_module, _engine, _data_dir = isolated_db_sandbox
    did, client, _viewer_main_module = _repoint_fixture(database_module, status="ACTIVE")
    _expire_a_submission_lease(database_module, did)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )

    response = client.put(
        f"/api/live/deployments/{did}/account",
        json={
            "account_id": "acc-new",
            "acknowledge_unreconciled_submissions": True,
            "confirmation": {"confirmed_deployment_id": did},
        },
    )

    assert response.status_code == 200, response.text
    assert database_module.get_live_deployment(did).account_id == "acc-new"
    # The acknowledged stale lease has served its purpose as evidence; keeping
    # it would make every later control read the outcome as unknown forever.
    assert database_module.list_live_deployment_submission_claims(did) == []

    from live_runner.control_state import list_live_control_audit

    entries = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did and entry.get("succeeded")
    ]
    assert entries, "the accepted risk must be audited"
    assert entries[0]["detail"].get("unreconciled_submissions_acknowledged") == 1
    assert entries[0]["detail"]["pending_orders_recorded_as_ended"] == []


def test_an_open_pending_entry_blocks_the_repoint_until_acknowledged(
    isolated_db_sandbox, monkeypatch
):
    """The order may still rest at the old broker, which only a human can check (#835)."""
    from datetime import datetime, timezone

    from live_runner.control_state import list_live_control_audit
    from live_runner.ledger.store import save_live_signal
    from tests.builders import make_live_signal

    database_module, _engine, _data_dir = isolated_db_sandbox
    did, client, _viewer_main_module = _repoint_fixture(database_module)
    save_live_signal(
        make_live_signal(
            deployment_id=did,
            symbol="EURUSD",
            action="buy",
            theoretical_price=1.1,
            timestamp=datetime.now(timezone.utc),
            metadata={
                "broker_order_id": "ord-pending",
                "qty": 1000.0,
                "pending_entry_order_type": "limit",
                "pending_entry_level": 1.1,
            },
        )
    )

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )
    url = f"/api/live/deployments/{did}/account"
    body = {"account_id": "acc-new", "confirmation": {"confirmed_deployment_id": did}}

    refused = client.put(url, json=body)

    assert refused.status_code == 400, refused.text
    assert "ord-pending" in refused.json()["detail"]
    assert database_module.get_live_deployment(did).account_id == "acc-old"

    allowed = client.put(
        url, json={**body, "acknowledge_unreconciled_submissions": True}
    )

    assert allowed.status_code == 200, allowed.text
    assert database_module.get_live_deployment(did).account_id == "acc-new"
    (audited,) = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did and entry.get("succeeded")
    ]
    assert audited["detail"]["pending_orders_recorded_as_ended"] == ["ord-pending"]


def test_a_refused_repoint_names_every_open_order_and_the_way_out(
    isolated_db_sandbox, monkeypatch
):
    """One acknowledgement covers them all, so none may be cut off the answer (#835)."""
    import uuid
    from datetime import datetime, timezone

    from live_runner.control_state import list_live_control_audit
    from live_runner.ledger.store import save_live_signal
    from tests.builders import make_live_signal

    database_module, _engine, _data_dir = isolated_db_sandbox
    did, client, _viewer_main_module = _repoint_fixture(database_module, status="ACTIVE")
    order_ids = [str(uuid.uuid4()) for _ in range(6)]
    for minutes, order_id in enumerate(order_ids):
        save_live_signal(
            make_live_signal(
                deployment_id=did,
                symbol="EURUSD",
                action="buy",
                theoretical_price=1.1,
                timestamp=datetime.now(timezone.utc) - timedelta(minutes=minutes),
                metadata={
                    "broker_order_id": order_id,
                    "qty": 1000.0,
                    "pending_entry_order_type": "limit",
                    "pending_entry_level": 1.1,
                },
            )
        )
    _expire_a_submission_lease(database_module, did)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )

    refused = client.put(
        f"/api/live/deployments/{did}/account",
        json={"account_id": "acc-new", "confirmation": {"confirmed_deployment_id": did}},
    )

    assert refused.status_code == 400, refused.text
    (audited,) = [
        entry
        for entry in list_live_control_audit()
        if entry.get("target_id") == did
        and entry.get("action") == "deployment.account"
    ]
    for text in (refused.json()["detail"], audited["detail"]["reason"]):
        assert "1 submission lease" in text
        assert "acknowledge_unreconciled_submissions=true" in text
        assert [order_id for order_id in order_ids if order_id not in text] == []



def test_create_rejects_unsupported_trailing_override_with_400(monkeypatch):
    """#150 nit: the write-path trailing check must surface as a 400, not a 500."""
    import live_runner.accounts_env as accounts_env_module
    import viewer.main as viewer_main_module

    monkeypatch.setattr(
        viewer.routers.services,
        "list_services",
        lambda *args, **kwargs: [
            Service(
                id="88888888-8888-8888-8888-888888888888",
                name="RAMJET",
                type=ServiceType.DISCORD_BOT,
                status=ServiceStatus.RUNNING,
                config={
                    "token_env_key": "DISCORD_BOT_RAMJET_TOKEN",
                    "channel_id": "100000000000000002",
                },
                created_at=datetime.now(timezone.utc),
            )
        ],
    )
    monkeypatch.setattr(
        viewer.routers.live,
        "_ensure_live_account_for_deployment",
        lambda account_id: {
            "id": account_id,
            "broker": "alpaca",
            "name": "Labelled paper account",
            "broker_login": "PA-LABELLED-RAMJET",
        },
    )
    monkeypatch.setattr(
        viewer.routers.live,
        "create_live_deployment",
        lambda deployment: deployment,
    )

    client = TestClient(viewer_main_module.app)
    payload = {
        "strategy_name": "internal_strategy",
        "account_id": "acc-1",
        "symbols": ["AAPL"],
        "timeframe": "1h",
        "signal_source": "internal",
        "signal_config": {
            "signal_processor_config": {"trailing_mode": "supertrend_flip"},
        },
    }

    monkeypatch.setattr(
        accounts_env_module,
        "load",
        lambda *_args, **_kwargs: {
            "ALPACA_ACCOUNT_NAME_ACC1": "RamJet",
            "ALPACA_ACCOUNT_NUMBER_ACC1": "PA-LABELLED-RAMJET",
        },
    )
    response = client.post("/api/live/deployments", json=payload)
    assert response.status_code == 400
    assert "trailing" in response.json()["detail"]
    assert "supertrend_flip" in response.json()["detail"]


def _store_backtest(database, backtest_id: str, *, stats: dict, equity_curve: list[dict]) -> None:
    with _db_core.get_session() as session:
        session.add(
            _db_models.BacktestRecord(
                id=backtest_id,
                strategies=["demo"],
                engine="native",
                stats=stats,
                equity_curve=equity_curve,
            )
        )
        session.commit()


def test_load_backtest_metadata_row_surfaces_ruined(isolated_db):
    """#132: the stored ruin flag reaches the row that live-deployment selection reads."""
    database, _engine, _data_dir = isolated_db
    healthy_curve = [
        {"time": "2021-01-04", "equity": 100.0},
        {"time": "2021-01-05", "equity": 90.0},
    ]
    _store_backtest(database, "ruined", stats={"ruined": True}, equity_curve=healthy_curve)
    _store_backtest(database, "healthy", stats={"ruined": False}, equity_curve=healthy_curve)

    assert _backtest_store.load_backtest_metadata_row("ruined")["ruined"] is True
    assert _backtest_store.load_backtest_metadata_row("healthy")["ruined"] is False
    by_id = {row["id"]: row["ruined"] for row in _backtest_store.list_backtest_metadata_rows()}
    assert by_id == {"ruined": True, "healthy": False}


def test_legacy_backtest_without_flag_derives_ruin_from_equity_curve(isolated_db):
    """A pre-#132 artifact has no ``ruined`` key; its stored curve decides, fail-closed."""
    database, _engine, _data_dir = isolated_db
    legacy_stats = {"sharpe_ratio": 2.5, "cagr": 0.4}
    _store_backtest(
        database,
        "legacy-ruined",
        stats=legacy_stats,
        equity_curve=[
            {"time": "2021-01-04", "equity": 100.0},
            {"time": "2021-01-05", "equity": 0.0},
            {"time": "2021-01-06", "equity": 80.0},
        ],
    )
    _store_backtest(
        database,
        "legacy-healthy",
        stats=legacy_stats,
        equity_curve=[
            {"time": "2021-01-04", "equity": 100.0},
            {"time": "2021-01-05", "equity": 110.0},
        ],
    )
    _store_backtest(database, "legacy-no-curve", stats=legacy_stats, equity_curve=[])

    assert _backtest_store.load_backtest_metadata_row("legacy-ruined")["ruined"] is True
    assert _backtest_store.load_backtest_metadata_row("legacy-healthy")["ruined"] is False
    assert _backtest_store.load_backtest_metadata_row("legacy-no-curve")["ruined"] is False


def test_explicit_not_ruined_flag_is_authoritative_over_curve(isolated_db):
    database, _engine, _data_dir = isolated_db
    _store_backtest(
        database,
        "flagged-healthy",
        stats={"ruined": False},
        equity_curve=[{"time": "2021-01-04", "equity": 0.0}],
    )

    assert _backtest_store.load_backtest_metadata_row("flagged-healthy")["ruined"] is False


def test_degenerate_curve_metadata_publishes_null_return_and_drawdown(isolated_db):
    """A 0.0 placeholder that `undefined_metrics` names must not read as a measurement."""
    database, _engine, _data_dir = isolated_db
    _store_backtest(
        database,
        "degenerate",
        stats={
            "total_return": 0.0,
            "max_drawdown_pct": 0.0,
            "undefined_metrics": ["total_return", "max_drawdown_pct"],
        },
        equity_curve=[],
    )
    _store_backtest(
        database,
        "legacy-measured",
        stats={"total_return": 0.0, "max_drawdown_pct": 0.0},
        equity_curve=[],
    )

    row = _backtest_store.load_backtest_metadata_row("degenerate")
    assert row["total_return"] is None
    assert row["max_drawdown"] is None
    legacy = _backtest_store.load_backtest_metadata_row("legacy-measured")
    assert legacy["total_return"] == 0.0
    assert legacy["max_drawdown"] == 0.0


def test_legacy_curve_with_unreadable_point_fails_closed(isolated_db):
    """An unreadable or non-finite equity point cannot prove the account survived."""
    database, _engine, _data_dir = isolated_db
    legacy_stats = {"sharpe_ratio": 2.5}
    bad_points = (
        ("none", None),
        ("text", "n/a"),
        ("nan", float("nan")),
        ("inf", float("inf")),
        # Stored JSON, but outside float64 range: float() raises OverflowError.
        ("overflow", 10**400),
    )
    for backtest_id, bad_equity in bad_points:
        _store_backtest(
            database,
            f"legacy-{backtest_id}",
            stats=legacy_stats,
            equity_curve=[
                {"time": "2021-01-04", "equity": 100.0},
                {"time": "2021-01-05", "equity": bad_equity},
            ],
        )
        assert _backtest_store.load_backtest_metadata_row(f"legacy-{backtest_id}")["ruined"] is True

    _store_backtest(
        database,
        "legacy-readable-ruin",
        stats=legacy_stats,
        equity_curve=[
            {"time": "2021-01-04", "equity": 100.0},
            {"time": "2021-01-05", "equity": None},
            {"time": "2021-01-06", "equity": -5.0},
        ],
    )
    assert _backtest_store.load_backtest_metadata_row("legacy-readable-ruin")["ruined"] is True


def test_ruined_backtest_metadata_publishes_null_cagr(isolated_db):
    database, _engine, _data_dir = isolated_db
    _store_backtest(
        database,
        "ruined-cagr",
        stats={"ruined": True, "cagr": None, "undefined_metrics": ["cagr"]},
        equity_curve=[],
    )

    assert _backtest_store.load_backtest_metadata_row("ruined-cagr")["cagr"] is None


def test_live_dashboard_passes_unknown_totals_through_as_null(monkeypatch):
    """A fill with an unusable price makes the account totals None; never a silent 0."""
    import viewer.main as viewer_main_module

    account = LiveAccountConfig(id="acct-1", broker="alpaca", name="Account One")
    monkeypatch.setattr(viewer.http_helpers, "list_live_accounts", lambda: [account])
    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: [])
    monkeypatch.setattr(
        viewer.live_stats,
        "live_account_stats_payload",
        lambda _account_id: {
            "account_id": _account_id,
            "current_equity": 10000.0,
            "current_balance": 9900.0,
            "total_trades": None,
            "total_pnl": None,
            "pnl_complete": False,
        },
    )

    async def _fake_trades(_account_id):
        return {"account_id": _account_id, "deployment_ids": [], "trades": []}

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _fake_trades)

    response = TestClient(viewer_main_module.app).get("/api/live/dashboard")

    assert response.status_code == 200
    (row,) = response.json()["accounts"]
    assert row["total_trades"] is None
    assert row["total_pnl"] is None


def _stored_discord_live_deployment(deployment_id: str) -> "LiveDeploymentConfig":
    """A discord deployment as the DB read path rehydrates it (stored-row context)."""
    from shared.models import STORED_ROW_CONTEXT

    return LiveDeploymentConfig.model_validate(
        {
            "id": deployment_id,
            "strategy_name": "discord::nitro",
            "account_id": "acc-disc",
            "symbols": ["AAPL"],
            "timeframe": "1h",
            "status": "PAUSED",
            "signal_source": "discord",
            "signal_source_type": "discord",
            "signal_config": {"channel_id": "123456789012345678"},
        },
        context={STORED_ROW_CONTEXT: True},
    )


def test_arming_a_retired_discord_deployment_is_refused_without_broker_contact(
    monkeypatch, isolated_db_sandbox
):
    """PUT /status ACTIVE on a stored discord row: 409 'retired', no broker call."""
    import uuid as _uuid

    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-disc", "alpaca", is_demo=True)

    broker_calls: list[str] = []

    async def _must_not_reverify(account_id: str) -> bool:
        broker_calls.append(account_id)
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _must_not_reverify
    )

    deployment_id = str(_uuid.uuid4())
    database_module.create_live_deployment(
        _stored_discord_live_deployment(deployment_id)
    )

    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{deployment_id}/status",
        json={
            "status": "ACTIVE",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )

    assert response.status_code == 409
    assert "retired" in response.json()["detail"]
    assert broker_calls == []
    assert database_module.get_live_deployment(deployment_id).status == "PAUSED"


def test_creating_a_deployment_with_a_discord_signal_source_is_refused(isolated_db_sandbox):
    """POST /api/live/deployments with signal_source_type 'discord' -> 400."""
    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    database_module, _engine, _data_dir = isolated_db_sandbox
    database_module.ensure_live_account("acc-1", "alpaca", is_demo=True)

    client = TestClient(viewer_main_module.app)
    response = client.post(
        "/api/live/deployments",
        json={
            "strategy_name": "discord::nitro",
            "account_id": "acc-1",
            "symbols": ["AAPL"],
            "timeframe": "1h",
            "signal_source_type": "discord",
            "signal_source": "discord",
            "signal_config": {"channel_id": "123456789012345678"},
        },
    )

    assert response.status_code == 400
    assert "retired" in response.json()["detail"]


def test_live_dashboard_keeps_unknown_equity_unknown(monkeypatch):
    """A null stats equity must not fold into a measured $0 (G22)."""
    import viewer.main as viewer_main_module

    account = LiveAccountConfig(id="acct-1", broker="alpaca", name="Account One")
    deployment = LiveDeploymentConfig(
        id="66666666-6666-6666-6666-666666666666",
        strategy_name="live_strategy",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
    )

    monkeypatch.setattr(viewer.http_helpers, "list_live_accounts", lambda: [account])
    monkeypatch.setattr(viewer.http_helpers, "list_live_deployments", lambda: [deployment])
    monkeypatch.setattr(
        viewer.live_stats,
        "live_account_stats_payload",
        lambda _account_id: {
            "account_id": _account_id,
            "current_equity": None,
            "current_balance": None,
            "total_trades": 0,
            "total_pnl": None,
        },
    )

    async def _fake_trades(_account_id):
        return {"account_id": _account_id, "deployment_ids": [], "trades": []}

    monkeypatch.setattr(viewer.http_helpers, "_live_trades_payload", _fake_trades)

    client = TestClient(viewer_main_module.app)
    response = client.get("/api/live/dashboard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["accounts"][0]["current_equity"] is None
    assert payload["accounts"][0]["current_balance"] is None
    # One unknown account makes the fleet total unknown, not a smaller sum.
    assert payload["capital"]["total_equity"] is None
    assert payload["active_strategies"][0]["capital_allocation"] is None
    assert payload["active_strategies"][0]["account_equity"] is None


def _quote_bar(moment: datetime) -> dict:
    return {
        "symbol": "EURUSD",
        "timestamp": moment.isoformat(),
        "time": moment.timestamp(),
        "open": 1.1,
        "high": 1.2,
        "low": 1.0,
        "close": 1.15,
        "volume": 5.0,
    }


def _quotes_client(monkeypatch, stream_bars: list[dict]) -> TestClient:
    import viewer.main as viewer_main_module

    class _FakeMarketDataService:
        async def get_quote_payload(self, symbol: str):
            latest = stream_bars[-1] if stream_bars else None
            return {"symbol": symbol.upper(), "latest": latest, "bars": stream_bars}

    monkeypatch.setattr(viewer.http_helpers, "_live_market_data_service", _FakeMarketDataService())
    return TestClient(viewer_main_module.app)


@pytest.mark.parametrize(("age", "stale"), [(timedelta(minutes=2), False), (timedelta(days=3), True)])
def test_live_quotes_name_the_live_stream_and_judge_its_age(monkeypatch, age, stale):
    moment = datetime.now(timezone.utc) - age
    client = _quotes_client(monkeypatch, [_quote_bar(moment)])

    payload = client.get("/api/live/quotes/EURUSD").json()

    assert payload["source"] == "live_stream"
    assert payload["timeframe"] == "1m"
    assert payload["last_bar_at"] == moment.isoformat()
    assert payload["stale"] is stale
    assert payload["latest"]["close"] == 1.15


@pytest.mark.parametrize(("age", "stale"), [(timedelta(hours=2), False), (timedelta(days=3), True)])
def test_live_quotes_fallback_is_labelled_stored(monkeypatch, age, stale):
    """Stored OHLCV was served as if it were a live quote (#754)."""
    moment = datetime.now(timezone.utc) - age
    frame = pd.DataFrame([{**_quote_bar(moment), "timestamp": moment}])
    monkeypatch.setattr(
        viewer.http_helpers.legacy_viewer,
        "_load_ohlcv_df",
        lambda _symbol, timeframe: frame if timeframe == "1h" else None,
    )
    client = _quotes_client(monkeypatch, [])

    payload = client.get("/api/live/quotes/EURUSD").json()

    assert payload["source"] == "stored"
    assert payload["timeframe"] == "1h"
    assert pd.Timestamp(payload["last_bar_at"]) == pd.Timestamp(moment)
    assert payload["stale"] is stale


@pytest.mark.parametrize(
    ("timeframe", "limit"),
    [
        ("1m", timedelta(minutes=16)),  # the 15 minute floor after the bar closed
        ("1h", timedelta(hours=4)),  # the bar itself plus three more
        ("1d", timedelta(days=4)),
    ],
)
def test_quote_staleness_follows_the_timeframe(timeframe, limit):
    from viewer.routers.live import _quote_is_stale

    now = datetime(2026, 1, 9, tzinfo=timezone.utc)
    assert _quote_is_stale((now - limit).timestamp(), timeframe, now=now) is False
    assert _quote_is_stale((now - limit).timestamp() - 1, timeframe, now=now) is True
