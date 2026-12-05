"""Characterization tests for the public ``viewer.live_control`` seam.

These pin the behaviour of the live-deployment control helpers that moved
out of ``viewer/main.py``: actor attribution, confirmation gates, audit
writes, deployment serialization, signal-source/route/promotion validation,
the submission drain, broker re-verification and the kill-switch payload.
``viewer.main`` keeps private aliases, so the route module and existing
tests patching ``viewer.main`` collaborators are unaffected.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from shared.models import LiveControlConfirmation, LiveDeploymentConfig


def _deployment(**overrides) -> LiveDeploymentConfig:
    payload = {
        "strategy_name": "demo",
        "account_id": "acc-1",
        "symbols": ["AAPL"],
        "timeframe": "1d",
        "status": "PAUSED",
        "signal_source_type": "internal",
        "signal_source": "internal",
    }
    payload.update(overrides)
    return LiveDeploymentConfig(**payload)


def test_live_control_actor_reads_operator_header():
    from viewer.live_control import live_control_actor

    request = SimpleNamespace(headers={"X-Operator": "alice"})
    assert live_control_actor(request) == "alice"
    assert live_control_actor(SimpleNamespace(headers={})) == "local-operator"
    assert live_control_actor(SimpleNamespace(headers={"X-Operator": "   "})) == "local-operator"
    assert live_control_actor(None) == "local-operator"
    assert live_control_actor(SimpleNamespace()) == "local-operator"


def test_audit_live_control_records_actor_and_never_raises(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import audit_live_control

    recorded = []
    monkeypatch.setattr(
        viewer_main_module,
        "record_live_control_audit",
        lambda **kwargs: recorded.append(kwargs),
    )

    async def _run() -> None:
        await audit_live_control(
            action="deployment.status",
            target_type="live_deployment",
            target_id="dep-1",
            request=SimpleNamespace(headers={"X-Operator": "alice"}),
            succeeded=False,
            detail={"reason": "test"},
        )

    asyncio.run(_run())

    assert recorded == [
        {
            "action": "deployment.status",
            "target_type": "live_deployment",
            "target_id": "dep-1",
            "actor": "alice",
            "succeeded": False,
            "detail": {"reason": "test"},
        }
    ]

    def _boom(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(viewer_main_module, "record_live_control_audit", _boom)
    asyncio.run(_run())


def test_require_live_control_confirmation_gates_and_audits(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import require_live_control_confirmation

    recorded = []
    monkeypatch.setattr(
        viewer_main_module,
        "record_live_control_audit",
        lambda **kwargs: recorded.append(kwargs),
    )

    async def _run(confirmation) -> None:
        await require_live_control_confirmation(
            action="deployment.delete",
            deployment_id="dep-1",
            confirmation=confirmation,
            request=None,
        )

    missing_call = _run(None)
    with pytest.raises(HTTPException) as missing:
        asyncio.run(missing_call)
    assert missing.value.status_code == 428
    assert recorded[-1]["succeeded"] is False
    assert recorded[-1]["detail"]["reason"] == "no confirmation supplied"

    wrong = LiveControlConfirmation(confirmed_deployment_id="dep-2")
    mismatch_call = _run(wrong)
    with pytest.raises(HTTPException) as mismatch:
        asyncio.run(mismatch_call)
    assert mismatch.value.status_code == 409
    assert recorded[-1]["detail"]["reason"] == "confirmation named a different deployment"

    asyncio.run(_run(LiveControlConfirmation(confirmed_deployment_id="dep-1")))
    assert len(recorded) == 2


def test_serialize_live_deployment_payload_reports_unenforced_stop():
    from viewer.live_control import serialize_live_deployment_payload

    stopped = _deployment(status="STOPPED")
    payload = serialize_live_deployment_payload(stopped)
    assert payload["exposure_may_be_open"] is True
    assert payload["stopped_enforced_at"] is None

    enforced = _deployment(
        status="STOPPED",
        stopped_enforced_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    payload = serialize_live_deployment_payload(enforced)
    assert payload["exposure_may_be_open"] is False
    assert payload["stopped_enforced_at"] == "2026-01-01T00:00:00+00:00"


def test_serialize_live_deployment_payload_distinguishes_unread_conflicts():
    from viewer.live_control import serialize_live_deployment_payload

    deployment = _deployment(status="PAUSED")

    unread = serialize_live_deployment_payload(deployment)
    assert unread["broker_order_conflicts"] is None
    assert unread["halted_for_broker_order_conflict"] is False

    conflict = {"signal_id": "s1", "conflicting_broker_order_ids": ["o1"]}
    read_empty = serialize_live_deployment_payload(deployment, [])
    assert read_empty["broker_order_conflicts"] == []
    assert read_empty["halted_for_broker_order_conflict"] is False

    read_conflict = serialize_live_deployment_payload(deployment, [conflict])
    assert read_conflict["broker_order_conflicts"] == [conflict]
    assert read_conflict["halted_for_broker_order_conflict"] is True

    active_with_conflict = serialize_live_deployment_payload(
        _deployment(status="ACTIVE"), [conflict]
    )
    assert active_with_conflict["halted_for_broker_order_conflict"] is False


def test_serialize_live_deployment_payload_truncates_conflict_list():
    import viewer.main as viewer_main_module
    from viewer.live_control import serialize_live_deployment_payload

    cap = viewer_main_module.MAX_BROKER_ORDER_CONFLICT_ROWS
    conflicts = [
        {"signal_id": f"s{i}", "conflicting_broker_order_ids": [f"o{i}"]}
        for i in range(cap + 5)
    ]
    payload = serialize_live_deployment_payload(_deployment(), conflicts)
    assert len(payload["broker_order_conflicts"]) == cap
    assert payload["broker_order_conflicts_truncated"] is True


def test_serialize_live_deployment_payload_surfaces_entries_halt():
    from shared.database import ENTRIES_HALT_SETTINGS_KEY
    from viewer.live_control import serialize_live_deployment_payload

    deployment = _deployment(
        status="ACTIVE",
        settings={
            ENTRIES_HALT_SETTINGS_KEY: {
                "halted": True,
                "at": "2026-01-02T03:04:05+00:00",
                "by": "reconciliation",
            }
        },
    )
    payload = serialize_live_deployment_payload(deployment)
    assert payload["entries_halted"] is True
    assert payload["entries_halted_at"] == "2026-01-02T03:04:05+00:00"
    assert payload["entries_halted_by"] == "reconciliation"


def test_resolve_live_deployment_signal_source_validates_and_normalizes():
    from fastapi import HTTPException

    from viewer.live_control import resolve_live_deployment_signal_source

    with pytest.raises(HTTPException) as no_strategy:
        resolve_live_deployment_signal_source(
            strategy_name="", symbols=["AAPL"], signal_config_payload={}
        )
    assert no_strategy.value.status_code == 400

    with pytest.raises(HTTPException) as no_symbols:
        resolve_live_deployment_signal_source(
            strategy_name="demo", symbols=[], signal_config_payload={}
        )
    assert no_symbols.value.status_code == 400

    source_id, symbol_filter, strategy, symbols, config = resolve_live_deployment_signal_source(
        strategy_name="demo", symbols=["AAPL"], signal_config_payload={"k": "v"}
    )
    assert (source_id, symbol_filter) == ("", [])
    assert strategy == "demo"
    assert symbols == ["AAPL"]
    assert config == {"k": "v"}


def test_promotion_gate_refusal_returns_reason_or_none(monkeypatch):
    import viewer.main as viewer_main_module
    from runner.promotion_gate import StrategyNotPromotedError
    from viewer.live_control import promotion_gate_refusal

    deployment = _deployment()

    def _refuse(_deployment, *, real_money):
        raise StrategyNotPromotedError("Promotion gate refused: no promotion ledger")

    monkeypatch.setattr(viewer_main_module, "enforce_promotion_gate", _refuse)
    assert (
        promotion_gate_refusal(deployment, demo_flag=True)
        == "Promotion gate refused: no promotion ledger"
    )

    monkeypatch.setattr(viewer_main_module, "enforce_promotion_gate", lambda *a, **k: None)
    assert promotion_gate_refusal(deployment, demo_flag=None) is None


def test_require_promotion_gate_raises_409_on_refusal(monkeypatch):
    import viewer.main as viewer_main_module
    from runner.promotion_gate import StrategyNotPromotedError
    from viewer.live_control import require_promotion_gate

    def _refuse(_deployment, *, real_money):
        raise StrategyNotPromotedError("Promotion gate refused: no promotion ledger")

    monkeypatch.setattr(viewer_main_module, "enforce_promotion_gate", _refuse)
    deployment = _deployment()
    with pytest.raises(HTTPException) as refusal:
        require_promotion_gate(deployment, demo_flag=False)
    assert refusal.value.status_code == 409
    assert "no promotion ledger" in refusal.value.detail


def test_pause_non_demo_deployments_pauses_real_money_rows():
    from viewer.live_control import pause_non_demo_deployments

    demo_active = _deployment(
        strategy_name="demo-ok", account_id="acc-demo", status="ACTIVE"
    )
    live_active = _deployment(
        strategy_name="live-row", account_id="acc-live", status="ACTIVE"
    )
    unknown_active = _deployment(
        strategy_name="unknown-row", account_id="acc-unknown", status="ACTIVE"
    )
    already_paused = _deployment(
        strategy_name="paused-row", account_id="acc-paused", status="PAUSED"
    )
    plan = [demo_active, live_active, unknown_active, already_paused]

    deployments, paused = pause_non_demo_deployments(
        plan,
        {"acc-demo": True, "acc-live": False, "acc-unknown": None, "acc-paused": False},
    )

    assert [item.status for item in deployments] == [
        "ACTIVE",
        "PAUSED",
        "PAUSED",
        "PAUSED",
    ]
    # The requested-PAUSED row keeps its own status and is not reported.
    assert deployments[3] is already_paused
    assert deployments[0] is demo_active
    assert deployments[1].strategy_name == "live-row"
    assert deployments[2].strategy_name == "unknown-row"
    assert {item["strategy_name"]: item["reason"] for item in paused} == {
        "live-row": "the broker reports this account as live (non-demo)",
        "unknown-row": "the broker could not assert that this account is demo",
    }


def test_pause_non_demo_deployments_leaves_demo_and_paused_rows_untouched():
    from viewer.live_control import pause_non_demo_deployments

    demo = _deployment(account_id="acc-demo", status="ACTIVE")
    paused_row = _deployment(account_id="acc-live", status="PAUSED")
    deployments, paused = pause_non_demo_deployments(
        [demo, paused_row], {"acc-demo": True, "acc-live": False}
    )
    assert deployments == [demo, paused_row]
    assert paused == []


def test_drain_live_deployment_submissions_reports_drain_states(monkeypatch):
    import viewer.main as viewer_main_module
    from shared.database import LiveDeploymentSubmissionClaim
    from viewer.live_control import (
        LiveSubmissionDrainOutcome,
        drain_live_deployment_submissions,
    )

    now = datetime.now(timezone.utc).replace(tzinfo=None)

    monkeypatch.setattr(
        viewer_main_module, "list_live_deployment_submission_claims", lambda _id: []
    )
    monkeypatch.setattr(viewer_main_module.live, "list_live_deployment_submission_claims", viewer_main_module.list_live_deployment_submission_claims)
    drained = asyncio.run(drain_live_deployment_submissions("dep-1"))
    assert drained.outcome is LiveSubmissionDrainOutcome.DRAINED
    assert drained.complete is True

    live_claim = LiveDeploymentSubmissionClaim(
        token="t1", expires_at=now + timedelta(seconds=30), expired=False
    )
    monkeypatch.setattr(
        viewer_main_module,
        "list_live_deployment_submission_claims",
        lambda _id: [live_claim],
    )
    in_flight = asyncio.run(
        drain_live_deployment_submissions("dep-1", timeout_seconds=0.0)
    )
    assert in_flight.outcome is LiveSubmissionDrainOutcome.IN_FLIGHT
    assert in_flight.in_flight == 1
    assert in_flight.complete is False

    expired_claim = LiveDeploymentSubmissionClaim(
        token="t2", expires_at=now - timedelta(seconds=1), expired=True
    )
    monkeypatch.setattr(
        viewer_main_module,
        "list_live_deployment_submission_claims",
        lambda _id: [expired_claim],
    )
    indeterminate = asyncio.run(drain_live_deployment_submissions("dep-1"))
    assert indeterminate.outcome is LiveSubmissionDrainOutcome.INDETERMINATE
    assert indeterminate.expired_unreleased == 1


def test_broker_reported_demo_flag_reads_discovery(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import broker_reported_demo_flag

    monkeypatch.setattr(
        viewer_main_module,
        "_cached_live_accounts_payload",
        lambda *, force_refresh: [
            {"id": "acc-1", "is_demo": True, "is_demo_asserted": True},
            {"id": "acc-2", "is_demo": False, "is_demo_asserted": True},
            {"id": "acc-3", "is_demo": True, "is_demo_asserted": False},
            {"id": "acc-4"},
        ],
    )
    monkeypatch.setattr(viewer_main_module._vh, "_cached_live_accounts_payload", viewer_main_module._cached_live_accounts_payload)
    assert asyncio.run(broker_reported_demo_flag("acc-1")) is True
    assert asyncio.run(broker_reported_demo_flag("acc-2")) is False
    assert asyncio.run(broker_reported_demo_flag("acc-3")) is None
    assert asyncio.run(broker_reported_demo_flag("acc-4")) is None
    assert asyncio.run(broker_reported_demo_flag("acc-missing")) is None

    def _boom(*, force_refresh):
        raise RuntimeError("discovery down")

    monkeypatch.setattr(viewer_main_module, "_cached_live_accounts_payload", _boom)
    monkeypatch.setattr(viewer_main_module._vh, "_cached_live_accounts_payload", viewer_main_module._cached_live_accounts_payload)
    assert asyncio.run(broker_reported_demo_flag("acc-1")) is None


def test_reverify_account_against_broker_fails_closed(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import reverify_account_against_broker

    monkeypatch.setattr(
        viewer_main_module,
        "_discover_live_accounts_payload",
        lambda: [{"id": "acc-1", "is_demo": True}],
    )
    monkeypatch.setattr(viewer_main_module._vh, "_discover_live_accounts_payload", viewer_main_module._discover_live_accounts_payload)
    assert asyncio.run(reverify_account_against_broker("acc-1")) is True

    monkeypatch.setattr(
        viewer_main_module,
        "_discover_live_accounts_payload",
        lambda: [{"id": "acc-1", "is_demo": False}],
    )
    assert asyncio.run(reverify_account_against_broker("acc-1")) is False

    monkeypatch.setattr(
        viewer_main_module, "_discover_live_accounts_payload", lambda: []
    )
    assert asyncio.run(reverify_account_against_broker("acc-1")) is False

    def _boom():
        raise RuntimeError("discovery down")

    monkeypatch.setattr(viewer_main_module, "_discover_live_accounts_payload", _boom)
    monkeypatch.setattr(viewer_main_module._vh, "_discover_live_accounts_payload", viewer_main_module._discover_live_accounts_payload)
    assert asyncio.run(reverify_account_against_broker("acc-1")) is False


def test_require_kill_switch_confirmation_gates_scope(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import require_kill_switch_confirmation

    recorded = []
    monkeypatch.setattr(
        viewer_main_module,
        "record_live_control_audit",
        lambda **kwargs: recorded.append(kwargs),
    )

    async def _run(confirmed_scope) -> None:
        await require_kill_switch_confirmation(
            action="kill_switch.resume",
            scope="acc-1",
            confirmed_scope=confirmed_scope,
            request=None,
            why="re-enables trading.",
        )

    missing_call = _run(None)
    with pytest.raises(HTTPException) as missing:
        asyncio.run(missing_call)
    assert missing.value.status_code == 428
    assert recorded[-1]["target_type"] == "live_kill_switch"
    assert recorded[-1]["succeeded"] is False

    mismatch_call = _run("acc-2")
    with pytest.raises(HTTPException) as mismatch:
        asyncio.run(mismatch_call)
    assert mismatch.value.status_code == 409

    asyncio.run(_run("acc-1"))
    assert len(recorded) == 2


def test_live_kill_switch_state_payload_combines_state_and_history(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import live_kill_switch_state_payload

    class _Halt:
        value = "entries"

    state = SimpleNamespace(
        halted_scopes=lambda: ["global", "acc-1"],
        halts={"global": _Halt(), "acc-1": _Halt()},
    )
    monkeypatch.setattr(
        viewer_main_module, "read_kill_switch_state", lambda: state
    )
    monkeypatch.setattr(viewer_main_module.live, "read_kill_switch_state", viewer_main_module.read_kill_switch_state)
    monkeypatch.setattr(
        viewer_main_module,
        "kill_switch_payload",
        lambda resolved: {"halted": True, "scopes": ["global"]},
    )

    halted_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def _state_for(scope):
        if scope == "acc-1":
            raise RuntimeError("history read failed")
        return SimpleNamespace(
            halted_at=halted_at, halted_by="alice", reason="incident"
        )

    monkeypatch.setattr(
        viewer_main_module, "get_live_kill_switch_state", _state_for
    )

    payload = asyncio.run(live_kill_switch_state_payload())
    assert payload["halted"] is True
    assert payload["scopes"] == ["global"]
    details = {item["scope"]: item for item in payload["halt_details"]}
    assert details["global"]["halted_by"] == "alice"
    assert details["global"]["history_available"] is True
    assert details["acc-1"]["history_available"] is False
    assert details["acc-1"]["halted_by"] == "unknown"


def test_ensure_live_account_for_deployment_paths(monkeypatch):
    import viewer.main as viewer_main_module
    from viewer.live_control import ensure_live_account_for_deployment

    existing = SimpleNamespace(id="acc-1", broker="alpaca", name="Alpaca")
    monkeypatch.setattr(
        viewer_main_module, "list_live_accounts", lambda: [existing]
    )
    monkeypatch.setattr(viewer_main_module._vh, "list_live_accounts", viewer_main_module.list_live_accounts)
    monkeypatch.setattr(
        viewer_main_module,
        "_serialize_live_account_payload",
        lambda account: {"id": account.id, "broker": account.broker},
    )
    monkeypatch.setattr(viewer_main_module.live, "_serialize_live_account_payload", viewer_main_module._serialize_live_account_payload)
    assert ensure_live_account_for_deployment("acc-1") == {
        "id": "acc-1",
        "broker": "alpaca",
    }

    monkeypatch.setattr(viewer_main_module, "list_live_accounts", lambda: [])
    monkeypatch.setattr(viewer_main_module._vh, "list_live_accounts", viewer_main_module.list_live_accounts)
    monkeypatch.setattr(
        viewer_main_module,
        "_cached_live_accounts_payload",
        lambda *, force_refresh: [
            {
                "id": "acc-2",
                "broker": "ctrader",
                "name": "cTrader",
                "ctid": "ct-9",
                "broker_login": "bl-9",
            }
        ],
    )
    monkeypatch.setattr(viewer_main_module._vh, "_cached_live_accounts_payload", viewer_main_module._cached_live_accounts_payload)
    ensured = []
    monkeypatch.setattr(
        viewer_main_module,
        "ensure_live_account",
        lambda account_id, broker, **kwargs: ensured.append(
            (account_id, broker, kwargs)
        )
        or SimpleNamespace(id=account_id, broker=broker, name=kwargs.get("name")),
    )
    assert ensure_live_account_for_deployment("acc-2")["id"] == "acc-2"
    assert ensured == [
        (
            "acc-2",
            "ctrader",
            {"name": "cTrader", "ctid": "ct-9", "broker_login": "bl-9"},
        )
    ]

    monkeypatch.setattr(
        viewer_main_module,
        "_cached_live_accounts_payload",
        lambda *, force_refresh: [],
    )
    persisted = SimpleNamespace(id="acc-3", broker="alpaca", name="Stored")
    monkeypatch.setattr(
        viewer_main_module, "get_live_account", lambda account_id: persisted
    )
    monkeypatch.setattr(viewer_main_module._vh, "get_live_account", viewer_main_module.get_live_account)
    assert ensure_live_account_for_deployment("acc-3")["id"] == "acc-3"

    monkeypatch.setattr(viewer_main_module, "get_live_account", lambda _id: None)
    monkeypatch.setattr(viewer_main_module._vh, "get_live_account", viewer_main_module.get_live_account)
    with pytest.raises(HTTPException) as missing:
        ensure_live_account_for_deployment("acc-missing")
    assert missing.value.status_code == 400
    assert "Unknown live account" in missing.value.detail


def test_kill_switch_request_models():
    from viewer.live_control import (
        LiveKillSwitchHaltRequest,
        LiveKillSwitchResumeRequest,
    )

    halt = LiveKillSwitchHaltRequest(scope="global", mode="entries", reason="incident")
    assert halt.scope == "global"
    assert halt.mode == "entries"
    assert halt.confirmed_scope is None

    resume = LiveKillSwitchResumeRequest(scope="acc-1", confirmed_scope="acc-1")
    assert resume.confirmed_scope == "acc-1"


def test_log_live_endpoint_request_emits_debug_record():
    import viewer.main as viewer_main_module
    from viewer.live_control import log_live_endpoint_request

    # The service logger (``trading.viewer``) has propagate=False, so caplog
    # cannot see it; attach a handler to the logger object itself.
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    logger = viewer_main_module.logger
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        log_live_endpoint_request("/api/live/deployments", deployment_id="dep-1")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    assert len(records) == 1
    record = records[0]
    assert record.name == logger.name
    assert record.getMessage() == "Live API request params"
    assert record.data == {
        "endpoint": "/api/live/deployments",
        "params": {"deployment_id": "dep-1"},
    }


def test_viewer_main_keeps_private_aliases_for_moved_names():
    """Every moved helper stays reachable on ``viewer.main`` for routes/tests."""
    import viewer.live_control as live_control
    import viewer.main as viewer_main_module

    aliases = {
        "_live_control_actor": live_control.live_control_actor,
        "_require_live_control_confirmation": (
            live_control.require_live_control_confirmation
        ),
        "_audit_live_control": live_control.audit_live_control,
        "_log_live_endpoint_request": live_control.log_live_endpoint_request,
        "_serialize_live_deployment_payload": (
            live_control.serialize_live_deployment_payload
        ),
        "_ensure_live_account_for_deployment": (
            live_control.ensure_live_account_for_deployment
        ),
        "_resolve_live_deployment_signal_source": (
            live_control.resolve_live_deployment_signal_source
        ),
        "_broker_reported_demo_flag": live_control.broker_reported_demo_flag,
        "_promotion_gate_refusal": live_control.promotion_gate_refusal,
        "_require_promotion_gate": live_control.require_promotion_gate,
        "_pause_non_demo_deployments": live_control.pause_non_demo_deployments,
        "_drain_live_deployment_submissions": (
            live_control.drain_live_deployment_submissions
        ),
        "_reverify_account_against_broker": (
            live_control.reverify_account_against_broker
        ),
        "_require_kill_switch_confirmation": (
            live_control.require_kill_switch_confirmation
        ),
        "_kill_switch_details": live_control.kill_switch_details,
        "_live_kill_switch_state_payload": (
            live_control.live_kill_switch_state_payload
        ),
        "LiveSubmissionDrainOutcome": live_control.LiveSubmissionDrainOutcome,
        "LiveSubmissionDrainResult": live_control.LiveSubmissionDrainResult,
        "LiveKillSwitchHaltRequest": live_control.LiveKillSwitchHaltRequest,
        "LiveKillSwitchResumeRequest": live_control.LiveKillSwitchResumeRequest,
    }
    for name, expected in aliases.items():
        assert getattr(viewer_main_module, name) is expected, name


def test_live_control_main_collaborators_all_exist():
    """Every ``_main().<name>`` lookup must resolve on ``viewer.main``.

    ``live_control`` resolves its collaborators lazily through ``viewer.main``
    so monkeypatching keeps working; the re-exported names there are
    load-bearing. If one is dropped, the failure only surfaces at request
    time, so pin the resolved set here.
    """
    import re
    from pathlib import Path

    import viewer.live_control as live_control
    import viewer.main as viewer_main_module

    source = Path(live_control.__file__).read_text(encoding="utf-8")
    names = set(re.findall(r"_main\(\)\.([A-Za-z_][A-Za-z0-9_]*)", source))
    assert names, "expected _main().<name> collaborator lookups in live_control"
    missing = sorted(
        name for name in names if not hasattr(viewer_main_module, name)
    )
    assert not missing
