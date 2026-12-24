"""#755: a deployment's ``settings`` may only hold keys a live reader knows.

A mistyped limit (``loss_breaker_max_drawdown_prct``) used to be stored without a
word; the deployment went ACTIVE and traded without the limit its operator had
confirmed.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any

import pytest

from live_runner.deployment_settings import (
    KNOWN_DEPLOYMENT_SETTINGS_KEYS,
    STORED_NOTE_SETTINGS_KEYS,
    refuse_unknown_deployment_settings,
    refuse_unknown_stored_deployment_settings,
)
from shared.models import LiveDeploymentConfig


class _RecordingSettings(dict):
    """A settings dict that remembers every key a reader asked for."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.asked: set[str] = set()

    def get(self, key: Any, default: Any = None) -> Any:
        self.asked.add(key)
        return super().get(key, default)

    def __getitem__(self, key: Any) -> Any:
        self.asked.add(key)
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        self.asked.add(str(key))
        return super().__contains__(key)


def test_a_mistyped_risk_key_is_refused_and_names_the_likely_key():
    with pytest.raises(ValueError) as refusal:
        refuse_unknown_deployment_settings({"loss_breaker_max_drawdown_prct": 0.1})

    message = str(refusal.value)
    assert "loss_breaker_max_drawdown_prct" in message
    assert "loss_breaker_max_drawdown_fraction" in message


def test_every_unknown_key_is_named():
    with pytest.raises(ValueError) as refusal:
        refuse_unknown_deployment_settings({"zzz": 1, "max_positions": 2, "aaa": 1})

    message = str(refusal.value)
    assert message.index("'aaa'") < message.index("'zzz'")
    assert "'max_positions'" not in message


@pytest.mark.parametrize("settings", [None, {}, dict.fromkeys(KNOWN_DEPLOYMENT_SETTINGS_KEYS, 1)])
def test_known_and_empty_settings_pass(settings):
    refuse_unknown_deployment_settings(settings)


def test_every_key_the_validators_read_is_known():
    # Runs the real readers, so a limit added to one of them without being
    # registered fails here instead of being refused on a live deployment.
    from live_runner.broker_reconciliation import (
        reconciliation_config_for_deployment,
        validate_broker_reconciliation_settings,
    )
    from live_runner.loss_breaker import deployment_loss_breaker_limits
    from live_runner.pre_submit_caps import validate_pre_submit_cap_settings
    from risk.config import RiskConfig
    from risk.live import deployment_position_limits, entry_gate_settings

    # Not empty: the readers replace a falsy mapping with a plain ``{}``.
    settings = _RecordingSettings(max_positions=2)
    deployment = LiveDeploymentConfig(
        strategy_name="s", account_id="a", symbols=["EURUSD"], timeframe="1h"
    )
    object.__setattr__(deployment, "settings", settings)

    RiskConfig.from_settings(settings)
    entry_gate_settings(settings)
    deployment_position_limits(settings)
    validate_broker_reconciliation_settings(settings)
    reconciliation_config_for_deployment(deployment)
    validate_pre_submit_cap_settings(settings)
    deployment_loss_breaker_limits(deployment, env_values={})

    # Vacuity guard: the recorder really saw each family of settings.
    assert {
        "max_risk_per_trade",
        "max_entry_quote_age_seconds",
        "max_deployment_positions",
        "broker_reconciliation_enabled",
        "loss_breaker_enabled",
    } <= settings.asked
    assert settings.asked - KNOWN_DEPLOYMENT_SETTINGS_KEYS == set()


def test_keys_read_by_the_runner_and_the_model_are_known():
    from live_runner.internal_strategy_runner import (
        INTERNAL_RUNNER_ENABLED_KEY,
        MAX_OPEN_PER_SYMBOL_KEY,
    )
    from live_runner.pre_submit_caps import _CAP_KEYS, _SYMBOL_CAPS_KEY

    assert {
        INTERNAL_RUNNER_ENABLED_KEY,
        MAX_OPEN_PER_SYMBOL_KEY,
        *_CAP_KEYS,
        _SYMBOL_CAPS_KEY,
        "allow_short",
        "signal_processor",
    } <= KNOWN_DEPLOYMENT_SETTINGS_KEYS


def test_the_daemon_written_halt_marker_cannot_be_set_by_a_caller():
    from live_runner.deployments_store import ENTRIES_HALT_SETTINGS_KEY

    with pytest.raises(ValueError, match=ENTRIES_HALT_SETTINGS_KEY):
        refuse_unknown_deployment_settings({ENTRIES_HALT_SETTINGS_KEY: {"halted": False}})


def test_a_note_passes_only_for_a_stored_row():
    for key in STORED_NOTE_SETTINGS_KEYS:
        refuse_unknown_stored_deployment_settings({key: 1, "max_positions": 2})
        with pytest.raises(ValueError, match=key):
            refuse_unknown_deployment_settings({key: 1})


def test_no_note_is_a_setting_a_reader_looks_at():
    assert not STORED_NOTE_SETTINGS_KEYS & KNOWN_DEPLOYMENT_SETTINGS_KEYS


def test_every_setting_of_the_ctrader_plan_is_allowed_when_stored():
    from live_runner import ctrader_deployment

    source = inspect.getsource(ctrader_deployment.build_ctrader_deployment_plan)
    settings = next(
        keyword.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "settings"
    )
    assert isinstance(settings, ast.Dict)
    keys = {ast.literal_eval(key) for key in settings.keys if key is not None}

    assert keys
    refuse_unknown_stored_deployment_settings(dict.fromkeys(keys, 1))


def test_the_create_endpoint_refuses_a_mistyped_key_and_stores_nothing(monkeypatch, isolated_db):
    from fastapi.testclient import TestClient

    import viewer.http_helpers
    import viewer.main as viewer_main_module
    import viewer.routers.live

    account_id = "59d94c55-f6d3-4c38-ba4d-ec1e22abdbcf"
    stored: list[LiveDeploymentConfig] = []
    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_live_accounts_payload",
        lambda *args, **kwargs: [
            {"id": account_id, "broker": "alpaca", "is_demo": True, "is_demo_asserted": True}
        ],
    )
    monkeypatch.setattr(
        viewer.routers.live,
        "_ensure_live_account_for_deployment",
        lambda _account_id: {"id": _account_id, "broker": "alpaca", "name": "Paper"},
    )

    def store(deployment: LiveDeploymentConfig) -> LiveDeploymentConfig:
        stored.append(deployment)
        return deployment

    monkeypatch.setattr(viewer.routers.live, "create_live_deployment", store)
    client = TestClient(viewer_main_module.app)

    def create(settings: dict[str, Any]):
        return client.post(
            "/api/live/deployments",
            json={
                "strategy_name": "example_sma",
                "account_id": account_id,
                "symbols": ["AAPL"],
                "timeframe": "1h",
                "signal_source_type": "internal",
                "settings": settings,
            },
        )

    refused = create({"max_positions": 2, "loss_breaker_max_drawdown_prct": 0.1})
    assert refused.status_code == 400
    assert "loss_breaker_max_drawdown_prct" in refused.json()["detail"]
    assert stored == []

    accepted = create({"max_positions": 2, "loss_breaker_max_drawdown_fraction": 0.1})
    assert accepted.status_code == 201, accepted.text
    assert len(stored) == 1
