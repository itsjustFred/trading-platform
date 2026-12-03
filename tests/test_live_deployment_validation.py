"""G05: one deployment-validation entry point, proven by a rule x entry-point matrix.

Every invalid deployment setting must be refused the same way no matter where
the deployment comes from: the create API, the account re-point API, the YAML
config load and the daemon's DB load. Before G05 each entry point enforced a
different subset - e.g. re-pointing ran only the trailing check, never the
StockKit route check - so the cells main accepted were ``xfail(strict)`` in
this test-first commit; the fix commit removes the marks.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from shared.models import STORED_ROW_CONTEXT, LiveAccountConfig, LiveDeploymentConfig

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
    from shared.database import LiveDeploymentModel, get_session, init_db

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
        viewer_main_module,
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
    redirected ``shared.database``, which the endpoint calls.
    """
    from fastapi.testclient import TestClient

    import viewer.main as viewer_main_module

    deployment = _stored_deployment(spec)
    _insert_stored(database, deployment)

    async def _verified(_account_id: str) -> bool:
        return True

    monkeypatch.setattr(
        viewer_main_module, "_reverify_account_against_broker", _verified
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


def _yaml_load(tmp_path, spec) -> None:
    """parse_live_deployments_config; raises ValueError on refusal."""
    from live_runner.config_parser import parse_live_deployments_config

    config = {
        "accounts": [{"id": ACCOUNT_ID, "broker": "alpaca"}],
        "deployments": [dict(spec)],
    }
    path = tmp_path / "live-deployments.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    parse_live_deployments_config(path)


def _daemon_load(monkeypatch, deployment: LiveDeploymentConfig) -> tuple[list[str], list[str]]:
    """The daemon's DB load. Returns ``(loaded_ids, error_texts)``."""
    from live_runner import daemon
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
    _accounts, loaded = asyncio.run(daemon._load_db_accounts_and_deployments())
    return [str(item.id) for item in loaded], errors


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
        # known target, so the case does not apply to that entry point.
        "entries": {"api_create", "yaml_load", "daemon_load"},
    },
}

_ENTRY_POINTS = ("api_create", "api_reassign", "yaml_load", "daemon_load")


def _xfail_cells() -> set[tuple[str, str]]:
    """(case, entry point) pairs ``origin/main`` accepts - the gaps G05 closes.

    Verified by running this file against a detached ``origin/main`` worktree:
    exactly these 25 cells failed there (11 cells already refused, 25 xfailed).
    """
    return {
        # Re-point ran only the trailing check: every settings rule, the
        # StockKit route and the intrinsic field checks were skipped.
        ("entry_gate_fraction", "api_reassign"),
        ("pre_submit_cap", "api_reassign"),
        ("loss_breaker", "api_reassign"),
        ("reconciliation_interval", "api_reassign"),
        ("marked_stockkit_non_discord", "api_reassign"),
        ("empty_symbols", "api_reassign"),
        ("blank_timeframe", "api_reassign"),
        # The YAML load warned on an unknown account and checked nothing else.
        ("entry_gate_fraction", "yaml_load"),
        ("pre_submit_cap", "yaml_load"),
        ("loss_breaker", "yaml_load"),
        ("reconciliation_interval", "yaml_load"),
        ("marked_stockkit_non_discord", "yaml_load"),
        ("empty_symbols", "yaml_load"),
        ("blank_timeframe", "yaml_load"),
        ("unknown_account", "yaml_load"),
        # The daemon load logged trailing-mode errors but kept the row, and
        # never ran any other rule.
        ("entry_gate_fraction", "daemon_load"),
        ("pre_submit_cap", "daemon_load"),
        ("loss_breaker", "daemon_load"),
        ("reconciliation_interval", "daemon_load"),
        ("marked_stockkit_non_discord", "daemon_load"),
        ("trailing_override_unservable", "daemon_load"),
        ("empty_symbols", "daemon_load"),
        ("blank_timeframe", "daemon_load"),
        ("unknown_account", "daemon_load"),
        # Create refused everything except a blank timeframe.
        ("blank_timeframe", "api_create"),
    }


def _cases() -> list[pytest.param]:
    xfail = _xfail_cells()
    params = []
    for case_name, case in CASES.items():
        entries = case.get("entries", set(_ENTRY_POINTS))
        for entry_point in _ENTRY_POINTS:
            if entry_point not in entries:
                continue
            mark = (
                pytest.mark.xfail(
                    strict=True,
                    reason=f"G05 gap: {entry_point} did not refuse '{case_name}' on main",
                )
                if (case_name, entry_point) in xfail
                else None
            )
            params.append(
                pytest.param(
                    case_name,
                    entry_point,
                    case,
                    marks=[mark] if mark is not None else [],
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

    if entry_point == "yaml_load":
        with pytest.raises(ValueError) as excinfo:
            _yaml_load(tmp_path, spec)
        assert refusal in str(excinfo.value), (
            f"{case_name}: refusal '{excinfo.value}' lacks '{refusal}'"
        )
        return

    # daemon_load
    deployment = _stored_deployment(spec)
    loaded_ids, errors = _daemon_load(monkeypatch, deployment)
    assert str(deployment.id) not in loaded_ids, (
        f"{case_name}: daemon loaded an invalid deployment"
    )
    assert errors, f"{case_name}: daemon skipped the deployment silently"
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
    _yaml_load(tmp_path, spec)

    deployment = _stored_deployment(spec)
    loaded_ids, errors = _daemon_load(monkeypatch, deployment)
    assert str(deployment.id) in loaded_ids
    assert errors == []
