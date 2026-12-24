"""G05: one deployment-validation entry point, proven by a rule x entry-point matrix.

Every invalid deployment setting must be refused the same way no matter where
the deployment comes from: the create API, the account re-point API, the YAML
config load and the daemon's DB load. Before G05 each entry point enforced a
different subset - e.g. re-pointing ran only the trailing check, never the
StockKit route check - so the 25 cells ``origin/main`` accepted were
``xfail(strict)`` in the test-first commit; they pass now that every entry
point routes through ``live_runner.deployment_validation.validate_deployment``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import viewer.http_helpers
import viewer.routers.live
from live_runner.deployments_store import (
    create_live_deployment,
    update_live_deployment_account,
)
from shared.models import STORED_ROW_CONTEXT, LiveAccountConfig, LiveDeploymentConfig

#: An override the RamJet processor refuses although its trailing mode is valid
#: on every live broker (#800).
REFUSED_PROCESSOR_CONFIG = {"trailing_mode": "none", "trailing_percent": 0.02}

ACCOUNT_ID = "acc-matrix"
TARGET_ACCOUNT_ID = "acc-matrix-target"


def _deployment_spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "strategy_name": "matrix-strategy",
        "account_id": ACCOUNT_ID,
        "symbols": ["AAPL"],
        "timeframe": "5m",
        "status": "PAUSED",
        "signal_config": {},
        "settings": {},
    }
    spec.update(overrides)
    return spec


def _stored_deployment(spec: dict[str, Any]) -> LiveDeploymentConfig:
    """The deployment as a stored row would rehydrate it.

    ``STORED_ROW_CONTEXT`` bypasses the model's new-deployment validators, so
    fixtures can carry settings a fresh ``LiveDeploymentConfig`` would refuse
    at construction (the daemon and re-point paths see exactly these rows).
    """
    return LiveDeploymentConfig.model_validate(dict(spec), context={STORED_ROW_CONTEXT: True})


def _seed_accounts(database) -> None:
    database.ensure_live_account(
        ACCOUNT_ID, "alpaca", broker_login="PA3T0MQAGQ51", is_demo=True
    )
    database.ensure_live_account(
        TARGET_ACCOUNT_ID, "alpaca", broker_login="PA3T0MQAGQ51", is_demo=True
    )


def _insert_stored(database, deployment: LiveDeploymentConfig) -> None:
    """Write the row directly, bypassing ``create_live_deployment``'s checks."""
    from shared.db.core import get_session, init_db
    from shared.db.live_models import LiveDeploymentModel

    init_db()
    with get_session() as session:
        session.add(LiveDeploymentModel.from_live_deployment(deployment))
        session.commit()


# ── entry points ─────────────────────────────────────────────────────────────


def _create_api(monkeypatch, spec) -> str | None:
    """POST /api/live/deployments. Returns the refusal detail, or None."""
    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_live_accounts_payload",
        lambda *args, **kwargs: [
            {
                "id": ACCOUNT_ID,
                "broker": "alpaca",
                "is_demo": True,
                "is_demo_asserted": True,
            }
        ],
    )
    client = TestClient(viewer_main_module.app)
    response = client.post(
        "/api/live/deployments",
        json={
            "strategy_name": spec["strategy_name"],
            "account_id": spec["account_id"],
            "symbols": spec["symbols"],
            "timeframe": spec["timeframe"],
            "signal_config": spec.get("signal_config") or {},
            "settings": spec.get("settings") or {},
        },
    )
    if response.status_code in (200, 201):
        return None
    detail = response.json().get("detail")
    return detail if isinstance(detail, str) else str(detail)


def _reassign_api(monkeypatch, database, spec) -> str | None:
    """PUT /api/live/deployments/{id}/account. Returns the refusal detail.

    ``database`` is unused directly: the sandbox fixture has already
    redirected the store modules, which the endpoint calls.
    """
    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    deployment = _stored_deployment(spec)
    _insert_stored(database, deployment)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )
    client = TestClient(viewer_main_module.app)
    response = client.put(
        f"/api/live/deployments/{deployment.id}/account",
        json={
            "account_id": TARGET_ACCOUNT_ID,
            "confirmation": {"confirmed_deployment_id": str(deployment.id)},
        },
    )
    if response.status_code == 200:
        return None
    detail = response.json().get("detail")
    return detail if isinstance(detail, str) else str(detail)


def _yaml_load(
    tmp_path, spec, *, env_values: dict[str, str] | None = None
) -> None:
    """parse_live_deployments_config; raises ValueError on refusal."""
    from live_runner.config_parser import parse_live_deployments_config

    config = {
        "accounts": [{"id": ACCOUNT_ID, "broker": "alpaca"}],
        "deployments": [dict(spec)],
    }
    path = tmp_path / "live-deployments.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    parse_live_deployments_config(path, env_values=env_values)


def _daemon_load(
    monkeypatch,
    deployment: LiveDeploymentConfig,
    *,
    accounts_env_values: dict[str, str] | None = None,
) -> tuple[list[str], list[str], dict[str, str]]:
    """The daemon's DB load. Returns ``(loaded_ids, error_texts, quarantine)``.

    ``quarantine`` is the ``deployment_id -> reason`` map the entry gate reads:
    an invalid stored row is QUARANTINED, never dropped - it stays in
    ``loaded_ids`` (snapshot, enforcement, adapters, exits keep working) and
    only its entries are refused, with the reason logged once per row per
    reason (G05 review B1).
    """
    from live_runner import daemon
    from live_runner.runtime import current_runtime
    monkeypatch.setattr(
        daemon,
        "list_live_accounts",
        lambda: [LiveAccountConfig(id=ACCOUNT_ID, broker="alpaca")],
    )
    monkeypatch.setattr(daemon, "list_live_deployments", lambda: [deployment])
    errors: list[str] = []

    def _error(msg, *args, **kwargs):
        errors.append(str(msg) + " " + " ".join(str(a) for a in args))

    monkeypatch.setattr(
        daemon,
        "logger",
        SimpleNamespace(
            error=_error,
            warning=lambda *a, **k: None,
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        ),
    )
    _accounts, loaded = asyncio.run(
        daemon._load_db_accounts_and_deployments(
            accounts_env_values=accounts_env_values
        )
    )
    return (
        [str(item.id) for item in loaded],
        errors,
        dict(current_runtime().deployment_entry_quarantine),
    )


def _db_create(_database, spec) -> str | None:
    """``live_runner.deployments_store.create_live_deployment`` directly - no viewer.

    The DB write helpers compose the same rule functions as
    ``validate_deployment`` but cannot import it (``shared`` must not depend
    on ``live_runner``), so this cell is what proves the two compositions
    cannot drift apart (review S2). Returns the refusal, or None.
    """

    try:
        create_live_deployment(_stored_deployment(spec))
    except ValueError as exc:
        return str(exc)
    return None


def _db_repoint(database, spec) -> str | None:
    """``live_runner.deployments_store.update_live_deployment_account`` directly - no viewer.

    Same drift guard as ``_db_create`` for the re-point write path. Returns
    the refusal, or None.
    """

    deployment = _stored_deployment(spec)
    _insert_stored(database, deployment)
    try:
        update_live_deployment_account(
            str(deployment.id), TARGET_ACCOUNT_ID
        )
    except ValueError as exc:
        return str(exc)
    return None


# ── the invalid settings ─────────────────────────────────────────────────────

#: name -> spec overrides + refusal substring. ``entries`` limits the case to
#: the entry points where it applies (re-pointing *fixes* an unknown account,
#: so that case skips ``api_reassign``).
CASES: dict[str, dict[str, Any]] = {
    "entry_gate_fraction": {
        "spec": _deployment_spec(
            settings={"max_entry_deviation_sl_fraction": 25}
        ),
        "refusal": "max_entry_deviation_sl_fraction",
    },
    "position_caps": {
        "spec": _deployment_spec(settings={"max_deployment_positions": "many"}),
        "refusal": "max_deployment_positions",
    },
    "pre_submit_cap": {
        "spec": _deployment_spec(
            settings={"pre_submit_max_notional_equity_fraction": -1}
        ),
        "refusal": "must be > 0",
    },
    "loss_breaker": {
        "spec": _deployment_spec(
            settings={"loss_breaker_daily_loss_fraction": "steep"}
        ),
        "refusal": "loss_breaker_daily_loss_fraction",
    },
    "reconciliation_interval": {
        "spec": _deployment_spec(
            settings={"broker_reconciliation_interval_seconds": "often"}
        ),
        "refusal": "broker_reconciliation_interval_seconds",
    },
    "marked_stockkit_non_discord": {
        "spec": _deployment_spec(signal_config={"stockkit_route": "nitro"}),
        "refusal": "stockkit_route",
    },
    "trailing_override_unservable": {
        "spec": _deployment_spec(
            signal_config={
                "signal_processor_config": {"trailing_mode": "supertrend_flip"}
            }
        ),
        "refusal": "supertrend_flip",
    },
    "processor_refuses_its_config": {
        "spec": _deployment_spec(
            signal_config={
                "signal_processor": "ramjet",
                "signal_processor_config": REFUSED_PROCESSOR_CONFIG,
            }
        ),
        "refusal": "'trailing_percent' is only valid with trailing_mode 'percent'",
        # #800: refused where a deployment is written, never for a stored row -
        # see test_a_stored_row_with_a_refused_processor_config_is_reported_not_quarantined.
        "entries": {
            "api_create",
            "api_reassign",
            "yaml_load",
            "db_create",
            "db_repoint",
        },
    },
    "processor_config_is_no_mapping": {
        "spec": _deployment_spec(
            signal_config={
                "signal_processor": "ramjet",
                "signal_processor_config": ["trailing_mode"],
            }
        ),
        "refusal": "signal_processor_config must be a mapping",
        "entries": {
            "api_create",
            "api_reassign",
            "yaml_load",
            "db_create",
            "db_repoint",
        },
    },
    "mistyped_limit": {
        "spec": _deployment_spec(settings={"loss_breaker_max_drawdown_prct": 0.1}),
        "refusal": "did you mean 'loss_breaker_max_drawdown_fraction'",
    },
    "empty_symbols": {
        "spec": _deployment_spec(symbols=[]),
        "refusal": "symbol",
    },
    "blank_timeframe": {
        "spec": _deployment_spec(timeframe="   "),
        "refusal": "no timeframe",
    },
    "unknown_account": {
        "spec": _deployment_spec(account_id="acc-does-not-exist"),
        "refusal": "Unknown live account",
        # Re-pointing *fixes* an unknown account by moving the row onto a
        # known target, so the case does not apply to either re-point entry
        # point.
        "entries": {"api_create", "yaml_load", "daemon_load", "db_create"},
    },
}

_ENTRY_POINTS = (
    "api_create",
    "api_reassign",
    "yaml_load",
    "daemon_load",
    "db_create",
    "db_repoint",
)


def _cases() -> list[pytest.param]:
    params = []
    for case_name, case in CASES.items():
        entries = case.get("entries", set(_ENTRY_POINTS))
        for entry_point in _ENTRY_POINTS:
            if entry_point not in entries:
                continue
            params.append(
                pytest.param(
                    case_name,
                    entry_point,
                    case,
                    id=f"{case_name}__{entry_point}",
                )
            )
    return params


@pytest.mark.parametrize("case_name,entry_point,case", _cases())
def test_invalid_deployment_refused_at_every_entry_point(
    case_name, entry_point, case, monkeypatch, tmp_path, isolated_db_sandbox
) -> None:
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    spec = case["spec"]
    refusal = case["refusal"]

    if entry_point == "api_create":
        detail = _create_api(monkeypatch, spec)
        assert detail is not None, f"{case_name}: create API accepted the deployment"
        assert refusal in detail, f"{case_name}: refusal '{detail}' lacks '{refusal}'"
        return

    if entry_point == "api_reassign":
        detail = _reassign_api(monkeypatch, database, spec)
        assert detail is not None, f"{case_name}: re-point API accepted the deployment"
        assert refusal in detail, f"{case_name}: refusal '{detail}' lacks '{refusal}'"
        return

    if entry_point == "db_create":
        detail = _db_create(database, spec)
        assert detail is not None, f"{case_name}: db create accepted the deployment"
        assert refusal in detail, f"{case_name}: refusal '{detail}' lacks '{refusal}'"
        return

    if entry_point == "db_repoint":
        detail = _db_repoint(database, spec)
        assert detail is not None, f"{case_name}: db re-point accepted the deployment"
        assert refusal in detail, f"{case_name}: refusal '{detail}' lacks '{refusal}'"
        return

    if entry_point == "yaml_load":
        with pytest.raises(ValueError) as excinfo:
            _yaml_load(tmp_path, spec)
        assert refusal in str(excinfo.value), (
            f"{case_name}: refusal '{excinfo.value}' lacks '{refusal}'"
        )
        return

    # daemon_load: quarantine, not drop - the row stays managed and only its
    # entries are refused, with the validation reason in the quarantine map
    # and in the once-per-row-per-reason ERROR alert.
    deployment = _stored_deployment(spec)
    loaded_ids, errors, quarantine = _daemon_load(monkeypatch, deployment)
    assert str(deployment.id) in loaded_ids, (
        f"{case_name}: daemon dropped an invalid deployment instead of quarantining it"
    )
    assert refusal in quarantine.get(str(deployment.id), ""), (
        f"{case_name}: quarantine reason {quarantine} lacks '{refusal}'"
    )
    assert errors, f"{case_name}: daemon quarantined the deployment silently"
    assert any(refusal in text for text in errors), (
        f"{case_name}: daemon errors {errors} lack '{refusal}'"
    )


def test_valid_deployment_accepted_at_every_entry_point(
    monkeypatch, tmp_path, isolated_db_sandbox
) -> None:
    """Control: the same valid deployment passes all four entry points."""
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    spec = _deployment_spec()

    assert _create_api(monkeypatch, spec) is None
    assert _reassign_api(monkeypatch, database, spec) is None
    assert _db_create(database, spec) is None
    assert _db_repoint(database, spec) is None
    _yaml_load(tmp_path, spec)

    deployment = _stored_deployment(spec)
    loaded_ids, errors, quarantine = _daemon_load(monkeypatch, deployment)
    assert str(deployment.id) in loaded_ids
    assert errors == []
    assert quarantine == {}


def test_a_stored_row_keeps_trading_with_its_notes(monkeypatch) -> None:
    """#862: the notes stored rows really carry must not cost them their entries."""
    deployment = _stored_deployment(
        _deployment_spec(
            settings={
                "max_positions": 2,
                "paper_soak": True,
                "broker_reconciliation_entries_halted": {"by": "broker_reconciliation"},
                "auto_selected_for": "ctrader_top5",
                "source_backtest_id": "bt",
                "selection_metrics": {"psr": 0.9},
            }
        )
    )

    _loaded, errors, quarantine = _daemon_load(monkeypatch, deployment)

    assert errors == []
    assert quarantine == {}


def test_quarantine_clears_and_alert_dedups_across_daemon_loads(
    monkeypatch, isolated_db_sandbox
) -> None:
    """Quarantine state is per-runtime and must behave across loads: the same
    row keeps its quarantine without a repeat alert, and a fixed row lifts it
    on the next load (mutate GAPS on the loader's clear/update and the alert
    dedup)."""
    from live_runner.runtime import current_runtime

    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    invalid = _stored_deployment(
        _deployment_spec(settings={"max_entry_deviation_sl_fraction": 25})
    )

    loaded_ids, errors, quarantine = _daemon_load(monkeypatch, invalid)
    assert str(invalid.id) in loaded_ids
    assert str(invalid.id) in quarantine
    assert sum("quarantined" in text for text in errors) == 1

    # Same row, same reason on the next load: still quarantined, no re-alert.
    _loaded_ids, errors_again, quarantine_again = _daemon_load(monkeypatch, invalid)
    assert str(invalid.id) in quarantine_again
    assert not any("quarantined" in text for text in errors_again)

    # Fixed row: the next load lifts the quarantine entirely.
    valid = _stored_deployment(_deployment_spec())
    _loaded_ids, _errors, quarantine_fixed = _daemon_load(monkeypatch, valid)
    assert quarantine_fixed == {}
    assert current_runtime().deployment_entry_quarantine == {}


# ── #800: a processor config the processor refuses, on a stored row ───────────


def _refused_config_spec(**overrides: Any) -> dict[str, Any]:
    return _deployment_spec(
        signal_config={
            "signal_processor": "ramjet",
            "signal_processor_config": dict(REFUSED_PROCESSOR_CONFIG),
        },
        **overrides,
    )


def _stored_load_warnings(
    monkeypatch, caplog, *deployments: LiveDeploymentConfig
) -> tuple[dict[str, str], list[Any]]:
    """One daemon load tick: the quarantine map and the #800 log records."""
    from live_runner import daemon
    from live_runner.runtime import current_runtime

    monkeypatch.setattr(
        daemon,
        "list_live_accounts",
        lambda: [LiveAccountConfig(id=ACCOUNT_ID, broker="alpaca")],
    )
    monkeypatch.setattr(daemon, "list_live_deployments", lambda: list(deployments))
    caplog.clear()
    _accounts, loaded = asyncio.run(daemon._load_db_accounts_and_deployments())
    assert [item.id for item in loaded] == [item.id for item in deployments]
    return dict(current_runtime().deployment_entry_quarantine), [
        record
        for record in caplog.records
        if "signal processor config" in record.getMessage()
    ]


def test_a_config_the_processor_accepts_passes_every_entry_point(
    monkeypatch, tmp_path, isolated_db_sandbox, caplog
) -> None:
    """Control for the refusal: an explicit, complete override passes."""
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    spec = _deployment_spec(
        signal_config={
            "signal_processor": "ramjet",
            "signal_processor_config": {
                "trailing_mode": "percent",
                "trailing_percent": 0.02,
            },
        }
    )

    assert _create_api(monkeypatch, spec) is None
    assert _reassign_api(monkeypatch, database, spec) is None
    assert _db_create(database, spec) is None
    assert _db_repoint(database, spec) is None
    _yaml_load(tmp_path, spec)
    quarantine, warnings = _stored_load_warnings(
        monkeypatch, caplog, _stored_deployment(spec)
    )
    assert quarantine == {}
    assert warnings == []


def test_a_stored_row_with_a_refused_processor_config_is_reported_not_quarantined(
    monkeypatch, isolated_db_sandbox, caplog
) -> None:
    """#800: no live order code reads the override, so a stored row is never
    quarantined for it - it is logged once, not once per sync tick. The text
    must not promise that the row trades: the internal runner skips every
    deployment with a signal processor."""
    active = _stored_deployment(_refused_config_spec(status="ACTIVE"))

    quarantine, warnings = _stored_load_warnings(monkeypatch, caplog, active)
    assert quarantine == {}
    assert [record.levelname for record in warnings] == ["WARNING"]
    assert "trailing_percent" in warnings[0].getMessage()
    assert "keeps trading" not in warnings[0].getMessage()
    assert warnings[0].data["deployment_id"] == str(active.id)

    quarantine, warnings = _stored_load_warnings(monkeypatch, caplog, active)
    assert quarantine == {}
    assert warnings == []

    # A second row is reported on its own; the first one stays quiet.
    other = _stored_deployment(_refused_config_spec(status="ACTIVE"))
    _quarantine, warnings = _stored_load_warnings(monkeypatch, caplog, active, other)
    assert [record.data["deployment_id"] for record in warnings] == [str(other.id)]


def test_an_unexpected_error_in_the_stored_config_check_does_not_stop_the_load(
    monkeypatch, isolated_db_sandbox, caplog
) -> None:
    """The check only reports, so a defect in it must cost neither the sync
    tick nor the row its entries."""
    from live_runner import daemon

    def _boom(*args, **kwargs):
        raise RuntimeError("check exploded")

    monkeypatch.setattr(daemon, "validate_signal_processor_config", _boom)
    quarantine, warnings = _stored_load_warnings(
        monkeypatch, caplog, _stored_deployment(_refused_config_spec(status="ACTIVE"))
    )
    assert quarantine == {}
    assert len(warnings) == 1
    assert "check exploded" in warnings[0].getMessage()


def test_a_stored_row_with_a_refused_processor_config_can_be_paused_and_resumed(
    monkeypatch, isolated_db_sandbox
) -> None:
    """#800: a status change does not touch the processor config, so it must not
    be refused for it - resuming runs the full deployment validator."""
    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    deployment = _stored_deployment(
        _refused_config_spec(
            status="ACTIVE",
            strategy_name="example_sma",
            settings={"internal_runner_enabled": True},
        )
    )
    _insert_stored(database, deployment)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )
    client = TestClient(viewer_main_module.app)
    for status in ("PAUSED", "ACTIVE"):
        response = client.put(
            f"/api/live/deployments/{deployment.id}/status",
            json={
                "status": status,
                "confirmation": {"confirmed_deployment_id": str(deployment.id)},
            },
        )
        assert response.status_code == 200, response.text
        assert database.get_live_deployment(str(deployment.id)).status == status


# ── mutation coverage: env threading, daemon resilience, DB write path ────────


def test_accounts_env_values_reach_the_validator_at_every_entry_point(
    monkeypatch, tmp_path, isolated_db_sandbox
) -> None:
    """A malformed breaker value that only exists in the accounts env must be
    refused at every entry point - proving each call site threads its env
    mapping into ``validate_deployment`` instead of silently validating
    against defaults."""
    import live_runner.loss_breaker as loss_breaker_module

    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    env = {"LOSS_BREAKER_DAILY_LOSS_FRACTION": "steep"}
    # Deterministic fallback: if a call site drops the env argument the
    # validator re-reads the accounts env itself - pin that read to empty so
    # the mutant accepts the deployment instead of leaking the real file.
    monkeypatch.setattr(loss_breaker_module, "_accounts_env_values", lambda: {})
    spec = _deployment_spec()


    monkeypatch.setattr(
        viewer.routers.live, "_accounts_env_values_for_validation", lambda: dict(env)
    )
    detail = _create_api(monkeypatch, spec)
    assert detail is not None
    assert "LOSS_BREAKER_DAILY_LOSS_FRACTION" in detail

    detail = _reassign_api(monkeypatch, database, spec)
    assert detail is not None
    assert "LOSS_BREAKER_DAILY_LOSS_FRACTION" in detail

    with pytest.raises(ValueError, match="LOSS_BREAKER_DAILY_LOSS_FRACTION"):
        _yaml_load(tmp_path, spec, env_values=env)

    deployment = _stored_deployment(spec)
    loaded_ids, errors, quarantine = _daemon_load(
        monkeypatch, deployment, accounts_env_values=env
    )
    assert str(deployment.id) in loaded_ids
    assert "LOSS_BREAKER_DAILY_LOSS_FRACTION" in quarantine.get(
        str(deployment.id), ""
    )
    assert any("LOSS_BREAKER_DAILY_LOSS_FRACTION" in text for text in errors)

    # The DB write paths read the same accounts env through
    # ``live_runner.deployments_store._stockkit_route_env`` - pin it to the malformed map
    # so a dropped env argument accepts the deployment instead of leaking
    # the real file.

    monkeypatch.setattr(
        "live_runner.deployments_store._stockkit_route_env", lambda: dict(env)
    )
    db_refusal = _db_create(database, spec)
    assert db_refusal is not None
    assert "LOSS_BREAKER_DAILY_LOSS_FRACTION" in db_refusal
    db_refusal = _db_repoint(database, spec)
    assert db_refusal is not None
    assert "LOSS_BREAKER_DAILY_LOSS_FRACTION" in db_refusal


def test_daemon_quarantines_deployment_when_validator_raises_unexpectedly(
    monkeypatch, isolated_db_sandbox
) -> None:
    """``validate_deployment`` failing with a non-ValueError must quarantine
    the row - not crash the whole deployment sync, and not drop it either:
    the row stays managed and only its entries are refused. The reason and
    the ERROR log mark it as an internal error, not a refused rule, so the
    operator does not go edit deployment data that was never the fault."""
    from live_runner import daemon

    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    deployment = _stored_deployment(_deployment_spec())

    def _boom(*args, **kwargs):
        raise RuntimeError("processor factory exploded")

    monkeypatch.setattr(daemon, "validate_deployment", _boom)
    loaded_ids, errors, quarantine = _daemon_load(monkeypatch, deployment)
    assert str(deployment.id) in loaded_ids
    reason = quarantine.get(str(deployment.id), "")
    assert "internal validation error" in reason
    assert "RuntimeError" in reason
    assert "processor factory exploded" in reason
    assert any("unexpected error" in text for text in errors)


def test_daemon_loads_retired_discord_row_past_the_full_validator(
    monkeypatch, isolated_db_sandbox
) -> None:
    """Retired ``discord`` rows keep the legacy trailing check only: settings
    that postdate them (here an invalid entry-gate fraction) must not keep a
    recognised retired row out of the load."""
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    deployment = _stored_deployment(
        _deployment_spec(
            signal_source="discord",
            settings={"max_entry_deviation_sl_fraction": 25},
        )
    )
    loaded_ids, errors, quarantine = _daemon_load(monkeypatch, deployment)
    assert str(deployment.id) in loaded_ids
    assert str(deployment.id) not in quarantine
    assert not any("max_entry_deviation_sl_fraction" in text for text in errors)


def test_repoint_resolves_env_scoped_limits_against_the_target_account(
    monkeypatch, isolated_db_sandbox
) -> None:
    """On a re-point ``deployment.account_id`` is still the *source* account,
    but the env-scoped loss-breaker limits that will govern the deployment
    afterwards are the target's. A malformed value under the target's env key
    must refuse the re-point; one under the source's must not."""
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )

    target_key = "LOSS_BREAKER_ACC_MATRIX_TARGET_DAILY_LOSS_FRACTION"
    source_key = "LOSS_BREAKER_ACC_MATRIX_DAILY_LOSS_FRACTION"

    # Target env malformed -> refused at the API and at the DB write.
    monkeypatch.setattr(
        viewer.routers.live,
        "_accounts_env_values_for_validation",
        lambda: {target_key: "steep"},
    )
    monkeypatch.setattr(
        "live_runner.deployments_store._stockkit_route_env", lambda: {target_key: "steep"}
    )
    spec = _deployment_spec()
    detail = _reassign_api(monkeypatch, database, spec)
    assert detail is not None
    assert target_key in detail

    deployment = _stored_deployment(_deployment_spec())
    _insert_stored(database, deployment)
    with pytest.raises(ValueError, match=target_key):
        database.update_live_deployment_account(
            str(deployment.id), TARGET_ACCOUNT_ID
        )

    # Source env malformed, target clean -> the re-point is allowed.
    monkeypatch.setattr(
        viewer.routers.live,
        "_accounts_env_values_for_validation",
        lambda: {source_key: "steep"},
    )
    monkeypatch.setattr(
        "live_runner.deployments_store._stockkit_route_env", lambda: {source_key: "steep"}
    )
    detail = _reassign_api(monkeypatch, database, spec)
    assert detail is None

    deployment = _stored_deployment(_deployment_spec())
    _insert_stored(database, deployment)
    updated = database.update_live_deployment_account(
        str(deployment.id), TARGET_ACCOUNT_ID
    )
    assert updated is not None
    assert updated.account_id == TARGET_ACCOUNT_ID


def test_repoint_fully_validates_retired_discord_rows(
    monkeypatch, isolated_db_sandbox
) -> None:
    """The daemon load bypasses retired ``discord`` rows, but re-pointing is a
    deployment *write*: the full validator runs, so a discord row carrying
    settings that postdate it is refused rather than silently moved."""
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)
    spec = _deployment_spec(
        signal_source="discord",
        settings={"max_entry_deviation_sl_fraction": 25},
    )
    detail = _reassign_api(monkeypatch, database, spec)
    assert detail is not None
    assert "max_entry_deviation_sl_fraction" in detail


def test_db_write_path_repeats_the_deployment_rules(isolated_db_sandbox) -> None:
    """``create_live_deployment`` runs the same rule functions
    ``validate_deployment`` composes - ``shared`` cannot import
    ``live_runner``, so the DB layer keeps its own copy of the calls. These
    pin that copy: a malformed loss-breaker setting and a StockKit-marked
    non-Discord route are refused at the write, before the row exists."""
    database, _engine, _data_dir = isolated_db_sandbox
    _seed_accounts(database)

    bad_breaker = _stored_deployment(
        _deployment_spec(settings={"loss_breaker_daily_loss_fraction": "steep"})
    )
    with pytest.raises(ValueError, match="loss_breaker_daily_loss_fraction"):
        database.create_live_deployment(bad_breaker)

    bad_gate = _stored_deployment(
        _deployment_spec(settings={"max_entry_deviation_sl_fraction": 25})
    )
    with pytest.raises(ValueError, match="max_entry_deviation_sl_fraction"):
        database.create_live_deployment(bad_gate)

    marked_route = _stored_deployment(
        _deployment_spec(signal_config={"stockkit_route": "nitro"})
    )
    with pytest.raises(ValueError, match="stockkit_route"):
        database.create_live_deployment(marked_route)

    no_symbols = _stored_deployment(_deployment_spec(symbols=[]))
    with pytest.raises(ValueError, match="symbol"):
        database.create_live_deployment(no_symbols)

    no_timeframe = _stored_deployment(_deployment_spec(timeframe="   "))
    with pytest.raises(ValueError, match="timeframe"):
        database.create_live_deployment(no_timeframe)


def test_resolve_signal_source_columns() -> None:
    """The single normaliser behind both signal-source columns: unrecognised
    values collapse to ``internal`` on reads, never raise on stored rows."""
    from shared.deployment_source import resolve_signal_source_columns

    # Recognised pairs pass through.
    assert resolve_signal_source_columns("internal", "internal") == (
        "internal",
        "internal",
    )
    assert resolve_signal_source_columns("discord", "discord") == (
        "discord",
        "discord",
    )
    # An internal type with an explicit discord name is promoted: the name is
    # the operator's choice and keeps the row recognised as retired.
    assert resolve_signal_source_columns("discord", "internal") == (
        "discord",
        "discord",
    )
    # An unrecognised type falls back to a recognised name...
    assert resolve_signal_source_columns("discord", "carrier pigeon") == (
        "discord",
        "discord",
    )
    # ...and to internal when the name is unrecognised too - never to discord,
    # which would retire a live deployment.
    assert resolve_signal_source_columns("webhook", "carrier pigeon") == (
        "internal",
        "internal",
    )
    # An unrecognised name falls back to the reconciled type.
    assert resolve_signal_source_columns("webhook", "discord") == (
        "discord",
        "discord",
    )
    # ``live_smoke`` persists ``signal_source='smoke'`` rows with an internal
    # type (the smoke backfill in shared/database.py): the out-of-vocabulary
    # name must collapse to the declared type - never raise, never retire.
    assert resolve_signal_source_columns("smoke", "internal") == (
        "internal",
        "internal",
    )
    # Empty and non-string input collapse the same way.
    assert resolve_signal_source_columns(None, None) == ("internal", "internal")
    assert resolve_signal_source_columns("DISCORD", "Internal") == (
        "discord",
        "discord",
    )


def _assert_resume_is_refused(
    monkeypatch, database, settings: dict[str, Any], reason: str
) -> None:
    """Resume a stored paused deployment: 400 naming ``reason``, the broker is
    never asked, the row stays PAUSED and the refusal is audited."""
    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module
    from live_runner.control_state import list_live_control_audit
    from live_runner.deployments_store import get_live_deployment

    _seed_accounts(database)
    deployment = _stored_deployment(
        _deployment_spec(strategy_name="example_sma", status="PAUSED", settings=settings)
    )
    _insert_stored(database, deployment)
    deployment_id = str(deployment.id)
    broker_calls: list[str] = []

    async def _verified(account_id: str) -> bool:
        broker_calls.append(account_id)
        return True

    monkeypatch.setattr(
        viewer.routers.live, "_reverify_account_against_broker", _verified
    )
    response = TestClient(viewer_main_module.app).put(
        f"/api/live/deployments/{deployment_id}/status",
        json={
            "status": "ACTIVE",
            "confirmation": {"confirmed_deployment_id": deployment_id},
        },
    )

    assert response.status_code == 400, response.text
    assert reason in response.json()["detail"]
    assert broker_calls == []
    stored = get_live_deployment(deployment_id)
    assert stored is not None
    assert stored.status == "PAUSED"
    [entry] = [
        item
        for item in list_live_control_audit()
        if item.get("target_id") == deployment_id and not item.get("succeeded")
    ]
    assert reason in entry["detail"]["reason"]


def test_resuming_an_invalid_stored_deployment_is_refused(
    monkeypatch, isolated_db_sandbox
) -> None:
    """Arming a stored row runs the same validator as create/re-point: a row
    holding settings create refuses cannot be armed through resume either."""
    _assert_resume_is_refused(
        monkeypatch,
        isolated_db_sandbox[0],
        {"internal_runner_enabled": True, "max_entry_deviation_sl_fraction": 25},
        "max_entry_deviation_sl_fraction",
    )


def test_resuming_reads_the_breaker_limits_of_the_accounts_env(
    monkeypatch, isolated_db_sandbox
) -> None:
    """Resume must hand the accounts env to the validator like every other
    entry point: a malformed breaker limit there refuses the resume."""
    import live_runner.loss_breaker as loss_breaker_module

    # Without the env argument the validator reads the accounts env itself; pin
    # that read to empty so a dropped argument cannot pass this test.
    monkeypatch.setattr(loss_breaker_module, "_accounts_env_values", lambda: {})
    monkeypatch.setattr(
        viewer.routers.live,
        "_accounts_env_values_for_validation",
        lambda: {"LOSS_BREAKER_DAILY_LOSS_FRACTION": "steep"},
    )
    _assert_resume_is_refused(
        monkeypatch,
        isolated_db_sandbox[0],
        {"internal_runner_enabled": True},
        "LOSS_BREAKER_DAILY_LOSS_FRACTION",
    )
