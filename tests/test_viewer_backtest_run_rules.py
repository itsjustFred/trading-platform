"""The viewer refuses a ``rules`` key it cannot apply (#431).

``POST /api/backtests/run`` has no ``rules`` field yet (wiring it is a public
API change still open on #431). Until it does, a request carrying ``rules``
must be refused with a 422: pydantic ignores unknown keys by default, so
without this guard a client asking for a ruled run would silently get a
rule-free one.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

import viewer.http_helpers

_PAYLOAD = {"strategy": "demo_strategy.py", "symbols": ["AAPL"], "timeframe": "1d"}


@pytest.mark.parametrize("rules", [{"broker_volume": {}}, {}, None])
def test_backtest_run_request_refuses_a_rules_key(rules):
    refusal = r"rules are not supported by the viewer yet \(#431\)"
    with pytest.raises(ValidationError, match=refusal):
        viewer.http_helpers.BacktestRunRequest.model_validate({**_PAYLOAD, "rules": rules})


def test_backtest_run_request_without_rules_still_validates():
    request = viewer.http_helpers.BacktestRunRequest.model_validate(_PAYLOAD)
    assert request.strategy == "demo_strategy.py"


def test_post_backtests_run_with_rules_is_a_422_and_starts_no_task(viewer_client):
    before = set(viewer.http_helpers.DATA_TASKS)
    response = viewer_client.post(
        "/api/backtests/run", json={**_PAYLOAD, "rules": {"loss_breaker": {}}}
    )
    assert response.status_code == 422
    assert "rules are not supported by the viewer yet" in response.text
    assert set(viewer.http_helpers.DATA_TASKS) == before, "no backtest may start rule-free"
