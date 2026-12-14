"""``POST /api/backtests/run`` accepts a ``rules`` set (#431).

The field is the same ``runner.engines.rules.BacktestRuleSet`` the CLI
``--rules`` flag and the job spec's ``rules`` section validate against, so an
unknown rule or field is a 422 and never a silently rule-free run. An empty
``{}`` is the rule-free run, as everywhere else.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

import viewer.http_helpers
from runner.engines.rules import BacktestRuleSet

_PAYLOAD = {"strategy": "demo_strategy.py", "symbols": ["AAPL"], "timeframe": "1d"}


def _request(**extra):
    return viewer.http_helpers.BacktestRunRequest.model_validate({**_PAYLOAD, **extra})


def test_backtest_run_request_accepts_a_rule_set():
    request = _request(rules={"broker_volume": {"mode": "refuse"}, "loss_breaker": {}})
    assert isinstance(request.rules, BacktestRuleSet)
    assert request.rules.broker_volume is not None
    assert request.rules.broker_volume.mode == "refuse"
    assert request.rules.loss_breaker is not None


@pytest.mark.parametrize("rules", [None, {}])
def test_backtest_run_request_without_a_configured_rule_is_rule_free(rules):
    assert _request(rules=rules).rules is None
    assert _request().rules is None


@pytest.mark.parametrize(
    "rules",
    [
        {"prop_firm": {}},
        {"broker_volume": {"mode": "refuse", "typo": 1}},
        {"broker_volume": {"mode": "upsize"}},
        {"loss_breaker": {"daily_loss_fraction": 2.0}},
        "refuse",
        ["broker_volume"],
    ],
)
def test_backtest_run_request_refuses_an_invalid_rule_set(rules):
    with pytest.raises(ValidationError):
        _request(rules=rules)


def test_post_backtests_run_with_an_unknown_rule_is_a_422_and_starts_no_task(
    viewer_client,
):
    before = set(viewer.http_helpers.DATA_TASKS)
    response = viewer_client.post(
        "/api/backtests/run", json={**_PAYLOAD, "rules": {"prop_firm": {}}}
    )
    assert response.status_code == 422
    assert set(viewer.http_helpers.DATA_TASKS) == before, "no backtest may start rule-free"
